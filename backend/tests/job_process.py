"""Disposable test worker only. Never copied into production image."""
import hashlib
import os
from pathlib import Path
import time
from file_platform import job_runtime


class DiskStore:
    def __init__(self,*_):self.root=Path(os.environ['FP_TEST_OBJECT_ROOT'])
    def path(self,key):return self.root/hashlib.sha256(key.encode()).hexdigest()
    def open(self,key):
        if key.startswith('m2/') and os.environ.get('FP_TEST_DELAY_INPUT'):
            (self.root/'input-started').write_text('started')
            time.sleep(90)
        return self.path(key).open('rb')
    def put(self,key,content,size,sha):
        with self.path(key).open('wb') as f:
            while block:=content.read(65536):f.write(block)
    def close(self):pass


if __name__=='__main__':
    job_runtime.ObsObjectStore=DiskStore
    app=job_runtime.make_celery(os.environ['FP_TEST_BROKER_URL'],os.environ['JOBS_ENVIRONMENT_ID'])
    app.worker_main(['worker','--pool=prefork','--concurrency=1','--loglevel=WARNING',
        '--without-gossip','--without-mingle','--without-heartbeat'])
