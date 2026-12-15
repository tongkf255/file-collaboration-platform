import base64
import json
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from ops.deploy import prepare_initial_audit as prepare
from ops.deploy import initial_activation_cli as cli
from ops.deploy.test_initial_activation_cli import config


@pytest.fixture
def setup(config, tmp_path, monkeypatch):
    directory = tmp_path / 'maintenance'
    last = tmp_path / 'last-success.json'
    last.write_text(json.dumps({'release': 'm3-source'}))
    known = tmp_path / 'hostkeys'
    known.write_bytes(b'pinned-host-keys')
    source = tmp_path / 'source'
    source.mkdir()
    paths = {'/etc/file-platform-maintenance': directory,
             '/root/backups/mysql/identity/last-success.json': last}
    monkeypatch.setattr(prepare, 'Path', lambda value: paths.get(str(value), Path(value)))
    # The deployed configuration contains Linux paths; keep their semantics on Windows.
    monkeypatch.setattr(cli, 'Path', lambda value:
                        PurePosixPath(value) if str(value).startswith('/') else Path(value))
    monkeypatch.setattr(prepare.os, 'geteuid', lambda: 0, raising=False)
    monkeypatch.setattr(prepare, 'private_directory', Mock())
    monkeypatch.setattr(prepare, 'private_file', Mock(return_value=b'backup-credential'))
    monkeypatch.setattr(prepare.ssl, 'create_default_context', Mock())
    monkeypatch.setattr(prepare.subprocess, 'check_output', Mock(return_value='trusted-context\n'))
    values = dict(config['resources'], JOBS_ENVIRONMENT_BINDING=config['binding'])
    def kube(command, **kwargs):
        kind = command[command.index('get') + 1]
        name = command[command.index('get') + 2]
        if kind == 'configmap':
            body = {'data': values}
        elif kind == 'secret':
            body = {'data': {key: base64.b64encode(b'private-value').decode()
                            for key in ('access-key-id', 'secret-access-key')}}
        else:
            body = {'metadata': {'uid': 'namespace-uid' if name == 'file-platform' else 'cluster-uid'}}
        return Mock(stdout=json.dumps(body))
    monkeypatch.setattr(prepare.subprocess, 'run', Mock(side_effect=kube))
    monkeypatch.setattr(prepare, 'run', Mock(return_value={
        'status': 'AUDITED_ONLY', 'activation_executed': False,
        'schema_revision': '0006_image_jobs'}))
    args = dict(inventory=config['inventory'], known_hosts=known,
                certificate='public-certificate', image=config['migration_job']['image'],
                source_directory=source)
    return directory, args, values


def test_prepares_only_audit_with_no_migration_password(setup):
    directory, args, _ = setup
    result = prepare.prepare(**args)
    assert result['status'] == 'AUDIT_READY_ONLY'
    assert result['activation_executed'] is False
    prepare.run.assert_called_once_with('audit', 'codex-audit')
    config = json.loads((directory / 'initial.json').read_text())
    assert config['migration_job']['image'] == args['image']
    assert config['namespace_uid'] == 'namespace-uid'
    assert config['cluster_uid'] == 'cluster-uid'
    assert not (directory / 'migration-password').exists()
    assert 'private-value' not in json.dumps(result)
    assert {p.name for p in directory.iterdir()} == {
        'preparation.json', 'preparation-result.json', 'initial.json', 'business-obs.json',
        'known_hosts', 'entry-ca.pem', 'backups', 'journal'}
    for call in prepare.subprocess.run.call_args_list:
        assert 'get' in call.args[0]  # No cluster mutation command.


def test_existing_or_interrupted_preparation_refuses_overwrite(setup):
    directory, args, _ = setup
    directory.mkdir()
    sentinel = directory / 'initial.json'
    sentinel.write_text('retained-partial')
    with pytest.raises(ValueError, match='reconciliation'):
        prepare.prepare(**args)
    assert sentinel.read_text() == 'retained-partial'
    prepare.run.assert_not_called()
    prepare.subprocess.run.assert_not_called()


def test_audit_failure_retains_intent_and_never_retries(setup):
    directory, args, _ = setup
    prepare.run.side_effect = RuntimeError('audit failed')
    with pytest.raises(RuntimeError, match='audit failed'):
        prepare.prepare(**args)
    assert json.loads((directory / 'preparation.json').read_text())['status'] == 'PREPARING_AUDIT_ONLY'
    assert not (directory / 'preparation-result.json').exists()
    with pytest.raises(ValueError, match='reconciliation'):
        prepare.prepare(**args)
    assert prepare.run.call_count == 1


def test_binding_mismatch_refuses_before_private_installation(setup):
    directory, args, values = setup
    values['JOBS_ENVIRONMENT_BINDING'] = 'wrong'
    with pytest.raises(ValueError, match='binding'):
        prepare.prepare(**args)
    assert not directory.exists()
    prepare.run.assert_not_called()


def test_untrusted_source_refuses_before_cluster_read(setup):
    directory, args, _ = setup
    prepare.private_directory.side_effect = ValueError('untrusted source')
    with pytest.raises(ValueError, match='untrusted source'):
        prepare.prepare(**args)
    assert not directory.exists()
    prepare.subprocess.run.assert_not_called()
