import hashlib
import io
from types import SimpleNamespace as NS

import pytest

from file_platform.object_store import ObsObjectStore, StorageError


def response(status=200, body=None, headers=()):
    return NS(status=status, body=body, header=list(headers))


class Client:
    def __init__(self):
        self.result = response()
        self.calls = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        return call


@pytest.fixture
def store():
    return ObsObjectStore(NS(obs_bucket='test-bucket'), client=Client())


def test_put_checks_bytes_and_supplies_integrity_headers(store):
    data = b'hello' * 20000
    store.put('managed/key', io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest())
    _, args, kwargs = store.client.calls[-1]
    assert args[:2] == ('test-bucket', 'managed/key')
    assert kwargs['headers'].contentLength == len(data)
    assert kwargs['headers'].md5
    assert kwargs['metadata']['sha256'] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize('size,digest', [(4, hashlib.sha256(b'hello').hexdigest()), (5, '0' * 64)])
def test_bad_content_never_reaches_obs(store, size, digest):
    with pytest.raises(StorageError):
        store.put('key', io.BytesIO(b'hello'), size, digest)
    assert not store.client.calls


def test_stat_missing_is_not_permission_denial(store):
    store.client.result = response(404)
    assert store.stat('key') is None
    store.client.result = response(403)
    with pytest.raises(StorageError):
        store.stat('key')


@pytest.mark.parametrize('exists', [False, True])
def test_stat_403_requires_authorized_exact_key_absence(store, exists):
    store.client.getObjectMetadata = lambda *a: response(403)
    store.client.listObjects = lambda *a, **kw: response(body=NS(
        contents=[NS(key='key', size=5, lastModified='2026-10-14T00:00:00Z')] if exists else [],
        isTruncated=False, nextMarker=None))
    if exists:
        with pytest.raises(StorageError):
            store.stat('key')
    else:
        assert store.stat('key') is None


def test_errors_never_expose_upstream_credentials(store):
    store.client.result = OSError('https://secret:password@obs?signature=private')
    with pytest.raises(StorageError) as exc:
        store.stat('key')
    assert 'secret' not in str(exc.value)
    assert 'signature' not in str(exc.value)


def test_range_requires_correct_response_and_closes_invalid_stream(store):
    stream = io.BytesIO(b'ab')
    store.client.result = response(200, NS(response=stream), [('content-length', '2')])
    with pytest.raises(StorageError):
        store.open('key', 1, 2)
    assert stream.closed


def test_range_stream_is_bounded_and_detects_truncation(store):
    stream = io.BytesIO(b'b')
    store.client.result = response(206, NS(response=stream),
                                   [('content-length', '2'), ('content-range', 'bytes 1-2/5')])
    reader = store.open('key', 1, 2)
    assert reader.read(1) == b'b'
    with pytest.raises(StorageError):
        reader.read(1)
    assert stream.closed


def test_delete_is_idempotent(store):
    store.client.result = response(404)
    store.delete('key')


def test_list_exposes_utc_timestamps_and_marker(store):
    store.client.result = response(body=NS(contents=[NS(key='prefix/a', size=5,
        lastModified='2026-10-14T00:00:00.000Z')], isTruncated=True, nextMarker='prefix/a'))
    result = store.list('prefix/', limit=10)
    assert result['next_marker'] == 'prefix/a'
    assert result['items'][0]['last_modified'].utcoffset().total_seconds() == 0


def test_real_sdk_context_verifies_certificate_and_hostname():
    store = ObsObjectStore(NS(obs_bucket='test-bucket', obs_endpoint='https://obs.example.com',
                              obs_access_key='synthetic', obs_secret_key='synthetic'))
    import ssl
    assert store.client.context.verify_mode == ssl.CERT_REQUIRED
    assert store.client.context.check_hostname is True
    store.close()


def test_stat_reads_metadata_names_as_returned_by_actual_sdk(store):
    from obs import ObsClient
    digest = hashlib.sha256(b'hello').hexdigest()
    _, key, value = ObsClient._rename_key('x-obs-meta-sha256', digest)
    store.client.result = response(body=NS(contentLength=5), headers=[(key, value)])
    assert store.stat('key') == {'size': 5, 'sha256': digest}


def test_unexpected_success_status_closes_sdk_stream(store):
    stream = io.BytesIO(b'ab')
    store.client.result = response(201, NS(response=stream), [('content-length', '2')])
    with pytest.raises(StorageError):
        store.open('key')
    assert stream.closed


def test_list_rejects_backward_pagination(store):
    store.client.result = response(body=NS(contents=[], isTruncated=True, nextMarker='prefix/a'))
    with pytest.raises(StorageError):
        store.list('prefix/', marker='prefix/b')


@pytest.mark.parametrize('endpoint', ['http://obs.example.com', 'https://user:secret@obs.example.com',
                                     'https://obs.example.com/?signature=secret'])
def test_rejects_insecure_or_credential_bearing_endpoint(endpoint):
    store = ObsObjectStore(NS(obs_bucket='test', obs_endpoint=endpoint,
                             obs_access_key='synthetic', obs_secret_key='synthetic'))
    with pytest.raises(StorageError, match='initialization failed'):
        _ = store.client


def test_put_and_read_never_request_unbounded_buffers(store):
    import base64
    class BoundedBytes(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 65536
            return super().read(size)
    data = b'x' * 150000
    store.put('key', BoundedBytes(data), len(data), hashlib.sha256(data).hexdigest())
    headers = store.client.calls[-1][2]['headers']
    assert headers.md5 == base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()
    stream = BoundedBytes(data)
    store.client.result = response(body=NS(response=stream), headers=[('content-length', str(len(data)))])
    with store.open('key') as reader:
        actual = b''.join(iter(lambda: reader.read(1000000), b''))
    assert actual == data
    assert stream.closed


@pytest.mark.parametrize('content_range', ['bytes 0-1/5', 'bytes 1-3/5', 'bytes 1-2/2', 'bad'])
def test_malformed_range_response_rejected_and_closed(store, content_range):
    stream = io.BytesIO(b'ab')
    store.client.result = response(206, NS(response=stream),
                                  [('content-length', '2'), ('content-range', content_range)])
    with pytest.raises(StorageError):
        store.open('key', 1, 2)
    assert stream.closed


def test_actual_sdk_list_timestamp_roundtrip(store):
    from obs.model import DateTime
    from datetime import datetime, timezone
    store.client.result = response(body=NS(contents=[NS(key='prefix/a', size=5,
        lastModified=DateTime.UTCToLocal('2026-10-14T00:00:00.000Z'))], isTruncated=False))
    assert store.list('prefix/')['items'][0]['last_modified'] == datetime(2026, 10, 14, tzinfo=timezone.utc)
