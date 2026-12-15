import json
from pathlib import Path
from unittest.mock import patch
import pytest
from sqlalchemy import select
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy import opening_cli as gate
from ops.deploy.test_opening_state import case
from ops.deploy.test_release_component import inputs
from ops.deploy.test_workload_step import frozen

@pytest.fixture
def configured(case,inputs,tmp_path,monkeypatch):
    owned,old=case
    resources=inputs['resource_config'].copy()
    resources['JOBS_ENVIRONMENT_ID']='test'
    binding=resource_binding(resources)
    with owned[0].begin() as c:c.execute(m.environment_controls.update().values(binding=binding))
    owned=(owned[0],'test',binding,*owned[3:])
    directory=tmp_path/'open';directory.mkdir();backup=tmp_path/'backup';backup.mkdir()
    config=dict(resources=resources,binding=binding,operation_id='op',epoch=1,context='context',cluster_uid='cluster',namespace_uid='ns',server_uuid='uuid',mysql=dict(host='127.0.0.1',port=3306,database=resources['MYSQL_DATABASE']),password_file='/private/password',directory=str(directory),backup_directory=str(backup),backup_bucket='backup',manifest=dict(images=dict(api='image'),consumed_task_schema_versions=['1']),snapshots={'api':{}},schedules={})
    monkeypatch.setattr(gate,'private_directory',lambda p:None)
    monkeypatch.setattr(gate,'database_identity',lambda e:(resources['MYSQL_DATABASE'],'uuid'))
    monkeypatch.setattr(gate,'database_state',lambda o:dict(db_revision='0007_maintenance',retained_task_formats=['1']))
    monkeypatch.setattr(gate,'inspect_opening_components',lambda **k:{'status':'observed'})
    monkeypatch.setattr(gate,'check_schedules',lambda c:None)
    monkeypatch.setattr(gate,'_http',lambda *a,**k:dict(status='SERVICE_HTTP_CONFIRMED'))
    def new_backup(*a,**k):
        step=m.start_step(*a,'backup',k['request_id']);m.finish_step(*a,step,'proof')
        return dict(status='SUCCEEDED',step_id=step)
    monkeypatch.setattr(gate,'_backup',new_backup)
    return owned,config

def state(owned):
    with owned[0].connect() as c:return c.scalar(select(m.environment_controls.c.state))

def test_open_waits_for_manual_acceptance_and_replay_rejected(configured):
    owned,c=configured
    result=gate.open_verified.__wrapped__(owned[0],c,'owner')
    assert result['status']=='OPEN_AWAITING_MANUAL_ACCEPTANCE' and not result['business_verified']
    assert state(owned)=='OPEN'
    with pytest.raises(ValueError):gate.open_verified.__wrapped__(owned[0],c,'owner')

@pytest.mark.parametrize('boundary',['check_schedules','inspect_opening_components','_http','_backup'])
def test_failed_precondition_never_opens(configured,boundary):
    owned,c=configured
    with patch.object(gate,boundary,side_effect=ValueError('failure')),pytest.raises(RuntimeError):
        gate.open_verified.__wrapped__(owned[0],c,'owner')
    assert state(owned)=='FROZEN'
    assert (Path(c['directory'])/'opening-intent.json').exists()

def test_result_write_failure_does_not_claim_closed(configured):
    owned,c=configured;save=gate._save
    def failing(path,value):
        if path.name=='opening-result.json':raise OSError('disk')
        return save(path,value)
    with patch.object(gate,'_save',side_effect=failing),pytest.raises(RuntimeError):
        gate.open_verified.__wrapped__(owned[0],c,'owner')
    assert state(owned)=='OPEN'
    with pytest.raises(ValueError):gate.open_verified.__wrapped__(owned[0],c,'owner')

@pytest.mark.parametrize('bad',['suspended','legacy_image','gate_off','bad_binding'])
def test_scheduler_rejects_unsafe_cleaner_before_commands(bad):
    env=[dict(name='MAINTENANCE_ENABLED',value='1')]+[dict(name=k,valueFrom=dict(configMapKeyRef=dict(name='file-platform-jobs-config',key=k))) for k in ('JOBS_ENVIRONMENT_ID','JOBS_ENVIRONMENT_BINDING')]
    container=dict(image='candidate',command=['python','-m','file_platform.cleanup'],env=env)
    cleaner=dict(spec=dict(suspend=False,jobTemplate=dict(spec=dict(template=dict(spec=dict(containers=[container]))))))
    if bad=='suspended':cleaner['spec']['suspend']=True
    elif bad=='legacy_image':container['image']='old'
    elif bad=='gate_off':env[0]['value']='0'
    else:env[1]['valueFrom']['configMapKeyRef']['name']='other'
    config=dict(resources=dict(POD_NAMESPACE='auth-check-12345678'),manifest=dict(images=dict(api='candidate')),schedules=dict(cleaner=cleaner,files={'/trusted':'a'*64},systemd=None))
    with patch.object(gate.subprocess,'run') as run,pytest.raises(ValueError):gate.check_schedules(config)
    run.assert_not_called()

