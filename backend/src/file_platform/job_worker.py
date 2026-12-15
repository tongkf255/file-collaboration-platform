"""One claimed attempt: bounded I/O, independent lease renewal, verified publication."""
import hashlib
from pathlib import Path
import tempfile
import threading
import time
import shutil
import uuid
from contextlib import contextmanager
from contextvars import copy_context
from sqlalchemy.exc import SQLAlchemyError
from . import jobs
from .image_processing import process_image, ImageProcessingError
from .object_store import StorageError
from .models import JobAttempt, ImageJob
from .m2 import db_now
from .maintenance_gate import background_execution


class InvalidInput(Exception): pass
class LeaseLost(Exception): pass


@contextmanager
def attempt_directory(aid):
    if str(uuid.UUID(aid))!=aid:raise ValueError('Invalid attempt identifier')
    base=Path(tempfile.gettempdir()).resolve()
    path=base/('image-job-'+aid)
    path.mkdir(mode=0o700)
    try:yield path
    finally:
        if not path.is_symlink() and path.resolve().parent==base:
            shutil.rmtree(path,ignore_errors=True)


def sweep_temporary(engine, config, base=None):
    base=Path(base or tempfile.gettempdir()).resolve()
    for path in base.glob('image-job-*'):
        if path.is_symlink() or not path.is_dir() or path.resolve().parent!=base:continue
        aid=path.name.removeprefix('image-job-')
        try:
            if str(uuid.UUID(aid))!=aid:continue
        except ValueError:continue
        with jobs.transaction(engine) as db:
            jobs.check_environment(db,config)
            attempt=db.get(JobAttempt,aid)
            if attempt is None or attempt.protect_until>db_now(db):continue
            if db.get(ImageJob,attempt.job_id).environment_id!=config.environment_id:continue
        # Expired lease cannot be renewed. Only our attempt-named sibling is removed.
        shutil.rmtree(path)


def copy_verified(store, key, path, size, digest, alive):
    actual = hashlib.sha256()
    count = 0
    with store.open(key) as stream, Path(path).open('wb') as output:
        while True:
            if not alive(): raise LeaseLost()
            data = stream.read(min(65536, size-count+1))
            if not data: break
            count += len(data)
            if count > size: raise InvalidInput()
            output.write(data); actual.update(data)
    if count != size or actual.hexdigest() != digest: raise InvalidInput()


def run_job(engine, store, config, jid):
    with background_execution(engine, 'worker'):
        return _run_job(engine, store, config, jid)


def _run_job(engine, store, config, jid):
    work = jobs.claim(engine, config, jid)
    if work is None: return False
    aid = work['attempt_id']
    stop, lost = threading.Event(), threading.Event()
    started = time.monotonic()
    def alive():return not lost.is_set() and time.monotonic()-started < 150
    def renew():
        while not stop.wait(10):
            try:
                if not alive() or not jobs.heartbeat(engine, config, jid, aid):
                    lost.set(); return
            except Exception:
                # Fail closed on uncertain ownership; DB recovery will retry.
                lost.set(); return
    context = copy_context()
    thread = threading.Thread(target=lambda: context.run(renew), name='attempt-heartbeat', daemon=True)
    thread.start()
    try:
        with attempt_directory(aid) as folder:
            source, result, verified = (Path(folder)/x for x in ('input','result.jpg','verified.jpg'))
            copy_verified(store, work['input_key'], source, work['input_size'], work['input_sha256'], alive)
            process_image(source, result, work['kind'], work['output_limit'])
            if not alive() or not jobs.heartbeat(engine, config, jid, aid): raise LeaseLost()
            size = result.stat().st_size
            digest = hashlib.sha256(result.read_bytes()).hexdigest()
            with result.open('rb') as data:store.put(work['output_key'], data, size, digest)
            copy_verified(store, work['output_key'], verified, size, digest, alive)
            if not alive(): raise LeaseLost()
            return jobs.publish(engine, config, jid, aid, size, digest)
    except LeaseLost:
        if getattr(engine, '_fp_maintenance', None) is not None:
            raise
        return False
    except (ImageProcessingError, InvalidInput) as exc:
        jobs.failure(engine, config, jid, aid, getattr(exc, 'code', 'invalid_image'), transient=False)
        return False
    except StorageError:
        jobs.failure(engine, config, jid, aid, 'storage_unavailable', transient=True)
        if getattr(engine, '_fp_maintenance', None) is not None:
            raise
        return False
    except SQLAlchemyError:
        # Commit outcome may be unknown: leave recovery to durable state, never replay publication blindly.
        if getattr(engine, '_fp_maintenance', None) is not None:
            raise
        return False
    finally:
        stop.set()
        thread.join(timeout=8)
