import importlib.util
from pathlib import Path
import copy

import pytest

spec = importlib.util.spec_from_file_location('inventory', Path(__file__).with_name('inventory.py'))
inventory = importlib.util.module_from_spec(spec)
if Path(spec.origin).exists():
    spec.loader.exec_module(inventory)


def healthy():
    return {
        'nodes': [{'name': n, 'ready': True} for n in ('control', 'compute01', 'compute02')],
        'workloads': [{'name': n, 'desired': 1, 'ready': 1, 'current': True,
                       'images': [image], 'running_images': [[image]], 'rollout_complete': True}
                      for n, image in inventory.IMAGES.items()],
        'pvc': [{'name': n, 'phase': 'Bound'} for n in ('mysql-data', 'redis-data')],
        'schema': '0006_image_jobs', 'table_count': 27,
        'publication': {'phase': 'DEPLOYED', 'api_image': inventory.IMAGES['file-platform-api']},
        'backup': {'status': 'READY', 'schema_revision': '0006_image_jobs', 'completed_epoch': 1000},
        'readyz': {'status': 'ready'}, 'schema_check': 'SCHEMA_OK',
        'services': {'forward': 'active', 'backup': 'active'},
        'backup_service': {'Result': 'success', 'ExecMainStatus': '0'},
        'backup_timer': {'UnitFileState': 'enabled', 'NextElapseUSecRealtime': 'Fri next'},
        'https': {'/': 200, '/api/v1/auth/me': 401, '/api/v1/auth/csrf': 200, '/api/v1/spaces': 401},
        'cleaner': {'suspended': False, 'last_success_age_seconds': 100},
        'system_unready': [], 'errors': [],
    }


def test_accepts_current_m3_baseline():
    assert inventory.problems(healthy(), now=1100) == []


def test_accepts_verified_swr_copy_but_rejects_other_digest():
    data = healthy()
    for workload in data['workloads']:
        replacement = inventory.SWR_EQUIVALENTS.get(workload['images'][0])
        if replacement:
            workload['images'] = [replacement]
            workload['running_images'] = [[replacement]]
    assert inventory.problems(data, now=1100) == []
    data['workloads'][0]['images'] = [data['workloads'][0]['images'][0][:-1] + '0']
    assert 'image_drift:file-platform-api' in inventory.problems(data, now=1100)


@pytest.mark.parametrize('field,value', [
    ('nodes', []), ('workloads', []), ('pvc', []), ('schema', '0005_file_deletion'),
    ('table_count', 26), ('publication', {'phase': 'STARTED'}),
    ('backup', {}), ('readyz', {}), ('schema_check', ''), ('services', {}),
    ('https', {}), ('cleaner', {}), ('system_unready', ['unready']), ('errors', ['TimeoutError']),
    ('backup_service', {'Result': 'exit-code', 'ExecMainStatus': '1'}),
    ('backup_timer', {'UnitFileState': 'disabled'}),
])
def test_rejects_missing_or_failed_checks(field, value):
    data = healthy()
    data[field] = value
    assert inventory.problems(data, now=1100)


@pytest.mark.parametrize('change', [
    lambda d: d['nodes'][0].update(ready=False),
    lambda d: d['workloads'][0].update(current=False),
    lambda d: d['workloads'][0].update(ready=0),
    lambda d: d['workloads'][0].update(images=['unknown:latest']),
    lambda d: d['workloads'][0].update(running_images=[['old:version']]),
    lambda d: d['workloads'][0].update(rollout_complete=False),
    lambda d: d['workloads'][0].update(running_images=[]),
    lambda d: d['pvc'][0].update(phase='Pending'),
    lambda d: d['backup'].update(completed_epoch=-90000),
    lambda d: d['backup'].update(completed_epoch=1200),
    lambda d: d['backup'].update(schema_revision='0005_file_deletion'),
    lambda d: d['publication'].update(api_image='wrong'),
    lambda d: d['cleaner'].update(suspended=True),
    lambda d: d['cleaner'].update(last_success_age_seconds=900),
])
def test_rejects_unhealthy_or_drifted_state(change):
    data = copy.deepcopy(healthy())
    change(data)
    assert inventory.problems(data, now=1100)


def test_missing_complete_observation_fails_closed():
    assert inventory.problems({}, now=1100)


def test_boot_comparison_requires_valid_current_observation():
    spec = importlib.util.spec_from_file_location('check', Path(__file__).with_name('check.py'))
    check = importlib.util.module_from_spec(spec)
    if Path(spec.origin).exists():
        spec.loader.exec_module(check)
    boot = 'f0d2cac0-1933-4e2a-80c2-64e13a23f449'
    previous = {'output': 'date\nstart\n' + boot + '\n1000 2000\n'}
    assert check.boot_record('control', previous['output'], previous)['rebooted'] is False
    assert check.boot_record('control', previous['output'], {})['rebooted'] is True
    with pytest.raises(ValueError):
        check.boot_record('control', 'incomplete', previous)


def test_unknown_or_changed_host_key_is_never_accepted():
    # Paramiko itself implements key comparison; verify our constructor uses
    # its rejecting policy and only the explicitly supplied trust file.
    spec = importlib.util.spec_from_file_location('check', Path(__file__).with_name('check.py'))
    check = importlib.util.module_from_spec(spec)
    if Path(spec.origin).exists():
        spec.loader.exec_module(check)
    class Client:
        def load_host_keys(self, path): self.path = path
        def set_missing_host_key_policy(self, policy): self.policy = policy
    class SSH:
        SSHClient = Client
        class RejectPolicy: pass
    client = check.strict_client(SSH, 'trusted-hosts')
    assert client.path == 'trusted-hosts'
    assert isinstance(client.policy, SSH.RejectPolicy)


def test_publication_output_drops_unrecognized_fields():
    assert inventory.publication_fields({'phase': 'DEPLOYED', 'api_image': 'image',
        'password': 'must-not-leave-host'}) == {'phase': 'DEPLOYED', 'api_image': 'image'}
