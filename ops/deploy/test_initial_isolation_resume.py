import copy
import json
from unittest.mock import Mock
import urllib.error
import pytest
from ops.deploy import initial_isolation_resume as resume
from ops.deploy import initial_isolation
from ops.deploy.test_initial_restore import prepared
from ops.deploy.test_initial_isolation import setup


@pytest.fixture
def partial(prepared, monkeypatch):
    collector, directory, report = prepared
    saved = json.loads((directory / 'initial-isolation-production.json').read_text())
    (directory / 'initial-isolation-production-result.json').unlink()
    for index, obj in enumerate(report['cluster']['deployments']['items']):
        if obj['metadata']['name'] != 'file-platform-web':
            report['cluster']['deployments']['items'][index] = copy.deepcopy(saved['workloads'][obj['metadata']['name']])
    report['cluster']['cronjobs']['items'] = [saved['cleaner']]
    report['backup_units'] = 'Id=file-platform-backup.timer\nActiveState=inactive\nMainPID=0\n\nId=file-platform-backup.service\nActiveState=inactive\nMainPID=0'
    monkeypatch.setattr(resume, 'private_directory', Mock())
    monkeypatch.setattr(resume, 'private_file', lambda path, **kwargs: path.read_bytes())
    monkeypatch.setattr(resume, '_entry_probe', Mock())
    monkeypatch.setattr(resume, '_command', Mock())
    return collector, directory, report


def execute(partial):
    collector, directory, _ = partial
    return resume.resume_closed_entry(collector, journal_directory=directory, certificate='cert')


def test_only_remaining_actions_are_sent_once(partial):
    assert execute(partial)['status'] == 'ISOLATED_ONLY'
    commands = [call.args[0] for call in resume._command.call_args_list]
    assert len(commands) == 7
    assert not any('create' in cmd or 'systemctl' in cmd or 'file-platform-web' in cmd for cmd in commands)
    with pytest.raises(ValueError): execute(partial)
    assert resume._command.call_count == 7


@pytest.mark.parametrize('change', ['writer', 'cleaner', 'timer', 'schema', 'entry'])
def test_other_partial_state_refuses_without_mutation(partial, change):
    _, _, report = partial
    if change == 'writer': report['cluster']['deployments']['items'][1]['spec']['replicas'] = 0
    if change == 'cleaner': report['cluster']['cronjobs']['items'][0]['spec']['suspend'] = True
    if change == 'timer': report['backup_units'] = ''
    if change == 'schema': report['database']['schema_revision'] = '0007_maintenance'
    if change == 'entry': resume._entry_probe.side_effect = RuntimeError('not confirmed')
    with pytest.raises((ValueError, RuntimeError)): execute(partial)
    resume._command.assert_not_called()


def test_entry_reconnection_retries_only_reads(monkeypatch):
    probe = Mock(side_effect=[urllib.error.URLError('reconnecting'), None])
    monkeypatch.setattr(initial_isolation, '_entry_probe_once', probe)
    monkeypatch.setattr(initial_isolation.time, 'sleep', Mock())
    initial_isolation._entry_probe('cert')
    assert probe.call_count == 2
    probe.reset_mock(side_effect=True)
    probe.side_effect = RuntimeError('wrong HTTP response')
    with pytest.raises(RuntimeError): initial_isolation._entry_probe('cert')
    assert probe.call_count == 1

@pytest.mark.parametrize('mismatch',[False,True])
def test_existing_config_open_entry_continuation(partial,mismatch):
    collector,directory,report=partial
    saved=json.loads((directory/'initial-isolation-production.json').read_text())
    report['cluster']['deployments']['items']=[copy.deepcopy(x) for x in saved['workloads'].values()]
    expected=resume.entry_gate.config_map(collector.namespace)
    if mismatch:expected['data']={'nginx.conf':'wrong'}
    resume._command.side_effect=lambda cmd: json.dumps(expected) if 'get' in cmd else ''
    if mismatch:
        with pytest.raises(ValueError):resume.resume_closed_entry(collector,journal_directory=directory,certificate='cert',existing_config=True)
        assert resume._command.call_count==1
    else:
        assert resume.resume_closed_entry(collector,journal_directory=directory,certificate='cert',existing_config=True)['status']=='ISOLATED_ONLY'
        commands=[x.args[0] for x in resume._command.call_args_list]
        assert not any('create' in c for c in commands)
        assert ['systemctl','stop','file-platform-backup.timer'] in commands
