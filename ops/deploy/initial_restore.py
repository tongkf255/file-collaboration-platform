"""Explicitly end a completed pre-migration rehearsal, restoring its M3 snapshot.

This is not a migration rollback or partial-failure recovery. Any parent/Job
intent, changed schema, changed workload or uncertain command refuses replay.
"""
import copy
import json
from pathlib import Path
import shlex
import ssl
import urllib.error
import urllib.request

from file_platform.maintenance_activation import _save
from ops.deploy import entry_gate, workloads
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.initial_isolation import _command, _entry_probe, _retry_transport
from ops.deploy.scheduled_backup import private_file
from ops.deploy.initial_action_lock import serialized


def _business_probe(certificate):
    return _retry_transport(_business_probe_once, certificate)


def _business_probe_once(certificate):
    context = ssl.create_default_context(cadata=certificate)
    for path, expected in (('/', 200), ('/api/v1/auth/me', 401), ('/healthz', 200)):
        try:
            response = urllib.request.urlopen('https://localhost:18443' + path,
                                              context=context, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            response.read(8192)
            if response.status != expected:
                raise RuntimeError('Restored entry not confirmed')


@serialized
def restore_legacy(collector, *, journal_directory, certificate):
    if not isinstance(collector, ActivationCollector) or collector.namespace != 'file-platform':
        raise ValueError('Live formal activation collector required')
    directory = Path(journal_directory)
    private_directory(directory)
    environment = collector.resources['JOBS_ENVIRONMENT_ID']
    import re
    if not re.fullmatch(r'[a-z0-9-]{1,64}', environment):
        raise ValueError('Invalid environment')
    intent = directory / ('initial-restore-' + environment + '.json')
    if intent.exists() or list(directory.glob('initial-parent-*')) or list(directory.glob('initial-job-*')):
        raise ValueError('Prior restoration or migration intent requires reconciliation')
    saved = json.loads(private_file(directory / ('initial-isolation-' + environment + '.json'), limit=1024**2))
    result = json.loads(private_file(directory / ('initial-isolation-' + environment + '-result.json')))
    if (saved['operation'] != collector.operation_id or saved['environment'] != environment
            or saved['namespace_uid'] != collector.namespace_uid or saved['cluster_uid'] != collector.cluster_uid
            or result['status'] != 'ISOLATED_ONLY' or result['operation_id'] != collector.operation_id):
        raise ValueError('Completed isolation for this operation required')
    ssl.create_default_context(cadata=certificate)
    report = collector.collect()
    collector.quiesced_at = report['captured_at']
    collector._isolation(report)
    # A stale Alembic revision alone cannot rule out interrupted additive DDL.
    query = "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='file_platform' AND table_name IN ('environment_controls','maintenance_runs','environment_executions','maintenance_steps');"
    count = collector._run(['kubectl', '--context', collector.context, '--request-timeout=10s',
        '-n', collector.namespace, 'exec', 'mysql-0', '--', 'sh', '-ec',
        'MYSQL_PWD="$(cat /run/mysql-auth/root-password)" exec mysql -u root -N -B -e ' + shlex.quote(query)],
        json_output=False)
    if count != '0':
        raise ValueError('Maintenance schema exists; legacy restoration forbidden')
    collector._objects(report['database'])
    _entry_probe(certificate)
    objects = {obj['metadata']['name']: obj for obj in report['cluster']['deployments']['items']}
    patches = []
    for name in ('file-platform-api', 'file-platform-dispatcher', 'file-platform-worker'):
        current, previous = objects[name], saved['workloads'][name]
        expected = copy.deepcopy(previous['spec'])
        expected['replicas'] = 0
        if current['metadata']['uid'] != previous['metadata']['uid'] or current['spec'] != expected:
            raise ValueError('Legacy workload changed; restoration refused')
        patches.append((name, workloads.scale_patch(current, current['metadata']['uid'],
            current['metadata']['resourceVersion'], previous['spec']['replicas'])))
    web, previous_web = objects['file-platform-web'], saved['workloads']['file-platform-web']
    gate = entry_gate.gate_patch(web, web['metadata']['uid'], web['metadata']['resourceVersion'], close=False)
    expected_web = copy.deepcopy(web['spec'])
    expected_web['template']['spec']['containers'][0]['volumeMounts'] = gate[-2]['value']
    expected_web['template']['spec']['volumes'] = gate[-1]['value']
    expected_web['strategy'] = copy.deepcopy(previous_web['spec']['strategy'])
    if web['metadata']['uid'] != previous_web['metadata']['uid'] or expected_web != previous_web['spec']:
        raise ValueError('Legacy entry changed; restoration refused')
    cleaner = next(obj for obj in report['cluster']['cronjobs']['items']
                   if obj['metadata']['name'] == 'file-platform-cleaner')
    previous_cleaner = saved['cleaner']
    expected_cleaner = copy.deepcopy(previous_cleaner['spec'])
    expected_cleaner['suspend'] = True
    if cleaner['metadata']['uid'] != previous_cleaner['metadata']['uid'] or cleaner['spec'] != expected_cleaner:
        raise ValueError('Legacy cleaner changed; restoration refused')
    meta = cleaner['metadata']
    unsuspend = [dict(op='test', path='/metadata/uid', value=meta['uid']),
        dict(op='test', path='/metadata/resourceVersion', value=meta['resourceVersion']),
        dict(op='replace', path='/spec/suspend', value=previous_cleaner['spec'].get('suspend', False))]
    _save(intent, dict(status='INTENT', operation_id=collector.operation_id,
        schema_revision='0006_image_jobs', migration_executed=False))
    base = ['kubectl', '--context', collector.context, '-n', collector.namespace]
    for name, patch in patches:
        _command([*base, 'patch', 'deployment', name, '--type=json', '-p', json.dumps(patch)])
        _command([*base, 'rollout', 'status', 'deployment/' + name, '--timeout=150s'])
    ready = _command([*base, 'exec', 'deployment/file-platform-api', '-c', 'api', '--', 'python', '-c',
        "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=5).read().decode())"])
    if json.loads(ready) != {'status': 'ready'}:
        raise RuntimeError('Restored legacy API not ready; retain closed entry')
    _command([*base, 'patch', 'cronjob', 'file-platform-cleaner', '--type=json', '-p', json.dumps(unsuspend)])
    # rollout/exec may follow a replaced Deployment; rebind every final object
    # to the original snapshot before removing the external business gate.
    final_report = collector.collect()
    if final_report['database']['schema_revision'] != '0006_image_jobs':
        raise RuntimeError('Legacy schema changed; retain gate')
    for name in ('file-platform-api', 'file-platform-dispatcher', 'file-platform-worker'):
        current = collector._kube('get', 'deployment', name, '-n', collector.namespace)
        previous = saved['workloads'][name]
        status = current.get('status', {})
        replicas = previous['spec']['replicas']
        if (current['metadata']['uid'] != previous['metadata']['uid'] or current['spec'] != previous['spec']
                or status.get('observedGeneration') != current['metadata']['generation']
                or any(status.get(key, 0) != replicas for key in
                       ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))):
            raise RuntimeError('Restored workload identity or readiness changed; retain gate')
    current_cleaner = collector._kube('get', 'cronjob', 'file-platform-cleaner', '-n', collector.namespace)
    restored_cleaner = copy.deepcopy(previous_cleaner['spec'])
    restored_cleaner['suspend'] = previous_cleaner['spec'].get('suspend', False)
    if (current_cleaner['metadata']['uid'] != previous_cleaner['metadata']['uid']
            or current_cleaner['spec'] != restored_cleaner):
        raise RuntimeError('Restored cleaner changed; retain gate')
    current_web = collector._kube('get', 'deployment', 'file-platform-web', '-n', collector.namespace)
    if current_web['metadata']['uid'] != web['metadata']['uid'] or current_web['spec'] != web['spec']:
        raise RuntimeError('Closed entry changed; retain gate')
    gate = entry_gate.gate_patch(current_web, current_web['metadata']['uid'],
                                 current_web['metadata']['resourceVersion'], close=False)
    gate.append(dict(op='replace', path='/spec/strategy', value=previous_web['spec']['strategy']))
    _command([*base, 'patch', 'deployment', 'file-platform-web', '--type=json', '-p', json.dumps(gate)])
    _command([*base, 'rollout', 'status', 'deployment/file-platform-web', '--timeout=150s'])
    _business_probe(certificate)
    _command(['systemctl', 'start', 'file-platform-backup.timer'])
    if _command(['systemctl', 'is-active', 'file-platform-backup.timer']).strip() != 'active':
        raise RuntimeError('Backup timer restoration not confirmed')
    final = dict(status='LEGACY_RESTORED', operation_id=collector.operation_id,
                 schema_revision='0006_image_jobs', migration_executed=False)
    _save(directory / ('initial-restore-' + environment + '-result.json'), final)
    return final
