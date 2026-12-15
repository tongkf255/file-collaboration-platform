import copy
from contextlib import nullcontext
from unittest.mock import patch
import pytest
from sqlalchemy import select, text
from file_platform import maintenance as m
from ops.deploy import release_component as rc
from ops.deploy.test_workload_step import frozen, resources, snapshot, reply, verified_target
from ops.deploy.test_release import manifest, pair


@pytest.fixture
def inputs(frozen, tmp_path):
    with frozen[0].begin() as conn:
        conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(64))'))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0007_maintenance')"))
        conn.execute(text('CREATE TABLE image_jobs (environment_id VARCHAR(64), task_schema_version INTEGER)'))
        conn.execute(text("INSERT INTO image_jobs VALUES ('test',1)"))
    current, candidate = manifest('old'), manifest('new')
    for value in (current, candidate):
        value.update(migration_head='0007_maintenance', db_schema_compatibility=['0007_maintenance'],
                     produced_task_schema_version='1', consumed_task_schema_versions=['1'])
    proof = dict(pair(current, candidate), db_revision='0007_maintenance', task_schema_versions=['1'])
    obj = snapshot()
    for container in [*obj['spec']['template']['spec']['containers'], *obj['spec']['template']['spec']['initContainers']]:
        container['image'] = current['images']['api']
    return dict(request_id='release-1', directory=tmp_path, resource_config=resources(),
        context='trusted', cluster_uid='cluster-uid', namespace_uid='namespace-uid',
        snapshot=obj, current=current, candidate=candidate, verified_pairs=[proof])


@pytest.fixture(autouse=True)
def host_lock():
    with patch('ops.deploy.initial_action_lock.exclusive_action', return_value=nullcontext()):
        yield


def ready(expected, **kwargs):
    kwargs['check_owner']()
    return dict(ready=True, uid='saved-uid', generation=2, replicas=1, pod_uids=['pod-1'], nodes=['node-1'])


def test_patch_then_rollout_leaves_frozen(frozen, inputs):
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply), patch.object(rc, 'wait_rollout', side_effect=ready):
        result = rc.run_release_component(*frozen, **inputs)
    assert result['status'] == 'COMPONENT_ROLLOUT_CONFIRMED'
    assert result['business_verified'] is False
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars()) == ['SUCCEEDED', 'SUCCEEDED']
    with pytest.raises(m.MaintenanceError): m.complete(*frozen)
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError): rc.run_release_component(*frozen, **inputs)
        run.assert_not_called()


@pytest.mark.parametrize('failure', ['proof', 'revision', 'format', 'source', 'zero', 'database_component', 'timeout'])
def test_preflight_failure_never_mutates(frozen, inputs, failure):
    if failure == 'proof': inputs['verified_pairs'] = []
    if failure in ('revision','format'):
        with frozen[0].begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num='unknown'" if failure=='revision'
                              else 'UPDATE image_jobs SET task_schema_version=2'))
    if failure == 'source': inputs['snapshot']['spec']['template']['spec']['containers'][0]['image']='other'
    if failure == 'zero': inputs['snapshot']['spec']['replicas']=0
    if failure == 'database_component': inputs['snapshot']['metadata']['name']='mysql'
    if failure == 'timeout': inputs['rollout_timeout']=901
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError): rc.run_release_component(*frozen, **inputs)
        run.assert_not_called()
    with frozen[0].connect() as conn:
        assert conn.execute(select(m.maintenance_steps)).first() is None


def test_rollout_failure_retains_uncertain_step(frozen, inputs):
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply), patch.object(rc, 'wait_rollout', side_effect=TimeoutError):
        with pytest.raises(RuntimeError): rc.run_release_component(*frozen, **inputs)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars()) == ['SUCCEEDED', 'RUNNING']


def test_rollback_requires_reverse_evidence_and_records_kind(frozen, inputs):
    inputs['current'], inputs['candidate'] = inputs['candidate'], inputs['current']
    inputs['rollback'] = True
    for container in [*inputs['snapshot']['spec']['template']['spec']['containers'], *inputs['snapshot']['spec']['template']['spec']['initContainers']]:
        container['image']=inputs['current']['images']['api']
    with pytest.raises(ValueError): rc.run_release_component(*frozen, **inputs)
    inputs['verified_pairs']=[dict(pair(inputs['current'], inputs['candidate']), db_revision='0007_maintenance', task_schema_versions=['1'])]
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply), patch.object(rc, 'wait_rollout', side_effect=ready):
        rc.run_release_component(*frozen, **inputs)
    with frozen[0].connect() as conn:
        assert list(conn.execute(select(m.maintenance_steps.c.kind)).scalars()) == ['rollback','rollback']


def test_owner_takeover_during_rollout_cannot_finish(frozen, inputs):
    def takeover(expected, **kwargs):
        m.mark_reconcile(*frozen, 'old process isolated')
        m.takeover(*frozen, 'new-owner', 'isolation-evidence')
        return ready(expected, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply), patch.object(rc, 'wait_rollout', side_effect=takeover):
        with pytest.raises(RuntimeError): rc.run_release_component(*frozen, **inputs)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.owner))=='new-owner'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars())==['SUCCEEDED','RECONCILED']


def test_database_changes_during_rollout_rejected(frozen, inputs):
    def changed(expected, **kwargs):
        with frozen[0].begin() as conn: conn.execute(text("UPDATE alembic_version SET version_num='unexpected'"))
        return ready(expected, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run', side_effect=reply), patch.object(rc, 'wait_rollout', side_effect=changed):
        with pytest.raises(RuntimeError): rc.run_release_component(*frozen, **inputs)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'
