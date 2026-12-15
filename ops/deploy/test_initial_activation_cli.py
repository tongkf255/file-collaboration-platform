import json
from unittest.mock import Mock
import pytest
from sqlalchemy.pool import NullPool
from file_platform.jobs import resource_binding
from ops.deploy import initial_activation_cli as cli


@pytest.fixture
def config(tmp_path):
    resources=dict(JOBS_ENVIRONMENT_ID="production",MYSQL_HOST="mysql",MYSQL_PORT="3306",
        MYSQL_DATABASE="file_platform",JOBS_REDIS_HOST="redis-jobs",
        OBS_ENDPOINT="https://obs.cn-north-4.myhuaweicloud.com",OBS_BUCKET="business",
        JOBS_CLUSTER_ID="cluster",POD_NAMESPACE="file-platform")
    return dict(resources=resources,binding=resource_binding(resources),operation_id="first-m4",
        context="trusted-context",namespace_uid="namespace-uid",cluster_uid="cluster-uid",
        inventory=dict(control="a",compute01="b",compute02="c"),
        known_hosts=str(tmp_path/"known_hosts"),backup_directory=str(tmp_path/"backups"),
        release="m3-source",backup_bucket=cli.BACKUP_BUCKET,
        business_credentials=str(tmp_path/"business.json"),backup_credentials=str(tmp_path/"backup.json"),
        mysql=dict(host="127.0.0.1",port=13306,database="file_platform",user="filemigrate",
            password_file=str(tmp_path/"password")),journal_directory=str(tmp_path/"journal"),
        migration_job=dict(image='swr.cn-north-4.myhuaweicloud.com/file-platform/api@sha256:'+'a'*64,node='test-node'))


def test_valid_fixed_config(config):
    cli.validate_config(config)


def test_internal_isolated_validation_does_not_change_formal_default(config):
    config['resources'].update(POD_NAMESPACE='auth-check-aabbccdd',MYSQL_DATABASE='test_auth')
    config['mysql']['database']='test_auth'
    config['binding']=resource_binding(config['resources'])
    with pytest.raises(ValueError):cli.validate_config(config)
    cli.validate_config(config,allow_isolated=True)


@pytest.mark.parametrize("field,value", [("POD_NAMESPACE","default"),("MYSQL_DATABASE","other"),
    ("MYSQL_HOST","other"),("MYSQL_PORT","3307"),("OBS_ENDPOINT","https://other"),
    ("OBS_BUCKET",cli.BACKUP_BUCKET),("JOBS_ENVIRONMENT_ID","../escape")])
def test_rebound_other_target_refused(config,field,value):
    config["resources"][field]=value
    config["binding"]=resource_binding(config["resources"])
    with pytest.raises(ValueError): cli.validate_config(config)


@pytest.mark.parametrize("field,value", [("host","remote"),("port",True),("port",330),
    ("user","root"),("user","filemaintenance"),("database","other"),("password_file","relative")])
def test_unreviewed_database_identity_refused(config,field,value):
    config["mysql"][field]=value
    with pytest.raises(ValueError): cli.validate_config(config)


@pytest.mark.parametrize("change", ["extra","operation","binding","shared-obs","inventory","context","path"])
def test_invalid_config_refused(config,change):
    if change=="extra": config["command"]="shell"
    if change=="operation": config["operation_id"]="../escape"
    if change=="binding": config["binding"]="wrong"
    if change=="shared-obs": config["business_credentials"]=config["backup_credentials"]
    if change=="inventory": config["inventory"]["compute02"]="a"
    if change=="context": config["context"]=""
    if change=="path": config["journal_directory"]="relative"
    with pytest.raises(ValueError): cli.validate_config(config)


@pytest.fixture
def runtime(config,monkeypatch):
    monkeypatch.setattr(cli,"private_file",Mock(side_effect=lambda path:
        json.dumps(config).encode() if path==cli.CONFIG_PATH else b"private-test-value"))
    monkeypatch.setattr(cli,"private_directory",Mock())
    collector=Mock()
    collector.collect.return_value={"database":{"schema_revision":"0006_image_jobs"},"captured_at":"now"}
    monkeypatch.setattr(cli,"ActivationCollector",Mock(return_value=collector))
    engine=Mock()
    monkeypatch.setattr(cli,"create_engine",Mock(return_value=engine))
    monkeypatch.setattr(cli,"run_initial_activation",Mock(return_value={"status":"FROZEN"}))
    monkeypatch.setenv("FP_SSH_PASSWORD","private-test-value")
    return collector,engine