@pytest.mark.parametrize('change',['TimersCalendar','Unit','DropInPaths'])
def test_effective_timer_drift_rejected(change):
    from types import SimpleNamespace
    expected=dict(LoadState='loaded',ActiveState='active',UnitFileState='enabled',FragmentPath='/etc/systemd/system/file-platform-backup.timer',DropInPaths='',SubState='waiting',TimersCalendar='daily',TimersMonotonic='',Unit='file-platform-backup.service')
    actual=dict(expected);actual[change]='changed';actual.update(NextElapseUSecRealtime='Sat 2026-10-31 03:00:00 CST',NextElapseUSecMonotonic='0')
    result=SimpleNamespace(stdout='\n'.join(k+'='+v for k,v in actual.items()))
    with patch.object(gate.subprocess,'run',return_value=result),pytest.raises(ValueError):
        gate.check_systemd({'file-platform-backup.timer':expected},{expected['FragmentPath']:'a'*64})

def test_unpinned_dropin_rejected_before_systemctl():
    expected=dict(LoadState='loaded',ActiveState='active',UnitFileState='enabled',FragmentPath='/etc/systemd/system/file-platform-backup.timer',DropInPaths='/etc/systemd/system/file-platform-backup.timer.d/override.conf',SubState='waiting',TimersCalendar='daily',TimersMonotonic='',Unit='file-platform-backup.service')
    with patch.object(gate.subprocess,'run') as run,pytest.raises(ValueError):
        gate.check_systemd({'file-platform-backup.timer':expected},{expected['FragmentPath']:'a'*64})
    run.assert_not_called()



def timer_properties():
    return dict(LoadState='loaded',ActiveState='active',UnitFileState='enabled',FragmentPath='/etc/systemd/system/file-platform-backup.timer',DropInPaths='',SubState='waiting',TimersCalendar='{ OnCalendar=*-*-* 03:00:00 ; next_elapse=Fri 2026-10-30 03:00:00 CST }',TimersMonotonic='',Unit='file-platform-backup.service')

@pytest.mark.parametrize('trigger',['Sat 2026-10-31 03:00:00 CST','n/a'])
def test_timer_runtime_timestamp_is_not_a_config_pin(trigger):
    from types import SimpleNamespace
    expected=timer_properties();actual=dict(expected)
    actual['TimersCalendar']=actual['TimersCalendar'].replace('Fri 2026-10-30','Sat 2026-10-31')
    actual.update(NextElapseUSecRealtime=trigger,NextElapseUSecMonotonic='0')
    result=SimpleNamespace(stdout='\n'.join(k+'='+v for k,v in actual.items()))
    with patch.object(gate.subprocess,'run',return_value=result):
        if trigger=='n/a':
            with pytest.raises(ValueError,match='no next trigger'):gate.check_systemd({'file-platform-backup.timer':expected},{expected['FragmentPath']:'a'*64})
        else:gate.check_systemd({'file-platform-backup.timer':expected},{expected['FragmentPath']:'a'*64})


def test_environment_files_cannot_redirect_installed_scheduler():
    properties=dict(LoadState='loaded',ActiveState='inactive',UnitFileState='static',ExecStart='python -m ops.deploy.scheduled_backup',FragmentPath='/etc/systemd/system/file-platform-backup.service',DropInPaths='',Environment='',EnvironmentFiles='/etc/override (ignore_errors=no)',WorkingDirectory='/opt/file-platform',User='root')
    with patch.object(gate.subprocess,'run') as run,pytest.raises(ValueError,match='EnvironmentFiles'):
        gate.check_systemd({'file-platform-backup.service':properties},{properties['FragmentPath']:'a'*64})
    run.assert_not_called()


def test_exec_history_normalized_but_command_changes_detected():
    before={'ExecStart':'{ path=/python ; argv[]=/python -m ops.deploy.scheduled_backup ; ignore_errors=no ; start_time=[n/a] ; pid=0 ; status=0/0 }'}
    after={'ExecStart':before['ExecStart'].replace('[n/a]','Fri 2026-10-30').replace('pid=0','pid=123')}
    assert gate.stable_properties(before)==gate.stable_properties(after)
    after['ExecStart']=after['ExecStart'].replace('scheduled_backup','other')
    assert gate.stable_properties(before)!=gate.stable_properties(after)


def test_all_repeated_timer_triggers_are_preserved():
    output='TimersMonotonic={ OnBootUSec=5min ; next_elapse=5min }\nTimersMonotonic={ OnUnitInactiveUSec=1h ; next_elapse=2h }'
    properties=gate.parse_systemd(output)
    assert 'OnBootUSec=5min' in properties['TimersMonotonic']
    assert 'OnUnitInactiveUSec=1h' in properties['TimersMonotonic']
    changed=gate.parse_systemd(output.replace('OnBootUSec=5min','OnBootUSec=10min'))
    assert gate.stable_properties(properties)!=gate.stable_properties(changed)
