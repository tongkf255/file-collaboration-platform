import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from file_platform import maintenance as m
from ops.deploy import workloads
from ops.deploy import initial_start as start
from ops.deploy.test_release_component import inputs, host_lock, ready
from ops.deploy.test_workload_step import frozen, verified_target


@pytest.fixture
def prepared(inputs, frozen):
    args = {k: v for k, v in inputs.items() if k not in ('current','candidate','verified_pairs')}
    args['image'] = inputs['candidate']['images']['api']
    obj = args['snapshot']; obj['spec']['replicas'] = 0
    obj['metadata']['generation'] = 2
    obj['status'] = dict(observedGeneration=2)
    pod = obj['spec']['template']['spec']
    pod['affinity'] = {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {
        'nodeSelectorTerms': [{'matchExpressions': [{'key':'kubernetes.io/hostname','operator':'In','values':['node-02','node-03']}]}]}}}
    pod['topologySpreadConstraints'] = [{'maxSkew':1,'minDomains':2,'topologyKey':'kubernetes.io/hostname',
        'whenUnsatisfiable':'DoNotSchedule','nodeAffinityPolicy':'Honor','nodeTaintsPolicy':'Honor',
        'labelSelector':{'matchLabels':{'app':'file-platform-api'}},'matchLabelKeys':['pod-template-hash']}]
    obj['spec']['template']['metadata'] = {'labels':{'app':'file-platform-api'}}
    for c in pod['containers'] + pod['initContainers']:
        c['image'] = args['image']
        c['env'] = [dict(name=k,value=v) for k,v in dict(MAINTENANCE_ENABLED='1',
            JOBS_ENVIRONMENT_ID=frozen[1],JOBS_ENVIRONMENT_BINDING=frozen[2]).items()]
    return args


def response(prepared):
    def run(command, **kwargs):
        obj = copy.deepcopy(prepared['snapshot'])
        changes = json.loads(command[command.index('--patch')+1])
        assert [c['path'] for c in changes] == ['/metadata/uid','/metadata/resourceVersion','/spec/replicas']
        obj['spec']['replicas'] = changes[-1]['value']
        obj['metadata']['resourceVersion'] = '43'
        return SimpleNamespace(returncode=0,stdout=json.dumps(obj))
    return run


def test_start_ready_stays_frozen_and_cannot_replay(frozen, prepared):
    def observed(expected, **kwargs):
        assert expected['spec']['replicas'] == 2
        return ready(expected, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response(prepared)), patch.object(start,'wait_rollout',side_effect=observed):
        result = start.run_initial_start(*frozen,**prepared)
    assert result['status'] == 'GUARDED_START_CONFIRMED' and result['business_verified'] is False
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars()) == ['SUCCEEDED','SUCCEEDED']
    with pytest.raises(m.MaintenanceError): m.complete(*frozen)
    with pytest.raises(ValueError): start.run_initial_start(*frozen,**prepared)


@pytest.mark.parametrize('failure',['image','init_image','gate','binding','duplicate','live','old_generation','remaining',
    'spread','affinity','node_name','selector','schema','format','timeout','web'])
def test_invalid_preparation_never_sends_patch(frozen, prepared, failure):
    obj=prepared['snapshot']; pod=obj['spec']['template']['spec']
    if failure=='image':pod['containers'][0]['image']='old'
    if failure=='init_image':pod['initContainers'][0]['image']='old'
    if failure=='gate':pod['containers'][0]['env'][0]['value']='0'
    if failure=='binding':pod['initContainers'][0]['env'][2]['value']='a'*64
    if failure=='duplicate':pod['containers'][0]['env']*=2
    if failure=='live':obj['spec']['replicas']=1
    if failure=='old_generation':obj['status']['observedGeneration']=1
    if failure=='remaining':obj['status']['replicas']=1
    if failure=='spread':pod['topologySpreadConstraints'][0]['minDomains']=1
    if failure=='affinity':pod['affinity']={}
    if failure=='node_name':pod['nodeName']='node-02'
    if failure=='selector':obj['spec']['template']['metadata']['labels']['app']='other'
    if failure=='timeout':prepared['rollout_timeout']=float('nan')
    if failure=='web':obj['metadata']['name']='file-platform-web'
    if failure in ('schema','format'):
        with frozen[0].begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num='0006_image_jobs'" if failure=='schema' else 'UPDATE image_jobs SET task_schema_version=2'))
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises(ValueError):start.run_initial_start(*frozen,**prepared)
        run.assert_not_called()
    with frozen[0].connect() as conn:assert conn.execute(select(m.maintenance_steps)).first() is None


