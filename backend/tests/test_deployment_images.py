import runpy
from pathlib import Path
import json
import subprocess
import sys

import pytest


DEPLOY = Path(__file__).resolve().parents[1] / 'deploy'
LOCAL = 'localhost/file-platform-api:auth-123456789abc'
REMOTE = 'registry.example.test/team/backend@sha256:' + 'a' * 64


def render_all(image, secret=None):
    api = runpy.run_path(str(DEPLOY / 'render.py'))['render']
    jobs = runpy.run_path(str(DEPLOY / 'render_jobs.py'))['render_jobs']
    resources = [item for items in api(image, 'https://localhost:18443', image_pull_secret=secret).values() for item in items]
    resources += jobs(image, 'test-env', 'a' * 64, image_pull_secret=secret)
    pods = []
    for resource in resources:
        if resource['metadata']['name'] == 'redis-jobs':
            continue
        if resource['kind'] in ('Deployment', 'Job'):
            pods.append(resource['spec']['template']['spec'])
        elif resource['kind'] == 'Pod':
            pods.append(resource['spec'])
        elif resource['kind'] == 'CronJob':
            pods.append(resource['spec']['jobTemplate']['spec']['template']['spec'])
    return pods


@pytest.mark.parametrize('image,policy', [(LOCAL, 'Never'), (REMOTE, 'IfNotPresent')])
@pytest.mark.parametrize('secret', [None, 'swr-pull', 'registry.auth'])
def test_all_backend_pods_use_same_pinned_image_and_optional_pull_secret(image, policy, secret):
    pods = render_all(image, secret)
    assert len(pods) == 6  # API, migration, admin, cleaner, worker, dispatcher
    for pod in pods:
        assert pod.get('imagePullSecrets') == ([{'name': secret}] if secret else None)
        for container in pod['containers'] + pod.get('initContainers', []):
            assert container['image'] == image
            assert container['imagePullPolicy'] == policy


@pytest.mark.parametrize('image', [
    'registry.example.test/team/backend:latest', 'registry.example.test/team/backend:v1',
    REMOTE[:-1], REMOTE.replace('sha256', 'sha512'), REMOTE.replace('a'*64, 'A'*64),
    'https://' + REMOTE, 'user:password@' + REMOTE,
    REMOTE.replace('/team/', '//team/'), REMOTE.replace('/team/', '/Team/'),
    REMOTE.replace('registry.example.test', 'registry..test'),
    REMOTE.replace('registry.example.test', 'team'),
    REMOTE.replace('registry.example.test', 'registry.test:0'),
    REMOTE.replace('registry.example.test', 'registry.test:65536'),
    REMOTE.replace('@sha256:', ':latest@sha256:'),
    'localhost/file-platform-api:latest', '', None,
])
@pytest.mark.parametrize('renderer', ['render.py', 'render_jobs.py'])
def test_renderers_reject_unpinned_or_malformed_images(image, renderer):
    functions = runpy.run_path(str(DEPLOY / renderer))
    with pytest.raises(ValueError, match='image'):
        if renderer == 'render.py':
            functions['render'](image, 'https://localhost:18443')
        else:
            functions['render_jobs'](image, 'test-env', 'a'*64)


@pytest.mark.parametrize('secret', ['', 'UPPER', '-start', 'end-', 'two,names', 'a/b',
                                     'a..b', 'a'*254, ['swr-pull'], 1])
@pytest.mark.parametrize('renderer', ['render.py', 'render_jobs.py'])
def test_renderers_reject_invalid_secret_name(secret, renderer):
    functions = runpy.run_path(str(DEPLOY / renderer))
    with pytest.raises(ValueError, match='secret'):
        if renderer == 'render.py':
            functions['render'](LOCAL, 'https://localhost:18443', image_pull_secret=secret)
        else:
            functions['render_jobs'](LOCAL, 'test-env', 'a'*64, image_pull_secret=secret)


@pytest.mark.parametrize('renderer', ['render.py', 'render_jobs.py'])
def test_cli_accepts_digest_and_passes_secret_to_pods(tmp_path, renderer):
    output = tmp_path / ('api' if renderer == 'render.py' else 'jobs.json')
    args = [sys.executable, str(DEPLOY / renderer), '--image', REMOTE,
            '--image-pull-secret', 'swr-pull', '--output', str(output)]
    args += (['--origin', 'https://localhost:18443'] if renderer == 'render.py' else
             ['--environment', 'test-env', '--binding', 'a'*64, '--cluster-id', 'test-cluster'])
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    document = json.loads((output / '30-api.json' if renderer == 'render.py' else output).read_text())
    deployment = next(item for item in document['items'] if item['kind'] == 'Deployment')
    assert deployment['spec']['template']['spec']['imagePullSecrets'] == [{'name': 'swr-pull'}]