def test_audit_is_read_only_and_never_claims_isolation(runtime):
    collector,_=runtime
    assert cli.run("audit","owner")==dict(status="AUDITED_ONLY",activation_executed=False,
        schema_revision="0006_image_jobs",captured_at="now")
    collector.collect.assert_called_once()
    cli.create_engine.assert_not_called()
    cli.run_initial_activation.assert_not_called()


def test_activate_delegates_live_verifier_and_disposes_engine(config,runtime):
    collector,engine=runtime
    assert cli.run("activate","owner")=={"status":"FROZEN"}
    assert cli.create_engine.call_args.kwargs["poolclass"] is NullPool
    cli.run_initial_activation.assert_called_once_with(engine,collector,owner="owner",
        journal_directory=config["journal_directory"],**config['migration_job'])
    engine.dispose.assert_called_once()
    collector.collect.assert_not_called()  # parent calls prepare; no fabricated report passed


def test_activation_failure_disposes_and_never_retries(runtime):
    _,engine=runtime
    cli.run_initial_activation.side_effect=RuntimeError("uncertain")
    with pytest.raises(RuntimeError): cli.run("activate","owner")
    assert cli.run_initial_activation.call_count==1
    engine.dispose.assert_called_once()


def test_isolate_uses_fixed_certificate_and_never_connects_migration(config,runtime,monkeypatch):
    from ops.deploy import initial_isolation
    collector,_=runtime
    action=Mock(return_value={"status":"ISOLATED_ONLY","activation_executed":False})
    monkeypatch.setattr(initial_isolation,"isolate",action)
    assert cli.run("isolate","operator")["status"]=="ISOLATED_ONLY"
    action.assert_called_once_with(collector,journal_directory=config["journal_directory"],
        certificate="private-test-value")
    assert any(call.args==(cli.CERTIFICATE_PATH,) for call in cli.private_file.call_args_list)
    cli.create_engine.assert_not_called()
    cli.run_initial_activation.assert_not_called()


def test_isolation_failure_never_activates_or_retries(runtime,monkeypatch):
    from ops.deploy import initial_isolation
    action=Mock(side_effect=RuntimeError("partial isolation"))
    monkeypatch.setattr(initial_isolation,"isolate",action)
    with pytest.raises(RuntimeError,match="partial isolation"):
        cli.run("isolate","operator")
    assert action.call_count==1
    cli.create_engine.assert_not_called()
    cli.run_initial_activation.assert_not_called()


def test_legacy_restoration_is_explicit_and_does_not_connect_migrator(config,runtime,monkeypatch):
    from ops.deploy import initial_restore
    collector,_=runtime
    action=Mock(return_value={'status':'LEGACY_RESTORED'})
    monkeypatch.setattr(initial_restore,'restore_legacy',action)
    assert cli.run('restore-legacy','operator')['status']=='LEGACY_RESTORED'
    action.assert_called_once_with(collector,journal_directory=config['journal_directory'],
                                 certificate='private-test-value')
    cli.create_engine.assert_not_called()
    cli.run_initial_activation.assert_not_called()


def test_untrusted_file_refused_before_any_connection(runtime):
    cli.private_file.side_effect=ValueError("wrong permissions")
    with pytest.raises(ValueError): cli.run("activate","owner")
    cli.ActivationCollector.assert_not_called()
    cli.create_engine.assert_not_called()


def test_missing_ssh_refused_before_connection(runtime,monkeypatch):
    monkeypatch.delenv("FP_SSH_PASSWORD")
    with pytest.raises(ValueError): cli.run("activate","owner")
    cli.ActivationCollector.assert_not_called()


def test_audit_does_not_require_a_migration_password(config,runtime):
    original=cli.private_file.side_effect
    def read(path):
        if path==config['mysql']['password_file']:raise FileNotFoundError()
        return original(path)
    cli.private_file.side_effect=read
    assert cli.run('audit','owner')['status']=='AUDITED_ONLY'
    with pytest.raises(FileNotFoundError):cli.run('activate','owner')
    cli.run_initial_activation.assert_not_called()


@pytest.mark.parametrize("action,owner",[("open","owner"),("activate",""),("activate","x"*129)])
def test_invalid_action_owner_refused_before_file_read(runtime,action,owner):
    with pytest.raises(ValueError): cli.run(action,owner)
    cli.private_file.assert_not_called()
