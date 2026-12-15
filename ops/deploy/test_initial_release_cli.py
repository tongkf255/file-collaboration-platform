import json
from unittest.mock import Mock
import pytest
from ops.deploy.test_initial_activation_cli import config as activation_config
from ops.deploy import initial_release_cli as cli


@pytest.fixture
def config(activation_config,tmp_path):
    return dict(activation=activation_config,server_uuid='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
        bootstrap_password_file=str(tmp_path/'root-password'),maintenance_password_file=str(tmp_path/'operator-password'),
        runtime_directory=str(tmp_path/'runtime'),runtime_backup_directory=str(tmp_path/'post-backup'),request_id='initial')


def test_valid_configuration(config):cli.validate_config(config)


@pytest.mark.parametrize('fault',['extra','uuid','path','request','shared_directory'])
def test_invalid_configuration(config,fault):
    if fault=='extra':config['command']='shell'
    if fault=='uuid':config['server_uuid']='unknown'
    if fault=='path':config['maintenance_password_file']='relative'
    if fault=='request':config['request_id']='x'*13
    if fault=='shared_directory':config['runtime_directory']=config['activation']['journal_directory']
    with pytest.raises(ValueError):cli.validate_config(config)


@pytest.fixture
def runtime(config,monkeypatch):
    a=config['activation']
    result=dict(status='INITIAL_IDENTITIES_INSTALLED',environment_id=a['resources']['JOBS_ENVIRONMENT_ID'],
        binding=a['binding'],operation_id=a['operation_id'],owner='owner',server_uuid=config['server_uuid'],
        image=a['migration_job']['image'],context=a['context'],cluster_uid=a['cluster_uid'],namespace_uid=a['namespace_uid'],
        activation=dict(status='FROZEN',maintenance_epoch=1,environment_id=a['resources']['JOBS_ENVIRONMENT_ID'],operation_id=a['operation_id']),
        grants=dict(status='GRANTS_INSTALLED'))
    def read(path,**kw):
        if path==cli.CONFIG_PATH:return json.dumps(config).encode()
        if str(path).endswith('initial-install-result.json'):return json.dumps(result).encode()
        return b'password'
    monkeypatch.setattr(cli,'private_file',Mock(side_effect=read));monkeypatch.setattr(cli,'private_directory',Mock())
    engines=[]
    def create(*a,**k):
        engine=Mock();engines.append(engine);return engine
    monkeypatch.setattr(cli,'create_engine',Mock(side_effect=create))
    monkeypatch.setattr(cli,'database_identity',Mock(return_value=(a['mysql']['database'],config['server_uuid'])))
    monkeypatch.setattr(cli,'run_initial_install',Mock(return_value={'status':'INITIAL_IDENTITIES_INSTALLED'}))
    monkeypatch.setattr(cli,'run_initial_runtime',Mock(return_value={'status':'INITIAL_RUNTIME_BACKED_UP'}))
    monkeypatch.setenv('FP_SSH_PASSWORD','test')
    return result,engines


@pytest.mark.parametrize('action,count',[('install',2),('runtime',1)])
def test_stage_dispatch_and_disposal(config,runtime,action,count):
    cli.run(action,'owner')
    result,engines=runtime
    assert len(engines)==count
    assert cli.run_initial_install.call_count==int(action=='install')
    assert cli.run_initial_runtime.call_count==int(action=='runtime')
    for engine in engines:engine.dispose.assert_called_once()


@pytest.mark.parametrize('field',['owner','operation_id','binding','server_uuid','image','context','cluster_uid','namespace_uid','status'])
def test_mismatched_install_result_cannot_start_runtime(config,runtime,field):
    runtime[0][field]='other'
    with pytest.raises(ValueError):cli.run('runtime','owner')
    cli.run_initial_runtime.assert_not_called();cli.create_engine.assert_not_called()


def test_live_sql_mismatch_cannot_start_runtime(config,runtime):
    cli.database_identity.return_value=('wrong','wrong')
    with pytest.raises(ValueError):cli.run('runtime','owner')
    cli.run_initial_runtime.assert_not_called()
    runtime[1][0].dispose.assert_called_once()


def test_child_failure_disposes_without_retry(config,runtime):
    cli.run_initial_install.side_effect=RuntimeError('private')
    with pytest.raises(RuntimeError):cli.run('install','owner')
    assert cli.run_initial_install.call_count==1
    for engine in runtime[1]:engine.dispose.assert_called_once()


@pytest.mark.parametrize('epoch',[True,2])
def test_runtime_requires_exact_first_epoch(config,runtime,epoch):
    runtime[0]['activation']['maintenance_epoch']=epoch
    with pytest.raises(ValueError):cli.run('runtime','owner')
    cli.create_engine.assert_not_called()


def test_runtime_requires_completed_grants(config,runtime):
    runtime[0]['grants']['status']='IN_PROGRESS'
    with pytest.raises(ValueError):cli.run('runtime','owner')
    cli.create_engine.assert_not_called()


def test_isolation_requires_internal_seam(config):
    from file_platform.jobs import resource_binding
    a=config['activation'];a['resources'].update(POD_NAMESPACE='auth-check-aabbccdd',MYSQL_DATABASE='test_auth')
    a['mysql']['database']='test_auth';a['binding']=resource_binding(a['resources'])
    with pytest.raises(ValueError):cli.validate_config(config)
    cli.validate_config(config,allow_isolated=True)


def test_command_error_redacts_private_details(monkeypatch,capsys):
    import sys
    monkeypatch.setattr(sys,'argv',['initial_release_cli','runtime','--owner','owner'])
    monkeypatch.setattr(cli,'run',Mock(side_effect=RuntimeError('private credential SQL')))
    assert cli.main()==1
    assert json.loads(capsys.readouterr().out)==dict(status='STOPPED_RECONCILE',error_type='RuntimeError')

def test_existing_migration_identity_can_control_install_without_root_tcp(config,runtime):
 config['bootstrap_user']='filemigrate'
 cli.validate_config(config)
 cli.run('install','owner')
 urls=[str(call.args[0]) for call in cli.create_engine.call_args_list]
 assert len(urls)==2 and all('filemigrate' in url for url in urls)


def test_other_bootstrap_identity_rejected(config):
 config['bootstrap_user']='fileapi'
 with pytest.raises(ValueError):cli.validate_config(config)
