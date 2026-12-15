"""Explicit reconciliation of exactly gate-closed / writers-untouched isolation.

Does not replay gate creation, timer stop, or an earlier scale request. Any
different partial state requires its own reconciliation, not this continuation.
"""
import copy
import json
from pathlib import Path

from file_platform.maintenance_activation import _save
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.scheduled_backup import private_file
from ops.deploy.initial_isolation import _command, _entry_probe
from ops.deploy import entry_gate, workloads


@serialized
def resume_closed_entry(collector, *, journal_directory, certificate, existing_config=False):
    if not isinstance(collector, ActivationCollector) or collector.namespace != 'file-platform':
        raise ValueError('Live formal collector required')
    directory = Path(journal_directory)
    private_directory(directory)
    environment = collector.resources['JOBS_ENVIRONMENT_ID']
    import re
    if not re.fullmatch(r'[a-z0-9-]{1,64}', environment): raise ValueError('Invalid environment')
    result_path = directory / ('initial-isolation-' + environment + '-result.json')
    intent = directory / ('initial-isolation-resume-' + environment + '.json')
    if result_path.exists() or intent.exists() or any(directory.glob('initial-parent-*')) or any(directory.glob('initial-job-*')) or any(directory.glob('initial-restore-*')):
        raise ValueError('Existing continuation or subsequent action requires reconciliation')
    saved = json.loads(private_file(directory / ('initial-isolation-' + environment + '.json'), limit=1024**2))
    if (saved['operation'] != collector.operation_id or saved['namespace_uid'] != collector.namespace_uid
            or saved['cluster_uid'] != collector.cluster_uid or saved['environment'] != environment):
        raise ValueError('Isolation intent identity mismatch')
    report = collector.collect()
    db = report['database']
    if (report['cluster_namespace_uid'] != collector.cluster_uid or db['schema_revision'] != '0006_image_jobs'
            or db['environments'] != [dict(id=environment, binding=collector.binding, recovery_mode=0)]
            or any(db[key] for key in ('transactions', 'uploads', 'objects', 'running_jobs',
                                      'uncertain_attempts', 'downloads', 'cleanup_history'))):
        raise ValueError('Current legacy state differs')
    units = [dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
             for block in report['backup_units'].strip().split('\n\n')]
    if ({u.get('Id') for u in units} != {'file-platform-backup.timer', 'file-platform-backup.service'}
            or any((u.get('ActiveState') not in (('active','inactive') if existing_config and u.get('Id')=='file-platform-backup.timer' else ('inactive',))) or u.get('MainPID', '0') != '0' for u in units)):
        raise ValueError('Backup boundary differs')
    objects = {obj['metadata']['name']: obj for obj in report['cluster']['deployments']['items']}
    web = objects['file-platform-web']
    previous = saved['workloads']['file-platform-web']
    if existing_config:
        if web['metadata']['uid'] != previous['metadata']['uid'] or web['spec'] != previous['spec']:
            raise ValueError('Open entry changed since isolation intent')
        expected = entry_gate.config_map(collector.namespace)
        actual = json.loads(_command(['kubectl','--context',collector.context,'-n',collector.namespace,'get','configmap',expected['metadata']['name'],'-o','json']))
        if actual.get('data') != expected['data'] or actual.get('immutable') is not True or actual.get('binaryData'):
            raise ValueError('Existing gate configuration differs')
        gate = entry_gate.gate_patch(web,web['metadata']['uid'],web['metadata']['resourceVersion'],close=True)
    else:
        remove = entry_gate.gate_patch(web, web['metadata']['uid'], web['metadata']['resourceVersion'], close=False)
        normalized = copy.deepcopy(web['spec'])
        normalized['strategy'] = previous['spec']['strategy']
        normalized['template']['spec']['containers'][0]['volumeMounts'] = remove[-2]['value']
        normalized['template']['spec']['volumes'] = remove[-1]['value']
        if web['metadata']['uid'] != previous['metadata']['uid'] or normalized != previous['spec']:
            raise ValueError('Closed entry differs from intent')
        _entry_probe(certificate)
    patches = []
    for name in ('file-platform-api', 'file-platform-dispatcher', 'file-platform-worker'):
        obj, previous = objects[name], saved['workloads'][name]
        if obj['metadata']['uid'] != previous['metadata']['uid'] or obj['spec'] != previous['spec']:
            raise ValueError('Writer already changed; do not replay scale')
        patches.append((name, workloads.scale_patch(obj, obj['metadata']['uid'], obj['metadata']['resourceVersion'], 0)))
    cleaner = next(obj for obj in report['cluster']['cronjobs']['items'] if obj['metadata']['name'] == 'file-platform-cleaner')
    previous = saved['cleaner']
    if cleaner['metadata']['uid'] != previous['metadata']['uid'] or cleaner['spec'] != previous['spec']:
        raise ValueError('Cleaner already changed')
    if any(j.get('status', {}).get('active', 0) or not (j.get('status', {}).get('succeeded', 0) or j.get('status', {}).get('failed', 0)) for j in report['cluster']['jobs']['items']):
        raise ValueError('Active Job requires waiting')
    _save(intent, dict(status='INTENT', operation_id=collector.operation_id, observed_at=report['captured_at'],
                       boundary='existing-config-open-entry' if existing_config else 'gate-closed-writers-untouched'))
    base = ['kubectl', '--context', collector.context, '-n', collector.namespace]
    if existing_config:
        _command(['systemctl','stop','file-platform-backup.timer'])
        _command([*base,'patch','deployment','file-platform-web','--type=json','-p',json.dumps(gate)])
        _command([*base,'rollout','status','deployment/file-platform-web','--timeout=150s'])
        _entry_probe(certificate)
    meta = cleaner['metadata']
    suspend = [dict(op='test', path='/metadata/uid', value=meta['uid']),
        dict(op='test', path='/metadata/resourceVersion', value=meta['resourceVersion']),
        dict(op='add', path='/spec/suspend', value=True)]
    _command([*base, 'patch', 'cronjob', 'file-platform-cleaner', '--type=json', '-p', json.dumps(suspend)])
    for name, patch in patches:
        _command([*base, 'patch', 'deployment', name, '--type=json', '-p', json.dumps(patch)])
        _command([*base, 'rollout', 'status', 'deployment/' + name, '--timeout=150s'])
    final = collector.collect()
    collector.quiesced_at = final['captured_at']
    collector._isolation(final)
    _entry_probe(certificate)
    result = dict(status='ISOLATED_ONLY', operation_id=collector.operation_id, captured_at=final['captured_at'],
                  activation_executed=False, reconciled_from='gate-closed-writers-untouched')
    _save(result_path, result)
    return result
