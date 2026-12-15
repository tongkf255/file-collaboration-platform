import json
from unittest.mock import Mock
import pytest
from ops.deploy import http_step_cli as cli
from ops.deploy.test_initial_activation_cli import config as activation_config


@pytest.fixture
def config(activation_config,tmp_path):
    c=activation_config
    return dict(resources=c['resources'],binding=c['binding'],operation_id='first-m4',epoch=1,
        context=c['context'],cluster_uid=c['cluster_uid'],namespace_uid=c['namespace_uid'],
        mysql=dict(c['mysql'],user='filemaintenance',server_uuid='a'*8+'-'+'b'*4+'-'+'c'*4+'-'+'d'*4+'-'+'e'*12),
        journal_directory=c['journal_directory'],api_snapshot=str(tmp_path/'api.json'),request_id='http-check')


def test_valid_config(config):cli.validate_config(config)


@pytest.mark.parametrize('fault',['extra','root','host','epoch','binding','path','database','uuid','request'])
def test_unsafe_config_rejected(config,fault):
    if fault=='extra':config['command']='shell'
    if fault=='root':config['mysql']['user']='root'
    if fault=='host':config['mysql']['host']='remote'
    if fault=='epoch':config['epoch']=True
    if fault=='binding':config['binding']='wrong'
    if fault=='path':config['api_snapshot']='relative'
    if fault=='database':config['mysql']['database']='other'
    if fault=='uuid':config['mysql']['server_uuid']='wrong'
    if fault=='request':config['request_id']='../unsafe'
    with pytest.raises(ValueError):cli.validate_config(config)


@pytest.fixture
def runtime(config,monkeypatch):
    snapshot={'reviewed':'template'}
    def read(path,**kwargs):
        if path==cli.CONFIG_PATH:return json.dumps(config).encode()
        if path==config['api_snapshot']:return json.dumps(snapshot).encode()
        return b'test-password'
    monkeypatch.setattr(cli,'private_file',Mock(side_effect=read))
    monkeypatch.setattr(cli,'private_directory',Mock())
    engine=Mock();monkeypatch.setattr(cli,'create_engine',Mock(return_value=engine))
    monkeypatch.setattr(cli,'database_identity',Mock(return_value=(config['mysql']['database'],config['mysql']['server_uuid'])))
    monkeypatch.setattr(cli,'run_http_step',Mock(return_value={'status':'SERVICE_HTTP_CONFIRMED','business_verified':False}))
    return engine


def test_delegates_once_with_existing_epoch_and_disposes(config,runtime):
    assert cli.run('owner')['business_verified'] is False
    a,k=cli.run_http_step.call_args
    assert a==(runtime,config['resources']['JOBS_ENVIRONMENT_ID'],config['binding'],'first-m4','owner',1)
    assert k['snapshot']=={'reviewed':'template'} and k['context']==config['context']
    runtime.dispose.assert_called_once()


@pytest.mark.parametrize('fault',['identity','step','private_file'])
def test_failure_does_not_retry_or_leak_connection(config,runtime,fault):
    if fault=='identity':cli.database_identity.return_value=('other',config['mysql']['server_uuid'])
    if fault=='step':cli.run_http_step.side_effect=RuntimeError('uncertain')
    if fault=='private_file':cli.private_file.side_effect=ValueError('not private')
    with pytest.raises((RuntimeError,ValueError)):cli.run('owner')
    assert cli.run_http_step.call_count==(1 if fault=='step' else 0)
    if fault=='private_file':cli.create_engine.assert_not_called()
    else:runtime.dispose.assert_called_once()


def test_cli_error_does_not_print_exception_details(monkeypatch,capsys):
    import sys
    monkeypatch.setattr(sys,'argv',['http_step_cli','--owner','owner'])
    monkeypatch.setattr(cli,'run',Mock(side_effect=RuntimeError('private-sql-or-credential')))
    assert cli.main()==1
    assert json.loads(capsys.readouterr().out)==dict(status='STOPPED_RECONCILE',error_type='RuntimeError')