def test_rollout_timeout_retains_recovery(frozen,prepared):
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response(prepared)), patch.object(start,'wait_rollout',side_effect=TimeoutError):
        with pytest.raises(RuntimeError):start.run_initial_start(*frozen,**prepared)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars())==['SUCCEEDED','RUNNING']


@pytest.mark.parametrize('role',['worker','dispatcher'])
def test_guarded_background_start_one_replica(frozen,prepared,role):
    obj=prepared['snapshot'];obj['metadata']['name']='file-platform-'+role
    pod=obj['spec']['template']['spec'];pod['containers'][0]['name']=role;del pod['initContainers']
    patch_value=workloads.activation_start_patch(obj,'saved-uid','42',prepared['image'],frozen[1],frozen[2])
    assert patch_value[-1]==dict(op='replace',path='/spec/replicas',value=1)
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response(prepared)), patch.object(start,'wait_rollout',side_effect=ready):
        assert start.run_initial_start(*frozen,**prepared)['status']=='GUARDED_START_CONFIRMED'


@pytest.mark.parametrize('failure',['rejected','lost_response'])
def test_uncertain_scale_never_rolls_out_or_replays(frozen,prepared,failure):
    import subprocess
    with patch('ops.deploy.workload_step.subprocess.run') as run, patch.object(start,'wait_rollout') as rollout:
        if failure=='rejected':run.return_value=SimpleNamespace(returncode=1,stdout='')
        else:run.side_effect=subprocess.TimeoutExpired('kubectl',60)
        with pytest.raises(RuntimeError):start.run_initial_start(*frozen,**prepared)
        rollout.assert_not_called()
        assert run.call_count==1
    assert list(prepared['directory'].glob('initial-start-*-intent.json'))
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars())==['RUNNING']
    with patch('ops.deploy.workload_step.subprocess.run') as run:
        with pytest.raises((ValueError,m.MaintenanceError)):start.run_initial_start(*frozen,**prepared)
        run.assert_not_called()


def test_database_change_during_startup_is_not_success(frozen,prepared):
    def changed(expected, **kwargs):
        with frozen[0].begin() as conn:
            conn.execute(text('UPDATE image_jobs SET task_schema_version=2'))
        return ready(expected, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response(prepared)), patch.object(start,'wait_rollout',side_effect=changed):
        with pytest.raises(RuntimeError):start.run_initial_start(*frozen,**prepared)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'


def test_takeover_fences_late_startup_result(frozen,prepared):
    def takeover(expected, **kwargs):
        m.mark_reconcile(*frozen,'isolated old owner')
        m.takeover(*frozen,'new-owner','isolation-evidence')
        return ready(expected, **kwargs)
    with patch('ops.deploy.workload_step.subprocess.run',side_effect=response(prepared)), patch.object(start,'wait_rollout',side_effect=takeover):
        with pytest.raises(RuntimeError):start.run_initial_start(*frozen,**prepared)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.owner))=='new-owner'
        assert list(conn.execute(select(m.maintenance_steps.c.status)).scalars())==['SUCCEEDED','RECONCILED']


def test_prepared_rendered_api_scheduling_matches_guard(frozen,prepared):
    import runpy
    rendered=runpy.run_path('backend/deploy/render.py')['render'](prepared['image'],'https://localhost:18443','swr-pull')
    deployment=next(x for x in rendered['30-api.json'] if x['kind']=='Deployment')
    pod=prepared['snapshot']['spec']['template']['spec']
    for key in ('affinity','topologySpreadConstraints'):
        pod[key]=deployment['spec']['template']['spec'][key]
    assert workloads.activation_start_patch(prepared['snapshot'],'saved-uid','42',prepared['image'],frozen[1],frozen[2])[-1]['value']==2
