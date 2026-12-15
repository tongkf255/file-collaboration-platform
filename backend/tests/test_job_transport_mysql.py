"""Real Linux Celery/Redis/MySQL failure recovery in disposable test infrastructure."""
import hashlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from datetime import timedelta
from dataclasses import replace
import uuid
import pytest
from sqlalchemy.orm import Session
from sqlalchemy import select
from redis import Redis
from test_jobs import setup_job
from test_files import files_client,create,put,complete
from test_auth import auth_engine,password_hash,account,cache,client,csrf_headers
from file_platform import jobs
from file_platform.models import ImageJob,JobAttempt,JobEnvironment,JobOutbox,FileVersion,utc_now
from file_platform.job_runtime import make_celery

pytestmark=pytest.mark.skipif(os.name!='posix' or os.environ.get('RUN_AUTH_REDIS_INTEGRATION')!='1',reason='Disposable Linux MySQL and Redis required')


def wait_for(fn,timeout=45):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        value=fn()
        if value:return value
        time.sleep(.25)
    raise AssertionError('Timed out waiting for actual worker state')


@pytest.fixture
def transport(setup_job,auth_engine,tmp_path,monkeypatch):
    from PIL import Image
    from kombu import pools
    # The HTTP cache fixture flushes the disposable Redis between tests, including
    # exchange bindings. Do not reuse channels that cache the prior declarations.
    pools.reset()
    c,sid,cfg,_=setup_job
    env=dict(os.environ,JOBS_ENABLED='1',JOBS_ENVIRONMENT_ID=cfg.environment_id,
        JOBS_REDIS_HOST='127.0.0.1',OBS_ENDPOINT='https://unused.example.test',OBS_BUCKET='test-only',
        JOBS_CLUSTER_ID='disposable',POD_NAMESPACE='test',FP_TEST_OBJECT_ROOT=str(tmp_path))
    for k,v in env.items():monkeypatch.setenv(k,v)
    binding=jobs.environment_binding();cfg=replace(cfg,binding=binding)
    env['JOBS_ENVIRONMENT_BINDING']=binding
    with Session(auth_engine) as db,db.begin():db.get(JobEnvironment,cfg.environment_id).binding=binding
    c.app.state.jobs=cfg
    secret=tmp_path/'test-only';secret.write_text('test-only')
    env.update(OBS_ACCESS_KEY_ID_FILE=str(secret),OBS_SECRET_ACCESS_KEY_FILE=str(secret))
    url='redis://127.0.0.1:'+os.environ['AUTH_TEST_REDIS_PORT']+'/0'
    env['FP_TEST_BROKER_URL']=url
    app=make_celery(url,cfg.environment_id)
    raw=io.BytesIO();Image.new('RGB',(800,400),'green').save(raw,format='PNG');data=raw.getvalue()
    uid=create(c,sid,data=data,name='real.png').json()['id'];assert put(c,uid,data).status_code==200
    vid=complete(c,uid).json()['version_id']
    for key,value in c.app.state.object_store.objects.items():(tmp_path/hashlib.sha256(key.encode()).hexdigest()).write_bytes(value)
    processes=[]
    def start(delay=False):
        p=subprocess.Popen([sys.executable,str(Path(__file__).with_name('job_process.py'))],
            env={**env,**({'FP_TEST_DELAY_INPUT':'1'} if delay else {})},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        processes.append(p);return p
    def stop(p):
        if p.poll() is None:
            os.killpg(p.pid,signal.SIGKILL);p.wait(timeout=10)
    def submit():
        r=c.post(f'/api/v1/spaces/{sid}/jobs',headers={**csrf_headers(c),'Idempotency-Key':str(uuid.uuid4())},json={'version_id':vid,'kind':'THUMBNAIL'})
        assert r.status_code==201,r.text
        return r.json()['id']
    yield cfg,app,start,stop,submit,tmp_path
    for p in processes:stop(p)
    app.close()


def state(engine,jid):
    with Session(engine) as db:return db.get(ImageJob,jid).state


def test_killed_worker_recovers_once_and_cleans_attempt_temp(transport,auth_engine):
    from file_platform.job_worker import sweep_temporary
    cfg,app,start,stop,submit,folder=transport
    jid=submit();first=start(True)
    assert jobs.dispatch(auth_engine,cfg,lambda j:app.send_task('file_platform.image.v1',args=[j]))==1
    wait_for(lambda:(folder/'input-started').exists())
    assert state(auth_engine,jid)=='RUNNING'
    with Session(auth_engine) as db:aid=db.get(ImageJob,jid).active_attempt_id
    temp=Path('/tmp')/('image-job-'+aid)
    assert temp.is_dir()
    stop(first)
    with Session(auth_engine) as db,db.begin():
        attempt=db.get(JobAttempt,aid);attempt.lease_until=attempt.protect_until=utc_now()-timedelta(seconds=1)
    sweep_temporary(auth_engine,cfg)
    assert not temp.exists()
    jobs.recover(auth_engine,cfg)
    with Session(auth_engine) as db,db.begin():db.get(ImageJob,jid).available_at=db.get(JobOutbox,jid).available_at=utc_now()-timedelta(seconds=1)
    start()
    jobs.dispatch(auth_engine,cfg,lambda j:app.send_task('file_platform.image.v1',args=[j]))
    app.send_task('file_platform.image.v1',args=[jid])
    wait_for(lambda:state(auth_engine,jid)=='SUCCEEDED')
    with Session(auth_engine) as db:
        job=db.get(ImageJob,jid)
        assert job.attempts==2
        assert len(list(db.scalars(select(FileVersion).where(FileVersion.file_id==job.result_file_id))))==1
    assert not jobs.publish(auth_engine,cfg,jid,aid,5,'a'*64)


def test_lost_published_message_is_rebuilt_from_database(transport,auth_engine):
    cfg,app,start,stop,submit,folder=transport
    jid=submit()
    assert jobs.dispatch(auth_engine,cfg,lambda j:app.send_task('file_platform.image.v1',args=[j]))==1
    cache=Redis.from_url(os.environ.get('FP_TEST_BROKER_URL','redis://127.0.0.1:'+os.environ['AUTH_TEST_REDIS_PORT']+'/0'))
    key=cfg.environment_id+':'+app.conf.task_default_queue
    assert cache.llen(key)==1, (key, cache.keys())
    cache.delete(key);cache.close()
    with Session(auth_engine) as db,db.begin():db.get(JobOutbox,jid).published_at=utc_now()-timedelta(seconds=121)
    jobs.record_worker_heartbeat(auth_engine,cfg,'recovery-test')
    jobs.recover(auth_engine,cfg,queue_empty=True)
    start()
    assert jobs.dispatch(auth_engine,cfg,lambda j:app.send_task('file_platform.image.v1',args=[j]))==1
    wait_for(lambda:state(auth_engine,jid)=='SUCCEEDED')


def test_broker_failure_keeps_outbox_durable(transport,auth_engine):
    cfg,app,start,stop,submit,folder=transport
    jid=submit()
    unavailable=make_celery('redis://127.0.0.1:1/0',cfg.environment_id)
    assert jobs.dispatch(auth_engine,cfg,lambda j:unavailable.send_task('file_platform.image.v1',args=[j]))==0
    unavailable.close()
    with Session(auth_engine) as db,db.begin():
        out=db.get(JobOutbox,jid);assert out.published_at is None
        out.claim_until=utc_now()-timedelta(seconds=1)
    start()
    assert jobs.dispatch(auth_engine,cfg,lambda j:app.send_task('file_platform.image.v1',args=[j]))==1
    wait_for(lambda:state(auth_engine,jid)=='SUCCEEDED')
