import importlib.util
from pathlib import Path

import pytest

TARGET = dict(context='trusted', cluster_uid='cluster-uid', namespace_uid='namespace-uid')


@pytest.mark.parametrize('replies', [[b'0006_image_jobs'], [b'0007_maintenance', b'3']])
def test_incompatible_or_partial_schema_cannot_mutate_identities(monkeypatch, replies):
    spec = importlib.util.spec_from_file_location('database_provision', Path(__file__).with_name('provision_database.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr('ops.deploy.cluster_target.verify_target', lambda **kwargs: None)
    observed = []
    def execute(args, data=None):
        observed.append((args, data))
        assert data.decode().startswith('SELECT ')
        return replies[len(observed)-1]
    monkeypatch.setattr(module, 'run', execute)
    with pytest.raises(RuntimeError): module.provision('auth-check-aabbccdd', 'test_unit', 'mysql-test', **TARGET)
    assert len(observed) == len(replies)


def test_release_operator_can_read_only_compatibility_columns():
    from ops.iam.provision_database import MAINTENANCE_OPERATOR_GRANTS
    assert MAINTENANCE_OPERATOR_GRANTS.get('image_jobs') == 'SELECT(environment_id,task_schema_version)'


def test_wrong_target_refused_before_secret_or_sql(monkeypatch):
    from ops.iam import provision_database as module
    observed=[]
    def reject(**kwargs):
        assert kwargs == dict(namespace='auth-check-aabbccdd', **TARGET)
        raise ValueError('Target changed')
    monkeypatch.setattr('ops.deploy.cluster_target.verify_target',reject)
    monkeypatch.setattr(module,'run',lambda *args,**kwargs:observed.append(args))
    with pytest.raises(ValueError):module.provision('auth-check-aabbccdd','test_unit','mysql-test',**TARGET)
    assert observed==[]


def test_every_install_command_uses_explicit_context(monkeypatch):
    from ops.iam import provision_database as module
    import base64,json
    checked=[];commands=[]
    monkeypatch.setattr('ops.deploy.cluster_target.verify_target',lambda **kwargs:checked.append(kwargs))
    def execute(args,data=None):
        commands.append(args)
        assert checked
        assert args[:5]==['kubectl','--context','trusted','-n','auth-check-aabbccdd']
        if args[5]=='get':return json.dumps({'data':{'password':base64.b64encode(b'existing123').decode()}}).encode()
        sql=data.decode()
        if 'SELECT version_num' in sql:return b'0007_maintenance'
        if 'information_schema.tables' in sql:return b'4'
        if 'FROM mysql.user' in sql:return b'1'
        assert sql.startswith('GRANT ')
        return b''
    monkeypatch.setattr(module,'run',execute)
    module.provision('auth-check-aabbccdd','test_unit','mysql-test',**TARGET)
    assert len(checked)==1 and len(commands)>10


def test_mismatched_server_stops_before_schema_or_secrets(monkeypatch):
    from ops.iam import provision_database as module
    monkeypatch.setattr('ops.deploy.cluster_target.verify_target',lambda **kwargs:None)
    seen=[]
    def run(args,data=None):
        seen.append(data);return b'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
    monkeypatch.setattr(module,'run',run)
    with pytest.raises(RuntimeError):module.provision('auth-check-aabbccdd','test_unit','mysql-test',
        **TARGET,expected_server_uuid='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
    assert seen==[b'SELECT @@server_uuid;']


def test_authority_loss_after_command_prevents_following_command(monkeypatch):
    from ops.iam import provision_database as module
    monkeypatch.setattr('ops.deploy.cluster_target.verify_target',lambda **kwargs:None)
    checks=[];commands=[]
    def authority():
        checks.append(1)
        if commands:raise RuntimeError('lost owner')
    monkeypatch.setattr(module,'run',lambda *args,**kwargs:commands.append(args) or b'0007_maintenance')
    with pytest.raises(RuntimeError):module.provision('auth-check-aabbccdd','test_unit','mysql-test',**TARGET,check_authority=authority)
    assert len(commands)==1 and len(checks)==3
