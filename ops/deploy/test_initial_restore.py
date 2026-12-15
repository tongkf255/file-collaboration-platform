import copy
import json
from unittest.mock import Mock

import pytest

from ops.deploy import initial_restore as restore
from ops.deploy import entry_gate
from ops.deploy.test_initial_isolation import setup


@pytest.fixture
def prepared(setup, monkeypatch, request):
    collector, directory, report = setup
    if getattr(request, 'param', None) == 'rolling':
        report['cluster']['deployments']['items'][0]['spec']['strategy'] = dict(
            type='RollingUpdate', rollingUpdate=dict(maxSurge='25%', maxUnavailable='25%'))
    original = {obj['metadata']['name']: copy.deepcopy(obj) for obj in report['cluster']['deployments']['items']}
    for obj in report['cluster']['deployments']['items']:
        if obj['metadata']['name'] != 'file-platform-web':
            obj['spec']['replicas'] = 0
    web = report['cluster']['deployments']['items'][0]
    patch = entry_gate.gate_patch(web, web['metadata']['uid'], web['metadata']['resourceVersion'], close=True)
    web['spec']['template']['spec']['containers'][0]['volumeMounts'] = patch[-2]['value']
    web['spec']['template']['spec']['volumes'] = patch[-1]['value']
    web['spec']['strategy'] = dict(type='Recreate')
    cleaner = copy.deepcopy(report['cluster']['cronjobs']['items'][0])
    report['cluster']['cronjobs']['items'][0]['spec']['suspend'] = True
    saved = dict(operation='first', environment='production', namespace_uid='ns', cluster_uid='cluster-uid',
                 workloads=original, cleaner=cleaner)
    done = dict(status='ISOLATED_ONLY', operation_id='first')
    (directory / 'initial-isolation-production.json').write_text(json.dumps(saved))
    (directory / 'initial-isolation-production-result.json').write_text(json.dumps(done))
    monkeypatch.setattr(restore, 'private_file', lambda path, **kwargs: path.read_bytes())
    monkeypatch.setattr(restore, 'private_directory', Mock())
    monkeypatch.setattr(restore, '_entry_probe', Mock())
    monkeypatch.setattr(restore, '_business_probe', Mock())
    def command(args):
        if 'is-active' in args:
            return 'active\n'
        if 'exec' in args:
            return '{"status":"ready"}'
        return ''
    monkeypatch.setattr(restore, '_command', Mock(side_effect=command))
    collector._run = Mock(return_value='0')
    collector._objects = Mock()
    def current(*args):
        if args[1] == 'cronjob':
            return copy.deepcopy(cleaner)
        name = args[2]
        if name == 'file-platform-web':
            return copy.deepcopy(web)
        obj = copy.deepcopy(original[name])
        obj['metadata']['generation'] = 2
        obj['status'] = dict(observedGeneration=2, replicas=1, updatedReplicas=1,
                             readyReplicas=1, availableReplicas=1)
        return obj
    collector._kube = Mock(side_effect=current)
    return collector, directory, report


def execute(prepared):
    collector, directory, _ = prepared
    return restore.restore_legacy(collector, journal_directory=directory, certificate='test-cert')


def test_restore_requires_health_before_opening_and_retains_evidence(prepared):
    collector, directory, _ = prepared
    result = execute(prepared)
    assert result['status'] == 'LEGACY_RESTORED'
    assert result['migration_executed'] is False
    commands = [call.args[0] for call in restore._command.call_args_list]
    health = next(i for i, cmd in enumerate(commands) if 'exec' in cmd)
    gate = next(i for i, cmd in enumerate(commands) if 'patch' in cmd and 'file-platform-web' in cmd)
    assert health < gate
    assert commands[-1] == ['systemctl', 'is-active', 'file-platform-backup.timer']
    assert (directory / 'initial-restore-production-result.json').exists()
    with pytest.raises(ValueError, match='intent'):
        execute(prepared)
    assert len(restore._command.call_args_list) == len(commands)


@pytest.mark.parametrize('prepared', ['rolling'], indirect=True)
def test_restore_restores_original_rolling_strategy(prepared):
    assert execute(prepared)['status'] == 'LEGACY_RESTORED'
    command = next(call.args[0] for call in restore._command.call_args_list
                   if 'patch' in call.args[0] and 'file-platform-web' in call.args[0])
    patch = json.loads(command[command.index('-p') + 1])
    assert patch[-1] == dict(op='replace', path='/spec/strategy',
        value=dict(type='RollingUpdate', rollingUpdate=dict(maxSurge='25%', maxUnavailable='25%')))


@pytest.mark.parametrize('failure', ['parent', 'job', 'partial-schema', 'isolation', 'workload', 'web', 'cleaner', 'obs'])
def test_changed_or_migrating_environment_refuses_before_mutation(prepared, failure):
    collector, directory, report = prepared
    if failure in ('parent', 'job'):
        (directory / ('initial-' + failure + '-production.json')).write_text('{}')
    if failure == 'partial-schema':
        collector._run.return_value = '1'
    if failure == 'isolation':
        collector._isolation.side_effect = ValueError('not isolated')
    if failure == 'workload':
        report['cluster']['deployments']['items'][1]['spec']['replicas'] = 1
    if failure == 'web':
        report['cluster']['deployments']['items'][0]['metadata']['uid'] = 'replaced'
    if failure == 'cleaner':
        report['cluster']['cronjobs']['items'][0]['metadata']['uid'] = 'replaced'
    if failure == 'obs':
        collector._objects.side_effect = ValueError('object mismatch')
    with pytest.raises(ValueError):
        execute(prepared)
    restore._command.assert_not_called()
    assert not (directory / 'initial-restore-production.json').exists()


def test_uncertain_restore_is_not_replayed_or_automatically_opened(prepared):
    _, directory, _ = prepared
    restore._command.side_effect = RuntimeError('uncertain')
    with pytest.raises(RuntimeError):
        execute(prepared)
    assert (directory / 'initial-restore-production.json').exists()
    assert not (directory / 'initial-restore-production-result.json').exists()
    restore._business_probe.assert_not_called()
    with pytest.raises(ValueError, match='intent'):
        execute(prepared)
    assert restore._command.call_count == 1


def test_failed_health_never_removes_gate(prepared):
    restore._command.side_effect = lambda args: '{}' if 'exec' in args else ''
    with pytest.raises(RuntimeError, match='not ready'):
        execute(prepared)
    commands = [call.args[0] for call in restore._command.call_args_list]
    assert not any('patch' in cmd and 'file-platform-web' in cmd for cmd in commands)
    restore._business_probe.assert_not_called()


@pytest.mark.parametrize('change', ['image', 'uid', 'not-ready', 'cleaner'])
def test_late_workload_change_never_opens_entry(prepared, change):
    collector, _, _ = prepared
    original = collector._kube.side_effect
    def changed(*args):
        obj = original(*args)
        if args[2] == 'file-platform-api':
            if change == 'image': obj['spec']['template'] = {'changed': True}
            if change == 'uid': obj['metadata']['uid'] = 'replacement'
            if change == 'not-ready': obj['status']['readyReplicas'] = 0
        if args[2] == 'file-platform-cleaner' and change == 'cleaner':
            obj['spec']['schedule'] = 'changed'
        return obj
    collector._kube.side_effect = changed
    with pytest.raises(RuntimeError, match='retain gate'):
        execute(prepared)
    assert not any('patch' in call.args[0] and 'file-platform-web' in call.args[0]
                   for call in restore._command.call_args_list)
