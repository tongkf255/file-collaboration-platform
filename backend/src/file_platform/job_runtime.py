"""Separate worker and dispatcher processes. Redis carries identifiers, never file bytes."""
import argparse
from datetime import timedelta
import json
import os
import signal
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from celery import Celery
from redis import Redis
from . import jobs
from .config import DatabaseSettings, required, secret_file
from .database import create_database
from .models import WorkerHeartbeat
from .m2 import db_now
from .object_store import ObsObjectStore
from .job_worker import run_job, sweep_temporary
from .maintenance_gate import background_execution, check_startup_environment
from .maintenance import MaintenanceError


def make_celery(url, environment):
    app = Celery('file-platform-images', broker=url)
    app.conf.update(task_serializer='json', accept_content=['json'], result_serializer='json',
        task_default_queue=environment+'.images.v1', task_ignore_result=True,
        task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
        worker_enable_remote_control=False, worker_send_task_events=False,
        task_time_limit=180, task_soft_time_limit=170, worker_max_tasks_per_child=20,
        broker_connection_timeout=3, broker_connection_retry_on_startup=True,
        broker_transport_options={'visibility_timeout':300, 'socket_timeout':3,
            'socket_connect_timeout':3, 'global_keyprefix':environment+':'},
        task_publish_retry=False, result_backend=None)

    @app.task(name='file_platform.image.v1')
    def execute(job_id):
        if not isinstance(job_id, str) or len(job_id) != 36: return
        config = jobs.JobSettings.from_env()
        engine = create_database(DatabaseSettings.from_env())
        store = ObsObjectStore(SimpleNamespace(obs_endpoint=required('OBS_ENDPOINT'),obs_bucket=required('OBS_BUCKET'),
            obs_access_key=secret_file('OBS_ACCESS_KEY_ID_FILE'),obs_secret_key=secret_file('OBS_SECRET_ACCESS_KEY_FILE')))
        try: run_job(engine, store, config, job_id)
        finally: store.close(); engine.dispose()
    return app


def broker_url():
    password = secret_file('JOBS_REDIS_PASSWORD_FILE')
    host = required('JOBS_REDIS_HOST')
    if not all(c.isalnum() or c in '.-' for c in host):raise ValueError('Invalid queue host')
    return 'redis://:'+quote(password, safe='')+'@'+host+':6379/0'


def mark_worker(engine, config, identity):
    with jobs.transaction(engine) as db:
        jobs.check_environment(db, config)
        row = db.get(WorkerHeartbeat, identity)
        if row is None:
            row = WorkerHeartbeat(id=identity,environment_id=config.environment_id,task_schema_version=1)
            db.add(row)
        row.expires_at = db_now(db)+timedelta(seconds=40)


def worker_presence(engine, config, identity, path='/tmp/worker-heartbeat'):
    try:
        with background_execution(engine, 'worker-presence'):
            mark_worker(engine, config, identity)
            sweep_temporary(engine, config)
    except MaintenanceError:
        # Maintenance is expected inactivity, not a reason to restart the pool.
        check_startup_environment(engine, config)
    Path(path).write_text(str(time.time()))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['worker','dispatcher'])
    args=parser.parse_args()
    config=jobs.JobSettings.from_env()
    engine=create_database(DatabaseSettings.from_env())
    check_startup_environment(engine, config)
    url=broker_url()
    app=make_celery(url,config.environment_id)
    stop=threading.Event()
    if args.mode=='worker':
        identity=socket.gethostname()[:64]
        def pulse():
            while not stop.is_set():
                try:
                    worker_presence(engine, config, identity)
                except Exception:pass
                stop.wait(10)
        # Begin heartbeat only after Celery has initialized its worker pool.
        from celery.signals import worker_ready
        @worker_ready.connect(weak=False)
        def ready(**_):threading.Thread(target=pulse,name='worker-presence',daemon=True).start()
        try:app.worker_main(['worker','--loglevel=WARNING','--concurrency=1','--pool=prefork',
            '--without-gossip','--without-mingle','--without-heartbeat'])
        finally:stop.set();engine.dispose()
        return
    cache=Redis.from_url(url,socket_connect_timeout=3,socket_timeout=3)
    for signum in (signal.SIGTERM,signal.SIGINT):signal.signal(signum,lambda *_:stop.set())
    try:
        while not stop.is_set():
            try:
                # Single priority queue, prefetch one; a live worker plus an empty queue
                # and the 120s threshold permit conservative lost-message replay.
                empty=cache.llen(config.environment_id+':'+app.conf.task_default_queue)==0
            except Exception:empty=False
            try:
                with background_execution(engine, 'dispatcher'):
                    jobs.recover(engine,config,queue_empty=empty)
                    count=jobs.dispatch(engine,config,lambda jid:app.send_task('file_platform.image.v1',args=[jid]))
                with open('/tmp/dispatcher-heartbeat','w') as f:f.write(str(time.time()))
                if count:print(json.dumps({'dispatched':count}),flush=True)
            except MaintenanceError:
                try:
                    check_startup_environment(engine, config)
                    Path('/tmp/dispatcher-heartbeat').write_text(str(time.time()))
                except Exception:print('{"dispatcher":"temporarily_unavailable"}',flush=True)
            except Exception:print('{"dispatcher":"temporarily_unavailable"}',flush=True)
            stop.wait(10)
    finally:cache.close();engine.dispose()


if __name__=='__main__':main()
