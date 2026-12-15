"""Read-only control-node recovery audit. No apply, migration or repair actions."""
import json
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

IMAGES = {
    'file-platform-api': 'localhost/file-platform-api:auth-5fdaa519347a',
    'file-platform-worker': 'localhost/file-platform-api:auth-5fdaa519347a',
    'file-platform-dispatcher': 'localhost/file-platform-api:auth-5fdaa519347a',
    'file-platform-web': 'localhost/file-platform-web:web-b3a556c936f1',
    'mysql': 'docker.io/library/mysql:8.4.11@sha256:80f4933e3835f9dc4d35a28ec500d7986cb4414e6c6821c5461239cb7beb8995',
    'redis': 'docker.io/library/redis:8.2.10@sha256:a1da393d1b8099236b645f1471d2e93bcdcdcbbf7e829b38bcc9b71227f0a901',
    'redis-jobs': 'docker.io/library/redis:8.2.10@sha256:a1da393d1b8099236b645f1471d2e93bcdcdcbbf7e829b38bcc9b71227f0a901',
}
NODES = {'node-01': 'control', 'node-02': 'compute01', 'node-03': 'compute02'}
# Exact byte-identical M3 copies verified on 2026-10-19; no arbitrary registry aliases.
SWR_EQUIVALENTS = {
    'localhost/file-platform-api:auth-5fdaa519347a': 'swr.cn-north-4.myhuaweicloud.com/file-platform/api@sha256:85e70b2672c9e0c39279fca20a8a80b5cc6db869bc8064e73cbc5bf647075d31',
    'localhost/file-platform-web:web-b3a556c936f1': 'swr.cn-north-4.myhuaweicloud.com/file-platform/web@sha256:d4b1fac4c4158ed285850724a3673af184f002cf6574501c9388f89fdcd667dc',
}
HTTP = {'/': 200, '/api/v1/auth/me': 401, '/api/v1/auth/csrf': 200, '/api/v1/spaces': 401}


def publication_fields(value):
    return {k: value[k] for k in ('phase', 'api_image', 'updated_at') if k in value}


def problems(data, now=None):
    """A conservative check against the accepted M3 baseline, not M4 acceptance."""
    now = time.time() if now is None else now
    issues = list(data.get('errors', []))
    nodes = {x['name']: x for x in data.get('nodes', [])}
    for name in NODES.values():
        if not nodes.get(name, {}).get('ready'):
            issues.append('node_not_ready:' + name)
    workloads = {x['name']: x for x in data.get('workloads', [])}
    for name, image in IMAGES.items():
        x = workloads.get(name, {})
        allowed = [[image]]
        if image in SWR_EQUIVALENTS:
            allowed.append([SWR_EQUIVALENTS[image]])
        if x.get('desired', 0) < 1 or x.get('ready', 0) != x.get('desired') or not x.get('current'):
            issues.append('workload_not_ready:' + name)
        if x.get('images') not in allowed:
            issues.append('image_drift:' + name)
        if (not x.get('rollout_complete') or len(x.get('running_images', [])) != x.get('desired')
                or any(images != x.get('images') or images not in allowed for images in x.get('running_images', []))):
            issues.append('running_version_mismatch:' + name)
    pvc = {x['name']: x['phase'] for x in data.get('pvc', [])}
    for name in ('mysql-data', 'redis-data'):
        if pvc.get(name) != 'Bound':
            issues.append('volume_not_bound:' + name)
    if data.get('schema') != '0006_image_jobs' or data.get('table_count') != 27:
        issues.append('schema_drift')
    publication = data.get('publication', {})
    if publication.get('phase') != 'DEPLOYED' or publication.get('api_image') != IMAGES['file-platform-api']:
        issues.append('publication_mismatch')
    backup = data.get('backup', {})
    age = now - backup.get('completed_epoch', 0)
    if (backup.get('status') != 'READY' or backup.get('schema_revision') != '0006_image_jobs'
            or not 0 <= age < 86400):
        issues.append('backup_missing_stale_or_incompatible')
    if data.get('readyz') != {'status': 'ready'}:
        issues.append('dependencies_not_ready')
    if data.get('schema_check', '').strip() != 'SCHEMA_OK':
        issues.append('schema_check_failed')
    if data.get('services') != {'forward': 'active', 'backup': 'active'}:
        issues.append('system_services_not_active')
    service = data.get('backup_service', {})
    if service.get('Result') != 'success' or service.get('ExecMainStatus') != '0':
        issues.append('backup_last_execution_failed_or_unknown')
    timer = data.get('backup_timer', {})
    if timer.get('UnitFileState') != 'enabled' or timer.get('NextElapseUSecRealtime', '') in ('', 'n/a'):
        issues.append('backup_schedule_missing')
    if data.get('https') != HTTP:
        issues.append('private_https_failed')
    cleaner = data.get('cleaner', {})
    if cleaner.get('suspended') is not False or not 0 <= cleaner.get('last_success_age_seconds', -1) < 900:
        issues.append('cleaner_not_current')
    if data.get('system_unready', ['missing']):
        issues.append('system_pods_not_ready')
    return issues


