import copy
from unittest.mock import patch
import pytest
from sqlalchemy import select
from file_platform import maintenance as m
from ops.deploy import initial_components as stage
from ops.deploy.test_initial_start import prepared
from ops.deploy.test_release_component import inputs, host_lock
from ops.deploy.test_workload_step import frozen


@pytest.fixture(autouse=True)
def final_rollouts():
    def checked(expected,**kwargs):
        kwargs['check_owner']()
        return dict(ready=True,replicas=expected['spec']['replicas'])
    with patch.object(stage,'wait_rollout',side_effect=checked):yield


@pytest.fixture
def args(prepared):
    return {k:v for k,v in prepared.items() if k!='snapshot'}


@pytest.fixture
def objects(prepared):
    values={}
    for role in stage.COMPONENTS:
        obj=copy.deepcopy(prepared['snapshot']);obj['metadata']['name']='file-platform-'+role
        obj['metadata']['uid']=role+'-uid'
        if role!='api':
            obj['spec']['template']['spec']['containers'][0]['name']=role
            del obj['spec']['template']['spec']['initContainers']
        values[role]=obj
    return values


def test_all_prepared_before_any_start_and_no_replay(frozen,args,objects):
    events=[]
    def prepare(*a,**kw):events.append('prepare-'+kw['snapshot']['metadata']['name']);return {'evidence_ref':'prepared'}
    def start(*a,**kw):
        assert len([x for x in events if x.startswith('prepare-')])==3
        events.append('start-'+kw['snapshot']['metadata']['name']);return {'evidence_ref':'started'}
    with patch.object(stage,'verify_target'),patch.object(stage,'read_deployment',side_effect=lambda c,n,name:objects[name.removeprefix('file-platform-')]),patch.object(stage,'run_workload_step',side_effect=prepare),patch.object(stage,'wait_prepared',side_effect=lambda owned,expected,**kw:expected),patch.object(stage,'_start_component',side_effect=start):
        result=stage.run_initial_components(*frozen,**args)
        assert result['status']=='INITIAL_COMPONENTS_READY' and result['business_verified'] is False
        assert result['api_snapshot']['metadata']['uid']==objects['api']['metadata']['uid']
        assert result['api_snapshot']['spec']['replicas']==2
        assert result['api_snapshot']['spec']['template']['spec']['containers'][0]['image']==args['image']
        with pytest.raises(ValueError):stage.run_initial_components(*frozen,**args)
    assert len(events)==6
    with frozen[0].connect() as conn:assert conn.scalar(select(m.environment_controls.c.state))=='FROZEN'


def test_later_invalid_component_prevents_all_writes(frozen,args,objects):
    objects['dispatcher']['spec']['replicas']=1
    with patch.object(stage,'verify_target'),patch.object(stage,'read_deployment',side_effect=lambda c,n,name:objects[name.removeprefix('file-platform-')]),patch.object(stage,'run_workload_step') as run:
        with pytest.raises(ValueError):stage.run_initial_components(*frozen,**args)
        run.assert_not_called()


def test_preparation_failure_keeps_intent_and_never_starts(frozen,args,objects):
    with patch.object(stage,'verify_target'),patch.object(stage,'read_deployment',side_effect=lambda c,n,name:objects[name.removeprefix('file-platform-')]),patch.object(stage,'run_workload_step',side_effect=RuntimeError),patch.object(stage,'_start_component') as start:
        with pytest.raises(RuntimeError):stage.run_initial_components(*frozen,**args)
        start.assert_not_called()
    assert list(args['directory'].glob('initial-components-*-intent.json'))
    with frozen[0].connect() as conn:assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'


def test_second_start_failure_stops_sequence(frozen,args,objects):
    with patch.object(stage,'verify_target'),patch.object(stage,'read_deployment',side_effect=lambda c,n,name:objects[name.removeprefix('file-platform-')]),patch.object(stage,'run_workload_step',return_value={'evidence_ref':'prepared'}),patch.object(stage,'wait_prepared',side_effect=lambda owned,expected,**kw:expected),patch.object(stage,'_start_component',side_effect=[{'evidence_ref':'api-started'},TimeoutError]) as start:
        with pytest.raises(RuntimeError):stage.run_initial_components(*frozen,**args)
        assert start.call_count==2
    with frozen[0].connect() as conn:assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'


@pytest.mark.parametrize('failure',['uid','spec','deleted','remaining','late','owner'])
def test_preparation_observation_fails_closed(frozen,args,objects,failure):
    expected=objects['api'];actual=copy.deepcopy(expected)
    if failure=='uid':actual['metadata']['uid']='recreated'
    if failure=='spec':actual['spec']['replicas']=2
    if failure=='deleted':actual['metadata']['deletionTimestamp']='now'
    if failure=='remaining':actual['status']['replicas']=1
    if failure=='owner':m.mark_reconcile(*frozen,'lost owner')
    clock=[0,61] if failure=='late' else [0,1]
    with patch.object(stage,'read_deployment',return_value=actual),patch.object(stage.time,'monotonic',side_effect=clock):
        with pytest.raises((ValueError,TimeoutError,m.MaintenanceError)):stage.wait_prepared(frozen,expected,context='trusted')


def test_preparation_waits_for_observed_generation(frozen,args,objects):
    expected=objects['api'];early=copy.deepcopy(expected);early['status']['observedGeneration']=1
    with patch.object(stage,'read_deployment',side_effect=[early,expected]) as read,patch.object(stage.time,'sleep'):
        assert stage.wait_prepared(frozen,expected,context='trusted')==expected
        assert read.call_count==2


@pytest.mark.parametrize('failure',['not_ready','takeover','save','finish','takeover_after_save'])
def test_final_verification_cannot_report_stale_success(frozen,args,objects,failure):
    def final(expected,**kwargs):
        if failure=='takeover':
            m.mark_reconcile(*frozen,'isolated old owner');m.takeover(*frozen,'new','proof')
        if failure=='not_ready':raise TimeoutError('Earlier component lost readiness')
        kwargs['check_owner']();return {'ready':True}
    original=stage._save
    def save(path,value):
        if failure=='save' and str(path).endswith('-result.json'):raise OSError('disk full')
        result=original(path,value)
        if failure=='takeover_after_save' and str(path).endswith('-result.json'):
            m.mark_reconcile(*frozen,'isolated owner');m.takeover(*frozen,'new','proof')
        return result
    original_finish=m.finish_step
    def finish(*a,**kw):
        if failure=='finish':raise m.MaintenanceError('lost finish')
        return original_finish(*a,**kw)
    with patch.object(stage,'verify_target'),patch.object(stage,'read_deployment',side_effect=lambda c,n,name:objects[name.removeprefix('file-platform-')]),patch.object(stage,'run_workload_step',return_value={'evidence_ref':'prepared'}),patch.object(stage,'wait_prepared',side_effect=lambda owned,expected,**kw:expected),patch.object(stage,'_start_component',return_value={'evidence_ref':'started'}),patch.object(stage,'wait_rollout',side_effect=final),patch.object(stage,'_save',side_effect=save),patch.object(m,'finish_step',side_effect=finish):
        with pytest.raises(RuntimeError):stage.run_initial_components(*frozen,**args)
    takeover=failure in ('takeover','takeover_after_save')
    if failure in ('finish','takeover_after_save'):assert list(args['directory'].glob('initial-components-*-result.json'))
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))==('DRAINING' if takeover else 'RECOVERY')
        assert conn.scalar(select(m.maintenance_steps.c.status))==('RECONCILED' if takeover else 'RUNNING')
