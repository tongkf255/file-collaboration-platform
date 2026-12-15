import copy
import importlib.util
from pathlib import Path

import pytest


def module():
    spec = importlib.util.spec_from_file_location('workloads', Path(__file__).with_name('workloads.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def snapshot():
    return {'kind': 'Deployment', 'metadata': {'name': 'file-platform-api',
        'namespace': 'file-platform', 'uid': 'saved-uid', 'resourceVersion': '42'},
        'spec': {'replicas': 1, 'template': {'spec': {
            'containers': [{'name': 'api', 'image': 'old'}],
            'initContainers': [{'name': 'check-schema', 'image': 'old'}]}}}}


def test_patch_fences_resource_identity_and_updates_schema_checker_image():
    current = snapshot()
    previous = copy.deepcopy(current)
    image = 'registry.example/team/api@sha256:' + 'a' * 64
    patch = module().image_patch(current, 'saved-uid', '42', image)
    assert patch[:2] == [
        {'op': 'test', 'path': '/metadata/uid', 'value': 'saved-uid'},
        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': '42'}]
    assert {p['path'] for p in patch[2:]} == {
        '/spec/template/spec/containers/0/image', '/spec/template/spec/initContainers/0/image'}
    assert all(p['value'] == image for p in patch[2:])
    assert current == previous


@pytest.mark.parametrize('field,value', [('uid', 'recreated'), ('resourceVersion', '43'),
                                        ('namespace', 'kube-system'), ('name', 'unknown')])
def test_unexpected_or_changed_resource_is_rejected(field, value):
    current = snapshot()
    current['metadata'][field] = value
    with pytest.raises(ValueError): module().scale_patch(current, 'saved-uid', '42', 0)


def test_scaling_database_never_creates_second_writer():
    current = snapshot()
    current['kind'] = 'StatefulSet'
    current['metadata']['name'] = 'mysql'
    assert module().scale_patch(current, 'saved-uid', '42', 0)[-1]['value'] == 0
    with pytest.raises(ValueError): module().scale_patch(current, 'saved-uid', '42', 2)


@pytest.mark.parametrize('image', ['latest', 'registry.example/api:tag', ''])
def test_images_require_digest(image):
    with pytest.raises(ValueError): module().image_patch(snapshot(), 'saved-uid', '42', image)
