import runpy
from pathlib import Path


def test_m4_api_two_replicas_spread_each_revision_across_workers():
    render = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'deploy/render.py'))['render']
    output = render('localhost/file-platform-api:auth-123456789abc', 'https://localhost:18443')
    deployment = next(x for x in output['30-api.json'] if x['kind'] == 'Deployment')
    spec = deployment['spec']
    assert spec['replicas'] == 2
    assert spec['strategy']['rollingUpdate'] == {'maxUnavailable': 0, 'maxSurge': 1}
    pod = spec['template']['spec']
    assert pod['topologySpreadConstraints'] == [{
        'maxSkew': 1, 'minDomains': 2, 'topologyKey': 'kubernetes.io/hostname',
        'whenUnsatisfiable': 'DoNotSchedule', 'nodeAffinityPolicy': 'Honor',
        'nodeTaintsPolicy': 'Honor', 'labelSelector': {'matchLabels': {'app': 'file-platform-api'}},
        'matchLabelKeys': ['pod-template-hash']}]
    assert pod['affinity']['nodeAffinity']['requiredDuringSchedulingIgnoredDuringExecution'][
        'nodeSelectorTerms'][0]['matchExpressions'][0]['values'] == ['node-02', 'node-03']
    assert all('topologySpreadConstraints' not in x['spec']['template']['spec']
               for x in output['10-migrate.json'])


def test_m2_components_use_separate_credentials_and_bounded_temp_storage():
    render = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'deploy/render.py'))['render']
    output = render('localhost/file-platform-api:auth-123456789abc', 'https://localhost:18443')
    migration = output['10-migrate.json'][0]
    assert migration['metadata']['name'] == 'file-platform-migrate-0007'
    api = next(x for x in output['30-api.json'] if x['kind'] == 'Deployment')['spec']['template']['spec']
    container = api['containers'][0]
    assert {'name':'MYSQL_USER', 'value':'fileapi'} in container['env']
    assert {'name':'REDIS_USERNAME', 'value':'fileapi'} in container['env']
    secrets = {v['secret']['secretName'] for v in api['volumes'] if 'secret' in v}
    assert secrets == {'mysql-api-auth', 'redis-api-auth', 'obs-api-auth'}
    assert any(v.get('emptyDir', {}).get('sizeLimit') == '512Mi' for v in api['volumes'])
    assert api['automountServiceAccountToken'] is False
    cleaner = next(x for x in output['40-cleaner.json'] if x['kind'] == 'CronJob')
    assert cleaner['spec']['concurrencyPolicy'] == 'Forbid'
    pod = cleaner['spec']['jobTemplate']['spec']['template']['spec']
    secrets = {v['secret']['secretName'] for v in pod['volumes'] if 'secret' in v}
    assert secrets == {'mysql-cleaner-auth', 'obs-cleaner-auth'}
    assert pod['automountServiceAccountToken'] is False
    assert pod['containers'][0]['command'] == ['python', '-m', 'file_platform.cleanup']


def test_m4_business_pods_enable_gate_and_receive_binding_without_migration_side_effects():
    render = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'deploy/render.py'))['render']
    output = render('localhost/file-platform-api:auth-123456789abc', 'https://localhost:18443')
    api = next(x for x in output['30-api.json'] if x['kind'] == 'Deployment')['spec']['template']['spec']
    cleaner = output['40-cleaner.json'][0]['spec']['jobTemplate']['spec']['template']['spec']
    for container in [api['containers'][0], api['initContainers'][0], cleaner['containers'][0]]:
        env = {item['name']: item for item in container['env']}
        assert env['MAINTENANCE_ENABLED']['value'] == '1'
        for key in ('JOBS_ENVIRONMENT_ID', 'JOBS_ENVIRONMENT_BINDING'):
            assert env[key]['valueFrom']['configMapKeyRef'] == {'name': 'file-platform-jobs-config', 'key': key}
    migration = output['10-migrate.json'][0]['spec']['template']['spec']['containers'][0]
    assert 'MAINTENANCE_ENABLED' not in {item['name'] for item in migration.get('env', [])}
