import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from file_platform.config import DatabaseSettings
from file_platform.jobs import resource_binding
from ops.deploy.test_initial_job import args


def test_child_supplies_same_dedicated_settings_to_alembic(args,tmp_path,monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    child=importlib.import_module('initial_job_child')
    config=dict(resources=args['resources'],binding=resource_binding(args['resources']),
        operation_id=args['operation_id'],owner=args['owner'],server_uuid=args['server_uuid'])
    configuration=tmp_path/'config.json';configuration.write_text(json.dumps(config))
    password=tmp_path/'password';password.write_text('isolated-test-password')
    def path(value):
        if value=='/journal':return SimpleNamespace(lstat=lambda:SimpleNamespace(st_mode=0o40700,st_uid=0))
        return {'/migration/config.json':configuration,'/migration-auth/password':password}[value]
    monkeypatch.setattr(child,'Path',path)
    monkeypatch.setenv('POD_NAMESPACE','file-platform');monkeypatch.setenv('POD_UID','pod-uid')
    for name in ('MYSQL_HOST','MYSQL_PORT','MYSQL_DATABASE','MYSQL_USER','MYSQL_PASSWORD_FILE'):
        monkeypatch.delenv(name,raising=False)
    monkeypatch.setattr(child,'read_line',lambda *_args,**_kwargs:json.dumps(dict(kind='start',operation_id=args['operation_id'],pod_uid='pod-uid')).encode())
    engine=Mock();monkeypatch.setattr(child,'create_engine',Mock(return_value=engine))
    # Alembic's installed env.py still loads DatabaseSettings even with a supplied connection.
    def migrate(*_args,**_kwargs):
        import os
        assert os.environ.get('MYSQL_HOST')=='mysql'
        assert os.environ.get('MYSQL_DATABASE')=='file_platform'
        assert os.environ.get('MYSQL_USER')=='filemigrate'
        assert os.environ.get('MYSQL_PASSWORD_FILE')=='/migration-auth/password'
        assert 'isolated-test-password' not in os.environ.values()
        return dict(status='FROZEN')
    monkeypatch.setattr(child,'activate_initial',migrate)
    child.run()
    engine.dispose.assert_called_once()
