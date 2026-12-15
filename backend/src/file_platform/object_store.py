"""Synchronous OBS boundary; callers run I/O off the event loop without DB locks.

Each upload uses a seekable private temporary file and 64 KiB buffers. Admission
and concurrent transfer limits belong to the caller, across API replicas.
Object keys must be unique per upload; only the database publisher may reference
them. SHA256 metadata is advisory: publication must hash the downloaded bytes.
"""
import base64
from datetime import datetime, timezone
import hashlib
import re
import ssl
from urllib.parse import urlsplit


CHUNK_SIZE = 64 * 1024


class StorageError(RuntimeError):
    """Safe public error, deliberately excludes SDK exceptions and URLs."""


def _headers(response):
    return {str(k).lower(): v for k, v in response.header or []}


class _Reader:
    def __init__(self, stream, length):
        self.stream = stream
        self.remaining = length
        self.closed = False

    def read(self, size=CHUNK_SIZE):
        if self.closed:
            raise StorageError('Object stream is closed')
        if self.remaining == 0 or size == 0:
            return b''
        size = min(CHUNK_SIZE, self.remaining, size if size > 0 else CHUNK_SIZE)
        try:
            data = self.stream.read(size)
            if not isinstance(data, bytes) or not data or len(data) > size:
                raise ValueError()
            self.remaining -= len(data)
            return data
        except Exception:
            self.close()
            raise StorageError('Object stream read failed') from None

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.stream.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class ObsObjectStore:
    def __init__(self, settings, *, client=None):
        self.bucket = settings.obs_bucket
        self._settings = settings
        self._client = client

    @property
    def client(self):
        if self._client is not None:
            return self._client
        settings = self._settings
        # Lazy import keeps offline OpenAPI and tests independent of the SDK.
        try:
            from obs import ObsClient
            import certifi
            parsed = urlsplit(settings.obs_endpoint)
            if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                    or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in ('', '/')):
                raise ValueError()
            client = ObsClient(access_key_id=settings.obs_access_key,
                secret_access_key=settings.obs_secret_key, server=settings.obs_endpoint,
                ssl_verify=certifi.where(), timeout=30, max_retry_count=0,
                max_redirect_count=0, chunk_size=CHUNK_SIZE)
            # SDK 3.26.6 disables hostname checks even when CA validation is on.
            client.context.verify_mode = ssl.CERT_REQUIRED
            client.context.check_hostname = True
            self._client = client
            return client
        except Exception:
            raise StorageError('Object storage initialization failed') from None

    def _call(self, method, *args, statuses=(200, 204), **kwargs):
        try:
            result = getattr(self.client, method)(self.bucket, *args, **kwargs)
            if result.status not in statuses:
                stream = getattr(getattr(result, 'body', None), 'response', None)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                raise ValueError()
            return result
        except Exception:
            raise StorageError('Object storage operation failed') from None

    def put(self, key, fileobj, size, sha256):
        from obs import PutObjectHeader
        try:
            if type(size) is not int or size < 0 or not re.fullmatch('[0-9a-f]{64}', sha256):
                raise ValueError()
            fileobj.seek(0)
            digest, md5, count = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0
            while block := fileobj.read(min(CHUNK_SIZE, size - count + 1)):
                count += len(block)
                if count > size:
                    raise ValueError()
                digest.update(block)
                md5.update(block)
            if count != size or digest.hexdigest() != sha256:
                raise ValueError()
            fileobj.seek(0)
        except Exception:
            raise StorageError('Upload integrity check failed') from None
        self._call('putContent', key, content=fileobj, metadata={'sha256': sha256},
            headers=PutObjectHeader(contentLength=size, contentType='application/octet-stream',
                md5=base64.b64encode(md5.digest()).decode('ascii')), autoClose=False)

    def stat(self, key):
        result = self._call('getObjectMetadata', key, statuses=(200, 403, 404))
        if result.status == 404:
            return None
        if result.status == 403:
            # Prefix-scoped ListBucket can make a missing HEAD return 403.
            # Confirm absence with an independently authorized listing; never
            # interpret permission denial itself as proof of deletion.
            listing = self.list(key, limit=1)
            if not listing['items'] and listing['next_marker'] is None:
                return None
            raise StorageError('Object metadata access denied')
        try:
            size = int(result.body.contentLength)
            if size < 0:
                raise ValueError()
            # The pinned SDK removes the x-obs-meta- prefix in response headers.
            digest = _headers(result).get('sha256')
            return {'size': size, 'sha256': digest}
        except Exception:
            raise StorageError('Invalid object metadata') from None

    def open(self, key, start=None, end=None):
        from obs import GetObjectHeader
        if ((start is not None and (type(start) is not int or start < 0))
                or (end is not None and (type(end) is not int or start is None or end < start))):
            raise StorageError('Invalid object range')
        requested = start is not None
        headers = GetObjectHeader(range=f'{start}-{end if end is not None else ""}' if requested else None)
        result = self._call('getObject', key, headers=headers, loadStreamInMemory=False,
                            statuses=(200, 206))
        stream = getattr(result.body, 'response', None)
        try:
            hdr = _headers(result)
            length = int(hdr['content-length'])
            if length < 0 or stream is None or result.status != (206 if requested else 200):
                raise ValueError()
            if requested:
                match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', hdr.get('content-range', ''))
                if not match:
                    raise ValueError()
                first, last, total = map(int, match.groups())
                if (first != start or last < first or last >= total or length != last - first + 1
                        or last != (min(end, total - 1) if end is not None else total - 1)):
                    raise ValueError()
            return _Reader(stream, length)
        except Exception:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            raise StorageError('Invalid object stream response') from None

    def delete(self, key):
        self._call('deleteObject', key, statuses=(200, 204, 404))

    def list(self, prefix, marker=None, limit=100):
        """Return items {key,size,last_modified aware UTC}, next_marker or None.

        SDK converts XML timestamps to local wall time; convert them back using
        this process's timezone. Missing/invalid dates fail closed for cleanup.
        """
        if not prefix or type(limit) is not int or not 1 <= limit <= 1000:
            raise StorageError('Invalid object listing request')
        result = self._call('listObjects', prefix=prefix, marker=marker, max_keys=limit)
        try:
            items = []
            for item in result.body.contents or []:
                value = item.lastModified
                if '/' in value:
                    modified = datetime.strptime(value, '%Y/%m/%d %H:%M:%S').astimezone(timezone.utc)
                else:
                    modified = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    if modified.tzinfo is None:
                        raise ValueError()
                    modified = modified.astimezone(timezone.utc)
                if not item.key.startswith(prefix) or int(item.size) < 0:
                    raise ValueError()
                items.append({'key': item.key, 'size': int(item.size), 'last_modified': modified})
            marker_out = result.body.nextMarker if result.body.isTruncated else None
            if result.body.isTruncated and (not marker_out or (marker is not None and marker_out <= marker)):
                raise ValueError()
            return {'items': items, 'next_marker': marker_out}
        except Exception:
            raise StorageError('Invalid object listing response') from None

    def close(self):
        try:
            if self._client is not None:
                self._client.close()
        except Exception:
            pass
