"""Offline contract checks for M2's non-default HTTP behavior."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest
from file_platform.main import create_app


@pytest.fixture(scope='module')
def spec():
    path = Path(__file__).resolve().parents[1] / 'tools' / 'export_openapi.py'
    module_spec = importlib.util.spec_from_file_location('export_openapi', path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.build()


def test_upload_contract(spec):
    paths = spec['paths']
    create = paths['/api/v1/spaces/{space_id}/uploads']['post']
    assert create['requestBody']['content']['application/json']['schema']['$ref'].endswith('/CreateUpload')
    assert create['responses']['201']['content']['application/json']['schema']['$ref'].endswith('/Upload')
    key = next(p for p in create['parameters'] if p['name'] == 'Idempotency-Key')
    assert key['required'] and key['schema']['pattern'] == '^[A-Za-z0-9_-]{8,128}$'
    put = paths['/api/v1/uploads/{upload_id}/content']['put']
    assert set(put['requestBody']['content']) == {'application/octet-stream'}
    assert {'415', '422', '429', '503'} <= put['responses'].keys()
    assert {'Origin', 'X-CSRF-Token'} <= {p['name'] for p in put['parameters']}
    complete = paths['/api/v1/uploads/{upload_id}/complete']['post']
    assert {'429', '503'} <= complete['responses'].keys()
    assert complete['requestBody']['content']['application/json']['schema']['$ref'].endswith('/Body')
    assert spec['components']['schemas']['Body']['additionalProperties'] is False


def test_file_and_upload_fields(spec):
    schemas = spec['components']['schemas']
    assert set(schemas['Upload']['required']) == {'id', 'state', 'expires_at', 'file_id', 'version_id'}
    assert {'quota', 'can_upload', 'can_delete', 'max_file_bytes', 'items', 'total'} == set(schemas['FileList']['required'])
    assert {'limit_bytes', 'used_bytes', 'reserved_bytes'} == set(schemas['SpaceQuota']['required'])
    assert schemas['FileList']['properties']['items']['items']['$ref'].endswith('/File')
    assert 'version_no' in schemas['FileVersion']['properties']


def test_download_contract(spec):
    redirect = spec['paths']['/api/v1/files/{file_id}/content']['get']
    assert '200' not in redirect['responses']
    assert {'Location', 'Cache-Control'} <= redirect['responses']['307']['headers'].keys()
    download = spec['paths']['/api/v1/files/{file_id}/versions/{version_id}/content']
    get, head = download['get'], download['head']
    assert {'200', '206', '416', '429'} <= get['responses'].keys()
    assert not {'206', '416', '429'} & head['responses'].keys()
    assert 'content' not in head['responses']['200']
    assert set(get['responses']['200']['content']) == {'application/octet-stream'}
    headers = {'Content-Length', 'Content-Disposition', 'ETag', 'Cache-Control', 'Accept-Ranges', 'X-Content-Type-Options'}
    assert headers <= get['responses']['200']['headers'].keys()
    assert 'Content-Range' in get['responses']['206']['headers']
    assert 'Content-Range' in get['responses']['416']['headers']
    assert {'Range', 'If-Range'} <= {p['name'] for p in get['parameters']}
    assert not {'Origin', 'X-CSRF-Token'} & {p['name'] for p in head['parameters']}
    assert get['security'] == head['security'] == [{'sessionCookie': []}]
    ids = [op['operationId'] for methods in spec['paths'].values() for op in methods.values()]
    assert len(ids) == len(set(ids))


def test_runtime_documentation_stays_disabled():
    app = create_app()
    assert app.docs_url is app.redoc_url is app.openapi_url is None
    assert not {'/docs', '/redoc', '/openapi.json'} & {getattr(route, 'path', None) for route in app.routes}


@pytest.mark.parametrize('seed', ['1', '2', '3'])
def test_export_is_reproducible_across_processes(seed):
    result = subprocess.run([sys.executable, 'tools/export_openapi.py', '--check'],
                            cwd=Path(__file__).resolve().parents[1],
                            env={**os.environ, 'PYTHONHASHSEED':seed}, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
