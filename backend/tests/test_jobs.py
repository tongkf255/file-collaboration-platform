import uuid
from datetime import timedelta
import pytest
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from test_files import files_client, create, put, complete
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers
from file_platform import jobs
from file_platform.models import ImageJob, JobAttempt, JobOutbox, JobEnvironment, WorkerHeartbeat, ObjectRecord, SpaceQuota, File, utc_now

@pytest.fixture
def enable_maintenance(auth_engine):
    from sqlalchemy import event
    from file_platform import maintenance as m
    from file_platform.maintenance_gate import install_guard
    listener = None
    environment = None
    def enable(config):
        nonlocal listener, environment
        assert listener is None
        assert getattr(auth_engine, '_fp_maintenance', None) is None
        environment = config.environment_id
        m.register(auth_engine, environment, config.binding)
        listener = install_guard(auth_engine, environment, config.binding)
    yield enable
    if listener is not None:
        event.remove(auth_engine, 'begin', listener)
        del auth_engine._fp_maintenance
        with auth_engine.begin() as conn:
            for table in reversed(m.tables):
                conn.execute(delete(table).where(table.c.environment_id == environment))

@pytest.fixture
def setup_job(files_client, auth_engine):
    c, sid = files_client
    config = jobs.JobSettings('test', 'a'*64)
    c.app.state.jobs = config
    with Session(auth_engine) as db, db.begin():
        db.add(JobEnvironment(id='test', binding=config.binding, recovery_mode=False))
    uid = create(c, sid).json()['id']; put(c, uid)
    vid = complete(c, uid).json()['version_id']
    def submit():
        response = c.post(f'/api/v1/spaces/{sid}/jobs', headers={**csrf_headers(c), 'Idempotency-Key':str(uuid.uuid4())}, json={'version_id':vid,'kind':'THUMBNAIL'})
        assert response.status_code == 201, response.text
        return response.json()['id']
    yield c, sid, config, submit
    with Session(auth_engine) as db, db.begin():
        for cls in (JobOutbox, JobAttempt, ImageJob, WorkerHeartbeat, JobEnvironment): db.execute(delete(cls))

def test_off_by_default(monkeypatch):
    monkeypatch.delenv('JOBS_ENABLED', raising=False)
    assert jobs.JobSettings.from_env() is None