def collect(certificate):
    result = {'checked_at': datetime.now(timezone.utc).isoformat(), 'errors': []}

    def capture(name, action):
        try:
            result[name] = action()
        except Exception as exc:
            # Exception text can contain remote addresses or command output.
            result['errors'].append(name + ':' + type(exc).__name__)

    def run(args):
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30).stdout.strip()

    def kube(*args):
        return json.loads(run(['kubectl', '--request-timeout=20s', *args, '-o', 'json']))

    def workloads():
        values = []
        pods = kube('get', 'pods', '-n', 'file-platform')['items']
        for kind in ('deployments', 'statefulsets'):
            for x in kube('get', kind, '-n', 'file-platform')['items']:
                s, status = x['spec'], x.get('status', {})
                p = s['template']['spec']
                selector = s['selector']['matchLabels']
                selected = [pod for pod in pods if all(pod['metadata'].get('labels', {}).get(k) == v
                    for k, v in selector.items())]
                desired = s.get('replicas', 1)
                complete = (status.get('updatedReplicas', 0) == desired
                    and status.get('replicas', 0) == desired
                    and not any(pod['metadata'].get('deletionTimestamp') for pod in selected))
                if kind == 'statefulsets':
                    # OnDelete may retain a historical currentRevision even
                    # when every running Pod already has updateRevision.
                    complete = complete and bool(status.get('updateRevision')) and all(
                        pod['metadata'].get('labels', {}).get('controller-revision-hash') == status['updateRevision']
                        for pod in selected)
                else:
                    complete = complete and status.get('availableReplicas', 0) == desired
                values.append(dict(name=x['metadata']['name'], desired=s.get('replicas', 1),
                    ready=status.get('readyReplicas', 0),
                    current=status.get('observedGeneration', 0) >= x['metadata']['generation'],
                    images=[c['image'] for c in p['containers']],
                    running_images=[[c['image'] for c in pod['spec']['containers']] for pod in selected],
                    rollout_complete=complete,
                    strategy=s.get('strategy', s.get('updateStrategy')),
                    resources=[c.get('resources', {}) for c in p['containers']]))
        return values

    def https():
        ctx = ssl.create_default_context(cadata=certificate)
        values = {}
        for path in HTTP:
            try:
                with urllib.request.urlopen('https://localhost:18443' + path, context=ctx, timeout=10) as response:
                    values[path] = response.status
            except urllib.error.HTTPError as exc:
                values[path] = exc.code
        return values

    def cleaner():
        x = kube('get', 'cronjob/file-platform-cleaner', '-n', 'file-platform')
        last = datetime.fromisoformat(x['status']['lastSuccessfulTime'].replace('Z', '+00:00'))
        return dict(suspended=x['spec'].get('suspend', False),
                    last_success_age_seconds=time.time() - last.timestamp())

    def schema():
        rows = run(['kubectl', 'exec', '-n', 'file-platform', 'mysql-0', '--', 'sh', '-ec',
            'MYSQL_PWD="$(cat /run/mysql-auth/app-password)" exec mysql -u fileapp -D file_platform -N '
            '-e "SELECT version_num FROM alembic_version; SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE();"']).splitlines()
        result['schema'], result['table_count'] = rows[0], int(rows[1])
        return 'checked'

    capture('nodes', lambda: [dict(name=NODES.get(x['metadata']['name'], 'unknown'),
        ready=any(c['type'] == 'Ready' and c['status'] == 'True' for c in x['status']['conditions']))
        for x in kube('get', 'nodes')['items']])
    capture('workloads', workloads)
    capture('pvc', lambda: [dict(name=x['metadata']['name'], phase=x['status']['phase'])
        for x in kube('get', 'pvc', '-n', 'file-platform')['items']])
    capture('schema_query', schema)
    capture('publication', lambda: publication_fields(json.loads(Path('/root/file-platform/releases/auth-5fdaa519347a/publication-state.json').read_text())))
    capture('backup', lambda: {k: v for k, v in json.loads(Path('/root/backups/mysql/identity/last-success.json').read_text()).items()
        if k in ('status', 'schema_revision', 'completed_epoch', 'sha256', 'release')})
    capture('readyz', lambda: json.loads(run(['kubectl', 'exec', '-n', 'file-platform',
        'deployment/file-platform-api', '-c', 'api', '--', 'python', '-c',
        "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=5).read().decode())"])))
    capture('schema_check', lambda: run(['kubectl', 'logs', '-n', 'file-platform',
        'deployment/file-platform-api', '-c', 'check-schema', '--tail=1']))
    capture('services', lambda: {'forward': run(['systemctl', 'is-active', 'file-platform-web-forward.service']),
        'backup': run(['systemctl', 'is-active', 'file-platform-backup.timer'])})
    capture('backup_service', lambda: dict(line.split('=', 1) for line in run(['systemctl', 'show',
        'file-platform-backup.service', '-p', 'Result', '-p', 'ExecMainStatus']).splitlines()))
    capture('backup_timer', lambda: dict(line.split('=', 1) for line in run(['systemctl', 'show',
        'file-platform-backup.timer', '-p', 'UnitFileState', '-p', 'NextElapseUSecRealtime']).splitlines()))
    capture('https', https)
    capture('cleaner', cleaner)
    capture('system_unready', lambda: [x['metadata']['name'] for x in kube('get', 'pods', '-n', 'kube-system')['items']
        if not any(c['type'] == 'Ready' and c['status'] == 'True' for c in x.get('status', {}).get('conditions', []))])
    result['problems'] = problems(result)
    return result


if __name__ == '__main__':
    report = collect(sys.stdin.read())
    print(json.dumps(report))
    sys.exit(bool(report['problems']))
