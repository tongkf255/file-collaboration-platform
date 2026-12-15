import copy
from unittest.mock import Mock
import pytest
from ops.deploy import initial_isolation as i
from ops.deploy.test_entry_gate import web

@pytest.fixture
def setup(tmp_path,monkeypatch):
    from contextlib import nullcontext
    from ops.deploy import initial_action_lock
    monkeypatch.setattr(initial_action_lock, 'exclusive_action', nullcontext)
    resources=dict(JOBS_ENVIRONMENT_ID='production',MYSQL_HOST='mysql',MYSQL_PORT='3306',MYSQL_DATABASE='file_platform',JOBS_REDIS_HOST='redis-jobs',OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com',OBS_BUCKET='business',JOBS_CLUSTER_ID='cluster',POD_NAMESPACE='file-platform')
    c=i.ActivationCollector(resources,'first',context='trusted',namespace_uid='ns',cluster_namespace_uid='cluster-uid',inventory=dict(control='a',compute01='b',compute02='c'),known_hosts=tmp_path/'known_hosts')
    objects=[web()]
    for name in ('file-platform-api','file-platform-dispatcher','file-platform-worker'):
        objects.append(dict(kind='Deployment',metadata=dict(name=name,namespace='file-platform',uid=name,resourceVersion='1'),spec=dict(replicas=1)))
    cleaner=dict(metadata=dict(name='file-platform-cleaner',uid='cleaner',resourceVersion='1'),spec=dict(suspend=False))
    report=dict(cluster_namespace_uid='cluster-uid',captured_at='now',database=dict(schema_revision='0006_image_jobs',environments=[dict(id='production',binding=c.binding,recovery_mode=0)],**{k:0 for k in ('transactions','uploads','objects','running_jobs','uncertain_attempts','downloads','cleanup_history')}),backup_units='Id=file-platform-backup.service\nActiveState=inactive\nMainPID=0',cluster=dict(deployments=dict(items=objects),cronjobs=dict(items=[cleaner]),jobs=dict(items=[])))
    c.collect=Mock(return_value=report);c._isolation=Mock()
    monkeypatch.setattr(i,'private_directory',Mock())
    monkeypatch.setattr(i.ssl,'create_default_context',Mock())
    monkeypatch.setattr(i,'_entry_probe',Mock())
    monkeypatch.setattr(i,'_command',Mock(return_value=''))
    return c,tmp_path,report

def execute(setup):
    c,path,_=setup
    return i.isolate(c,journal_directory=path,certificate='trusted-test-cert')

def test_success_remains_closed_and_does_not_migrate(setup):
    c,path,report=setup
    assert execute(setup)['status']=='ISOLATED_ONLY'
    assert (path/'initial-isolation-production.json').exists()
    assert (path/'initial-isolation-production-result.json').exists()
    c._isolation.assert_called_once_with(report)
    commands=[call.args[0] for call in i._command.call_args_list]
    assert commands[0]==['systemctl','stop','file-platform-backup.timer']
    assert all('start' not in cmd and 'upgrade' not in cmd for cmd in commands)
    assert not any('delete' in cmd for cmd in commands)
    with pytest.raises(ValueError,match='intent'):execute(setup)
    assert len(i._command.call_args_list)==len(commands)

@pytest.mark.parametrize('failure',['schema','binding','cluster','upload','backup','job'])
def test_preflight_refuses_before_intent_or_mutation(setup,failure):
    _,path,report=setup
    if failure=='schema':report['database']['schema_revision']='0007_maintenance'
    if failure=='binding':report['database']['environments'][0]['binding']='wrong'
    if failure=='cluster':report['cluster_namespace_uid']='other'
    if failure=='upload':report['database']['uploads']=1
    if failure=='backup':report['backup_units']='Id=file-platform-backup.service\nActiveState=active\nMainPID=100'
    if failure=='job':report['cluster']['jobs']['items']=[dict(status=dict(active=1))]
    with pytest.raises(ValueError):execute(setup)
    assert not (path/'initial-isolation-production.json').exists()
    i._command.assert_not_called()


def test_uncertain_action_retains_intent_and_never_replays(setup):
    _,path,_=setup
    i._command.side_effect=RuntimeError('uncertain')
    with pytest.raises(RuntimeError):execute(setup)
    assert (path/'initial-isolation-production.json').exists()
    assert not (path/'initial-isolation-production-result.json').exists()
    with pytest.raises(ValueError,match='intent'):execute(setup)
    assert i._command.call_count==1


def test_unconfirmed_entry_does_not_stop_writers(setup):
    i._entry_probe.side_effect=RuntimeError('wrong response')
    with pytest.raises(RuntimeError):execute(setup)
    commands=[call.args[0] for call in i._command.call_args_list]
    assert not any('cronjob' in cmd for cmd in commands)
    assert not any('file-platform-api' in cmd or 'file-platform-worker' in cmd for cmd in commands)


def test_remaining_old_runtime_prevents_success_record(setup):
    c,path,_=setup
    c._isolation.side_effect=ValueError('old runtime remains')
    with pytest.raises(ValueError):execute(setup)
    assert not (path/'initial-isolation-production-result.json').exists()