def test_cancelled_attempts_cannot_bypass_staging_budget(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job
    first=submit(); old=jobs.claim(auth_engine,cfg,first)
    assert c.post(f'/api/v1/jobs/{first}/cancel',headers=csrf_headers(c)).status_code==200
    with Session(auth_engine) as db,db.begin():
        obj=db.get(ObjectRecord,db.get(JobAttempt,old['attempt_id']).object_id)
        obj.size=100*1024*1024
    second=submit()
    assert jobs.claim(auth_engine,cfg,second) is None
    with Session(auth_engine) as db:
        assert db.get(ImageJob,second).error_code=='temporary_storage_full'
    with Session(auth_engine) as db,db.begin():
        db.get(ObjectRecord,db.get(JobAttempt,old['attempt_id']).object_id).state='DELETED'
    assert c.post(f'/api/v1/jobs/{second}/retry',headers=csrf_headers(c)).status_code==200
    assert jobs.claim(auth_engine,cfg,second) is not None


def test_expired_attempt_temp_directory_reclaimed_only_after_protection(setup_job,auth_engine,tmp_path):
    from file_platform import job_worker
    c,sid,cfg,submit=setup_job; jid=submit(); work=jobs.claim(auth_engine,cfg,jid)
    path=tmp_path/('image-job-'+work['attempt_id']);path.mkdir();(path/'input').write_bytes(b'test')
    assert hasattr(job_worker,'sweep_temporary'), 'crashed attempt janitor missing'
    job_worker.sweep_temporary(auth_engine,cfg,tmp_path)
    assert path.exists()
    with Session(auth_engine) as db,db.begin():
        attempt=db.get(JobAttempt,work['attempt_id'])
        attempt.lease_until=attempt.protect_until=utc_now()-timedelta(seconds=1)
    job_worker.sweep_temporary(auth_engine,cfg,tmp_path)
    assert not path.exists()


@pytest.mark.parametrize('maintenance_enabled', [False, True])
def test_stored_result_survives_commit_failure_then_retries_without_duplicate(setup_job,auth_engine,monkeypatch,maintenance_enabled,enable_maintenance):
    import io
    from PIL import Image
    from sqlalchemy.exc import OperationalError
    from file_platform.job_worker import run_job
    from file_platform.cleanup import run_cleanup
    from file_platform.config import FileSettings
    c,sid,cfg,_=setup_job
    stream=io.BytesIO();Image.new('RGB',(80,40),'blue').save(stream,format='PNG');raw=stream.getvalue()
    uid=create(c,sid,data=raw,name='failure.png').json()['id'];put(c,uid,raw);vid=complete(c,uid).json()['version_id']
    r=c.post(f'/api/v1/spaces/{sid}/jobs',headers={**csrf_headers(c),'Idempotency-Key':str(uuid.uuid4())},json={'version_id':vid,'kind':'THUMBNAIL'})
    jid=r.json()['id'];original=jobs.publish
    def unavailable(*_):raise OperationalError('commit',{},Exception('test outage'))
    monkeypatch.setattr(jobs,'publish',unavailable)
    store=c.app.state.object_store
    if maintenance_enabled:
        from file_platform import maintenance as m
        enable_maintenance(cfg)
        with pytest.raises(OperationalError): run_job(auth_engine,store,cfg,jid)
        with auth_engine.connect().execution_options(fp_maintenance_control=True) as conn:
            assert conn.scalar(select(m.environment_executions.c.status)) == 'ACTIVE'
    else:
        assert not run_job(auth_engine,store,cfg,jid)
    with Session(auth_engine) as db,db.begin():
        job=db.get(ImageJob,jid);assert job.state=='RUNNING' and job.result_file_id is None
        attempt=db.get(JobAttempt,job.active_attempt_id);old=attempt.id
        obj=db.get(ObjectRecord,attempt.object_id);key=obj.object_key;assert key in store.objects
        attempt.lease_until=utc_now()-timedelta(seconds=1)
    jobs.recover(auth_engine,cfg)
    with Session(auth_engine) as db,db.begin():db.get(ImageJob,jid).available_at=utc_now()-timedelta(seconds=1)
    monkeypatch.setattr(jobs,'publish',original)
    assert run_job(auth_engine,store,cfg,jid)
    with Session(auth_engine) as db,db.begin():
        attempt=db.get(JobAttempt,old);attempt.protect_until=utc_now()-timedelta(seconds=1)
        obj=db.get(ObjectRecord,attempt.object_id);obj.lease_until=obj.delete_after=attempt.protect_until
    assert run_cleanup(auth_engine,store,FileSettings())['deleted']==1
    assert key not in store.objects
    with Session(auth_engine) as db:
        job=db.get(ImageJob,jid);assert job.state=='SUCCEEDED' and job.attempts==2
        assert db.get(SpaceQuota,sid).reserved_bytes==0

def test_claim_publish_once_and_collision(setup_job, auth_engine, account):
    c,sid,cfg,submit=setup_job; jid=submit()
    attempt=jobs.claim(auth_engine,cfg,jid)
    assert jobs.claim(auth_engine,cfg,jid) is None
    with Session(auth_engine) as db,db.begin():
        name='缩略图-'+jid+'.jpg'
        db.add(File(space_id=sid,name=name,name_key=name.casefold(),created_by=account.id))
    assert jobs.publish(auth_engine,cfg,jid,attempt['attempt_id'],8,'b'*64)
    assert not jobs.publish(auth_engine,cfg,jid,attempt['attempt_id'],8,'b'*64)
    with Session(auth_engine) as db:
        assert db.get(SpaceQuota,sid).reserved_bytes==0
        assert db.get(SpaceQuota,sid).used_bytes==13

def test_cancel_fences_and_protects_input(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; jid=submit(); a=jobs.claim(auth_engine,cfg,jid)
    assert c.post(f'/api/v1/jobs/{jid}/cancel',headers=csrf_headers(c)).status_code==200
    assert not jobs.heartbeat(auth_engine,cfg,jid,a['attempt_id'])
    assert not jobs.publish(auth_engine,cfg,jid,a['attempt_id'],8,'b'*64)
    with Session(auth_engine) as db:
        obj=db.scalar(select(ObjectRecord).where(ObjectRecord.object_key==a['input_key']))
        assert jobs.input_protected(db,obj.id)


def test_result_version_stays_fixed_when_result_file_changes(setup_job,auth_engine):
    from file_platform.models import FileVersion
    c,sid,cfg,submit=setup_job; jid=submit(); work=jobs.claim(auth_engine,cfg,jid)
    assert jobs.publish(auth_engine,cfg,jid,work['attempt_id'],8,'b'*64)
    with Session(auth_engine) as db,db.begin():
        job=db.get(ImageJob,jid); file=db.get(File,job.result_file_id)
        original=file.current_version_id
        source=db.get(FileVersion,job.input_version_id)
        obj=ObjectRecord(object_key='m2/objects/'+str(uuid.uuid4()),size=source.size,sha256=source.sha256,state='LIVE')
        db.add(obj);db.flush()
        replacement=FileVersion(file_id=file.id,version_no=2,object_id=obj.id,
            size=source.size,sha256=source.sha256,created_by=job.created_by)
        db.add(replacement);db.flush();file.current_version_id=replacement.id
    result=c.get(f'/api/v1/spaces/{sid}/jobs').json()['items'][0]
    assert result['result_version_id']==original

def test_manual_retry_has_three_attempts_per_generation(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; jid=submit(); a=jobs.claim(auth_engine,cfg,jid)
    jobs.failure(auth_engine,cfg,jid,a['attempt_id'],'invalid_image',False)
    assert c.post(f'/api/v1/jobs/{jid}/retry',headers=csrf_headers(c)).status_code==200
    for n in range(3):
        with Session(auth_engine) as db,db.begin(): db.get(ImageJob,jid).available_at=utc_now()-timedelta(seconds=1)
        a=jobs.claim(auth_engine,cfg,jid); assert a
        jobs.failure(auth_engine,cfg,jid,a['attempt_id'],'storage_unavailable',True)
    with Session(auth_engine) as db: assert db.get(ImageJob,jid).state=='FAILED'

def test_recovery_fair_and_terminal_stays_terminal(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; first=submit(); second=submit()
    with Session(auth_engine) as db,db.begin(): db.get(ImageJob,second).task_schema_version=999
    jobs.recover(auth_engine,cfg,batch=1); jobs.recover(auth_engine,cfg,batch=1)
    with Session(auth_engine) as db: assert db.get(ImageJob,second).state=='FAILED'
    assert jobs.claim(auth_engine,cfg,second) is None

def test_dispatch_return_cannot_mark_new_retry_sent(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; jid=submit()
    def send(j):
        a=jobs.claim(auth_engine,cfg,j)
        jobs.failure(auth_engine,cfg,j,a['attempt_id'],'storage_unavailable',True)
    jobs.dispatch(auth_engine,cfg,send)
    with Session(auth_engine) as db: assert db.get(JobOutbox,jid).published_at is None

def test_delete_cancels_and_cleanup_waits_for_io_protection(setup_job,auth_engine):
    from file_platform.cleanup import run_cleanup
    from file_platform.config import FileSettings
    from file_platform.models import FileVersion
    c,sid,cfg,submit=setup_job; jid=submit(); a=jobs.claim(auth_engine,cfg,jid)
    with Session(auth_engine) as db:
        fid=db.get(FileVersion,db.get(ImageJob,jid).input_version_id).file_id
    assert c.delete(f'/api/v1/files/{fid}',headers=csrf_headers(c)).status_code==200
    store=c.app.state.object_store; store.objects[a['output_key']]=b'partial'
    run_cleanup(auth_engine,store,FileSettings())
    assert a['input_key'] in store.objects and a['output_key'] in store.objects
    with Session(auth_engine) as db,db.begin():
        assert db.get(ImageJob,jid).state=='CANCELLED'
        attempt=db.get(JobAttempt,a['attempt_id']); attempt.protect_until=utc_now()-timedelta(seconds=1)
        obj=db.get(ObjectRecord,attempt.object_id);obj.delete_after=obj.lease_until=attempt.protect_until
    run_cleanup(auth_engine,store,FileSettings())
    assert a['input_key'] not in store.objects and a['output_key'] not in store.objects

def test_disabled_endpoint_is_controlled(setup_job):
    c,sid,cfg,submit=setup_job; c.app.state.jobs=None
    assert c.get(f'/api/v1/spaces/{sid}/jobs').status_code==503

def test_expired_attempt_cannot_heartbeat_publish_or_fail_new_attempt(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; jid=submit(); old=jobs.claim(auth_engine,cfg,jid)
    with Session(auth_engine) as db,db.begin():
        db.get(JobAttempt,old['attempt_id']).lease_until=utc_now()-timedelta(seconds=1)
    assert not jobs.heartbeat(auth_engine,cfg,jid,old['attempt_id'])
    jobs.recover(auth_engine,cfg)
    with Session(auth_engine) as db,db.begin(): db.get(ImageJob,jid).available_at=utc_now()-timedelta(seconds=1)
    new=jobs.claim(auth_engine,cfg,jid)
    assert new['output_key'] != old['output_key']
    assert not jobs.publish(auth_engine,cfg,jid,old['attempt_id'],8,'b'*64)
    jobs.failure(auth_engine,cfg,jid,old['attempt_id'],'invalid_image',False)
    assert jobs.publish(auth_engine,cfg,jid,new['attempt_id'],8,'b'*64)

def test_revoked_user_cannot_publish(setup_job,auth_engine,account):
    from file_platform.models import User
    c,sid,cfg,submit=setup_job; jid=submit(); a=jobs.claim(auth_engine,cfg,jid)
    with Session(auth_engine) as db,db.begin(): db.get(User,account.id).status='DISABLED'
    assert not jobs.publish(auth_engine,cfg,jid,a['attempt_id'],8,'b'*64)
    with Session(auth_engine) as db:
        assert db.get(ImageJob,jid).state=='CANCELLED'
        assert db.get(SpaceQuota,sid).reserved_bytes==0

def test_recovery_requires_live_worker_and_empty_queue(setup_job,auth_engine):
    c,sid,cfg,submit=setup_job; jid=submit()
    jobs.dispatch(auth_engine,cfg,lambda _:None)
    with Session(auth_engine) as db,db.begin(): db.get(JobOutbox,jid).published_at=utc_now()-timedelta(minutes=10)
    jobs.recover(auth_engine,cfg,queue_empty=True)
    with Session(auth_engine) as db: assert db.get(JobOutbox,jid).published_at is not None
    jobs.record_worker_heartbeat(auth_engine,cfg,'test-worker')
    jobs.recover(auth_engine,cfg,queue_empty=False)
    with Session(auth_engine) as db: assert db.get(JobOutbox,jid).published_at is not None
    jobs.recover(auth_engine,cfg,queue_empty=True)
    with Session(auth_engine) as db: assert db.get(JobOutbox,jid).published_at is None

def test_environment_recovery_mode_fails_closed(setup_job,auth_engine):
    from file_platform.config import ConfigurationError
    c,sid,cfg,submit=setup_job; jid=submit()
    with Session(auth_engine) as db,db.begin(): db.get(JobEnvironment,'test').recovery_mode=True
    with pytest.raises(ConfigurationError): jobs.claim(auth_engine,cfg,jid)
    assert c.get(f'/api/v1/spaces/{sid}/jobs').status_code==503

def test_migration_matches_models():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, event
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.autogenerate import compare_metadata
    from file_platform.database import Base
    engine=create_engine('sqlite://')
    @event.listens_for(engine,'connect')
    def sqlite_functions(conn,_): conn.create_function('CHAR_LENGTH',1,len)
    new={'job_environments','image_jobs','job_attempts','job_outbox','worker_heartbeats'}
    Base.metadata.create_all(engine,tables=[t for t in Base.metadata.sorted_tables if t.name not in new])
    path=Path(__file__).parents[1]/'migrations/versions/0006_image_jobs.py'
    spec=importlib.util.spec_from_file_location('migration0006',path);migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    with engine.begin() as conn:
        ctx=MigrationContext.configure(conn,opts={'target_metadata':Base.metadata})
        with Operations.context(ctx): migration.upgrade()
        differences=compare_metadata(ctx,Base.metadata)
        # SQLite cannot represent the existing use_alter circular file pointer.
        differences=[d for d in differences if not (d[0]=='add_fk' and d[1].name=='fk_files_current_version')]
        assert differences==[]
    engine.dispose()

def test_worker_real_image_roundtrip_and_duplicate_delivery(setup_job,auth_engine):
    import io
    from PIL import Image
    from file_platform.job_worker import run_job
    c,sid,cfg,submit=setup_job
    image=io.BytesIO(); Image.new('RGBA',(700,350),(255,0,0,80)).save(image,format='PNG'); raw=image.getvalue()
    uid=create(c,sid,data=raw,name='source.png').json()['id']; assert put(c,uid,raw).status_code==200
    vid=complete(c,uid).json()['version_id']
    response=c.post(f'/api/v1/spaces/{sid}/jobs',headers={**csrf_headers(c),'Idempotency-Key':str(uuid.uuid4())},json={'version_id':vid,'kind':'THUMBNAIL'})
    assert response.status_code==201,response.text
    jid=response.json()['id'];store=c.app.state.object_store
    assert run_job(auth_engine,store,cfg,jid)
    assert not run_job(auth_engine,store,cfg,jid)
    with Session(auth_engine) as db:
        job=db.get(ImageJob,jid);assert job.state=='SUCCEEDED' and job.attempts==1
        result=db.get(File,job.result_file_id);fid,vid=result.id,result.current_version_id
    response=c.get(f'/api/v1/files/{fid}/versions/{vid}/content');assert response.status_code==200
    with Image.open(io.BytesIO(response.content)) as result:
        assert result.format=='JPEG' and result.size==(512,256) and result.mode=='RGB'

def test_account_retention_guard_includes_jobs_and_uncollected_attempts(setup_job,auth_engine,account):
    from file_platform.m1 import ensure_no_retained_files
    from file_platform.auth import AuthError
    c,sid,cfg,submit=setup_job; jid=submit()
    with Session(auth_engine) as db,pytest.raises(AuthError): ensure_no_retained_files(db,[],account.id)
    a=jobs.claim(auth_engine,cfg,jid)
    jobs.failure(auth_engine,cfg,jid,a['attempt_id'],'invalid_image',False)
    with Session(auth_engine) as db,pytest.raises(AuthError): ensure_no_retained_files(db,[],account.id)
    with Session(auth_engine) as db,db.begin():
        db.get(ObjectRecord,db.get(JobAttempt,a['attempt_id']).object_id).state='DELETED'
    with Session(auth_engine) as db: ensure_no_retained_files(db,[],account.id)


def test_uncertain_dispatch_does_not_finish_maintenance_execution(setup_job, auth_engine, enable_maintenance):
    from file_platform import maintenance as m
    from file_platform.maintenance_gate import background_execution
    _, _, cfg, submit = setup_job
    submit()
    enable_maintenance(cfg)
    def uncertain_send(_): raise RuntimeError('delivery response lost')
    with pytest.raises(RuntimeError):
        with background_execution(auth_engine, 'dispatcher'):
            jobs.dispatch(auth_engine, cfg, uncertain_send)
    with auth_engine.connect().execution_options(fp_maintenance_control=True) as conn:
        assert conn.scalar(select(m.environment_executions.c.status)) == 'ACTIVE'
