import copy
import json
import hashlib
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy.workload_step import run_workload_step
from ops.deploy.test_workloads import snapshot as original_snapshot


def resources():
    return dict(JOBS_ENVIRONMENT_ID='test', MYSQL_HOST='db', MYSQL_PORT='3306',
                MYSQL_DATABASE='test', JOBS_REDIS_HOST='queue', OBS_ENDPOINT='https://obs.example.test',
                OBS_BUCKET='bucket', JOBS_CLUSTER_ID='cluster-uuid', POD_NAMESPACE='auth-check-aabbccdd')


def snapshot():
    value = original_snapshot()
    value['metadata']['namespace'] = resources()['POD_NAMESPACE']
    return value


@pytest.fixture(autouse=True)
def verified_target():
    with patch('ops.deploy.workload_step.verify_target'):
        yield


@pytest.fixture
def frozen():
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    binding = resource_binding(resources())
    m.register(engine, 'test', binding)
    epoch = m.begin(engine, 'test', binding, 'op', 'owner')
    m.freeze(engine, 'test', binding, 'op', 'owner', epoch)
    yield engine, 'test', binding, 'op', 'owner', epoch
    engine.dispose()


def invoke(frozen, directory, **kwargs):
    return run_workload_step(*frozen, request_id='patch-1', directory=directory,
                            resource_config=resources(), context='trusted', cluster_uid='cluster-uid', namespace_uid='namespace-uid',
                            snapshot=snapshot(), uid='saved-uid', version='42',
                            **(kwargs or {'replicas': 0}))


def reply(command, **kwargs):
    assert isinstance(command, list) and kwargs['shell'] is False
    obj = copy.deepcopy(snapshot())
    obj['metadata']['resourceVersion'] = '43'
    for change in json.loads(command[command.index('--patch') + 1])[2:]:
        target = obj
        parts = change['path'].strip('/').split('/')
        for part in parts[:-1]:
            target = target[int(part)] if isinstance(target, list) else target[part]
        target[parts[-1]] = change['value']
    obj['metadata']['annotations'] = {'private': 'never retain this'}
    return SimpleNamespace(returncode=0, stdout=json.dumps(obj), stderr='private stderr')


@pytest.mark.parametrize('params', [{'replicas': 0}, {'image': 'registry.example/api@sha256:' + 'a'*64}])
def test_success_and_duplicate(frozen, tmp_path, params):
    def action(command, **kwargs):
        receipt = json.loads(next(tmp_path.glob('*-request.json')).read_text())
        digest = hashlib.sha256(json.dumps(receipt['request'], sort_keys=True,
            separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
        assert receipt['request_sha256'] == digest
        with frozen[0].connect() as conn:
            assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RUNNING'
        return reply(command, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=action) as run:
        result = invoke(frozen, tmp_path, **params)
        assert result['status'] == 'PATCH_CONFIRMED'
        with pytest.raises(m.MaintenanceError): invoke(frozen, tmp_path, **params)
        assert run.call_count == 1
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'SUCCEEDED'
    records = [p.read_text() for p in tmp_path.iterdir()]
    assert len(records) == 2 and all('private' not in r for r in records)
    assert all('request_sha256' in r for r in records)


@pytest.mark.parametrize('failure', ['timeout', 'uid', 'field', 'namespace', 'exit', 'json'])
def test_uncertain_keeps_running(frozen, tmp_path, failure):
    def action(command, **kwargs):
        if failure == 'timeout': raise subprocess.TimeoutExpired('kubectl', 60)
        response = reply(command, **kwargs)
        obj = json.loads(response.stdout)
        if failure == 'uid': obj['metadata']['uid'] = 'different'
        if failure == 'namespace': obj['metadata']['namespace'] = 'different'
        if failure == 'field': obj['spec']['replicas'] = 1
        response.stdout = 'invalid' if failure == 'json' else json.dumps(obj)
        if failure == 'exit': response.returncode = 1
        return response
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=action) as run:
        with pytest.raises(RuntimeError): invoke(frozen, tmp_path)
        assert run.call_count == 1
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RUNNING'


def test_late_result_cannot_finish_new_epoch(frozen, tmp_path):
    def action(command, **kwargs):
        response = reply(command, **kwargs)
        m.mark_reconcile(*frozen, 'isolated')
        m.takeover(*frozen, 'new-owner', 'verified isolation')
        return response
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=action):
        with pytest.raises(RuntimeError): invoke(frozen, tmp_path)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.owner)) == 'new-owner'
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RECONCILED'


@pytest.mark.parametrize('params', [{'replicas': 3}, {'image': 'latest'}, {'replicas': 0, 'image': 'bad'}, {}])
def test_invalid_input_never_registers_or_calls(frozen, tmp_path, params):
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError):
            run_workload_step(*frozen, request_id='r', directory=tmp_path,
                              resource_config=resources(), context='trusted', cluster_uid='cluster-uid', namespace_uid='namespace-uid',
                              snapshot=snapshot(), uid='saved-uid', version='42', **params)
        run.assert_not_called()
    with frozen[0].connect() as conn:
        assert conn.execute(select(m.maintenance_steps)).first() is None


def test_receipt_write_failure_never_sends_patch(frozen, tmp_path):
    with patch('ops.deploy.workload_step._save', side_effect=OSError('disk full')):
        with patch('ops.deploy.workload_step.subprocess.run') as run:
            with pytest.raises(RuntimeError): invoke(frozen, tmp_path)
            run.assert_not_called()
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RUNNING'
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'


