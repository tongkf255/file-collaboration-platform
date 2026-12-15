import importlib.util
import io
import hashlib
import pytest


def runtime():
    assert importlib.util.find_spec('file_platform.job_worker') is not None, 'job execution runtime missing'
    from file_platform import job_worker
    return job_worker


def test_worker_read_verifies_fixed_input_hash(tmp_path):
    worker = runtime()
    class Store:
        def open(self, key):return io.BytesIO(b'changed')
    with pytest.raises(worker.InvalidInput):
        worker.copy_verified(Store(), 'fixed-key', tmp_path/'input', 7, hashlib.sha256(b'correct').hexdigest(), lambda: True)


def test_worker_stops_copy_when_lease_lost(tmp_path):
    worker = runtime()
    class Store:
        def open(self,key):return io.BytesIO(b'abc')
    with pytest.raises(worker.LeaseLost):
        worker.copy_verified(Store(), 'key', tmp_path/'input', 3, hashlib.sha256(b'abc').hexdigest(), lambda:False)


def test_worker_checks_length_not_only_advisory_metadata(tmp_path):
    worker = runtime()
    class Store:
        def open(self,key):return io.BytesIO(b'abcEXTRA')
    with pytest.raises(worker.InvalidInput):
        worker.copy_verified(Store(),'key',tmp_path/'input',3,hashlib.sha256(b'abc').hexdigest(),lambda:True)