@pytest.mark.parametrize('failure', ['snapshot', 'namespace', 'environment', 'database', 'missing'])
def test_resource_binding_rejects_before_intent(frozen, tmp_path, failure):
    config, obj = resources(), snapshot()
    if failure == 'snapshot': obj = original_snapshot()
    if failure == 'namespace':
        config['POD_NAMESPACE'] = 'file-platform'
        obj = original_snapshot()
    if failure == 'environment': config['JOBS_ENVIRONMENT_ID'] = 'other'
    if failure == 'database': config['MYSQL_DATABASE'] = 'production'
    if failure == 'missing': del config['OBS_BUCKET']
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError):
            run_workload_step(*frozen, request_id='r', directory=tmp_path,
                resource_config=config, context='trusted', cluster_uid='cluster-uid', namespace_uid='namespace-uid', snapshot=obj, uid='saved-uid', version='42', replicas=0)
        run.assert_not_called()
    with frozen[0].connect() as conn:
        assert conn.execute(select(m.maintenance_steps)).first() is None
        assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
def test_takeover_before_send_rejects_old_owner(frozen, tmp_path):
    from ops.deploy.workload_step import _save
    def save(path, record):
        value = _save(path, record)
        m.mark_reconcile(*frozen, 'isolated')
        m.takeover(*frozen, 'new-owner', 'verified isolation')
        return value
    with patch('ops.deploy.workload_step._save', side_effect=save):
        with patch('ops.deploy.workload_step.subprocess.run') as run:
            with pytest.raises(RuntimeError): invoke(frozen, tmp_path)
            run.assert_not_called()


def test_cluster_mismatch_never_registers_or_patches(frozen, tmp_path):
    with patch('ops.deploy.workload_step.verify_target', side_effect=ValueError('wrong cluster')) as verify:
        with patch('ops.deploy.workload_step.subprocess.run') as run:
            with pytest.raises(ValueError): invoke(frozen, tmp_path)
            run.assert_not_called()
        verify.assert_called_once_with(context='trusted', namespace=resources()['POD_NAMESPACE'],
                                       cluster_uid='cluster-uid', namespace_uid='namespace-uid')
    with frozen[0].connect() as conn:
        assert conn.execute(select(m.maintenance_steps)).first() is None


def test_patch_uses_verified_context(frozen, tmp_path):
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply) as run:
        invoke(frozen, tmp_path)
    assert run.call_args.args[0][1:3] == ['--context', 'trusted']
    receipt = json.loads(next(tmp_path.glob('*-request.json')).read_text())
    assert receipt['request']['context'] == 'trusted'
    assert receipt['request']['cluster_uid'] == 'cluster-uid'
    assert receipt['request']['namespace_uid'] == 'namespace-uid'


@pytest.mark.parametrize('prepare_scheduling',[False,True])
def test_guarded_preparation_patches_gate_without_starting(frozen, tmp_path, prepare_scheduling):
    from ops.deploy.test_activation_workload import stopped
    obj=stopped();obj['metadata']['namespace']=resources()['POD_NAMESPACE']
    obj['spec']['template']['metadata']={'labels':{'app':'file-platform-api'}}
    def response(command, **kwargs):
        value=copy.deepcopy(obj)
        for change in json.loads(command[command.index('--patch')+1])[2:]:
            target=value;parts=change['path'].strip('/').split('/')
            for part in parts[:-1]:target=target[int(part)] if isinstance(target,list) else target[part]
            if isinstance(target,list):
                if change['op']=='add':target.insert(int(parts[-1]),change['value'])
                else:target[int(parts[-1])]=change['value']
            else:target[parts[-1]]=change['value']
        value['metadata']['resourceVersion']='43'
        return SimpleNamespace(returncode=0,stdout=json.dumps(value),stderr='')
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response):
        result=run_workload_step(*frozen,request_id='prepare',directory=tmp_path,resource_config=resources(),
            context='trusted',cluster_uid='cluster-uid',namespace_uid='namespace-uid',snapshot=obj,uid='saved-uid',version='42',
            image='registry.example/api@sha256:'+'a'*64,enable_maintenance=True,prepare_api_scheduling=prepare_scheduling)
    assert result['rollout_verified'] is False
    receipt=json.loads(next(tmp_path.glob('*-request.json')).read_text())
    assert not any(p['path']=='/spec/replicas' for p in receipt['request']['patch'])
    assert receipt['request']['enable_maintenance'] is True
    assert receipt['request']['prepare_api_scheduling'] is prepare_scheduling
    if prepare_scheduling:
        assert any(p['path']=='/spec/template/spec/topologySpreadConstraints' for p in receipt['request']['patch'])


@pytest.mark.parametrize('arguments',[{'enable_maintenance':'true','image':'registry.example/api@sha256:'+'a'*64},
    {'prepare_api_scheduling':True,'replicas':0},
    {'prepare_api_scheduling':'true','replicas':0},
    {'enable_maintenance':True,'replicas':0},
    {'enable_maintenance':True,'step_kind':'rollback','image':'registry.example/api@sha256:'+'a'*64}])
def test_invalid_preparation_mode_never_registers(frozen,tmp_path,arguments):
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError):invoke(frozen,tmp_path,**arguments)
        run.assert_not_called()
    with frozen[0].connect() as conn:assert conn.execute(select(m.maintenance_steps)).first() is None
