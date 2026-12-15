import hashlib
import io
import os
import uuid
import pytest
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers, login
from file_platform.models import Space, AuthorizationScope

class Store:
    def __init__(self): self.objects = {}
    def put(self,key,fileobj,size,sha256): self.objects[key] = fileobj.read()
    def stat(self,key):
        data=self.objects.get(key)
        return None if data is None else {'size':len(data),'sha256':hashlib.sha256(data).hexdigest()}
    def open(self,key,start=None,end=None): return io.BytesIO(self.objects[key][start:None if end is None else end+1])
    def delete(self,key): self.objects.pop(key,None)
    def list(self,prefix,marker=None,limit=100): return {'items':[{'key':k,'size':len(v)} for k,v in self.objects.items() if k.startswith(prefix)],'next_marker':None}

@pytest.fixture
def files_client(client,account,auth_engine):
    with Session(auth_engine) as db, db.begin():
        if not db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform')):
            db.add(AuthorizationScope(scope_type='PLATFORM',platform_key='platform'))
        space=Space(name='Files',kind='PERSONAL',owner_user_id=account.id); db.add(space); db.flush(); sid=space.id
    assert login(client,account).status_code==200
    client.app.state.object_store=Store()
    yield client,sid
    from file_platform import models as m
    with Session(auth_engine) as db, db.begin():
        if hasattr(m,'File'): db.execute(update(m.File).values(current_version_id=None))
        for name in ('DownloadLease','CleanupEvent','FileVersion','QuotaReservation','ObjectRecord','UploadSession','File','SpaceQuota'):
            cls=getattr(m,name,None)
            if cls is not None: db.execute(delete(cls))
        db.execute(delete(m.AuditEvent).where(m.AuditEvent.actor_id==account.id))
        db.execute(delete(Space).where(Space.id==sid))

def create(c,sid,data=b'hello',name='test.txt',**extra):
    return c.post(f'/api/v1/spaces/{sid}/uploads',headers={**csrf_headers(c),'Idempotency-Key':extra.pop('key',str(uuid.uuid4()))},json={'name':name,'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),**extra})

def put(c,uid,data=b'hello'):
    return c.put(f'/api/v1/uploads/{uid}/content',headers={**csrf_headers(c),'Content-Type':'application/octet-stream'},content=data)

def complete(c,uid): return c.post(f'/api/v1/uploads/{uid}/complete',headers=csrf_headers(c),json={})

def test_upload_fixed_download_and_repeated_complete(files_client):
    c,sid=files_client
    r=create(c,sid); assert r.status_code==201,r.text
    uid=r.json()['id']; assert put(c,uid).status_code==200
    r=complete(c,uid); assert r.status_code==200,r.text
    assert r.json()['state']=='COMPLETED'
    assert complete(c,uid).json()==r.json()
    listing=c.get(f'/api/v1/spaces/{sid}/files').json()
    assert listing['total']==1 and listing['quota']['used_bytes']==5 and listing['quota']['reserved_bytes']==0
    f=listing['items'][0]; url=f"/api/v1/files/{f['id']}/versions/{f['current_version_id']}/content"
    assert c.get(url).content==b'hello'
    assert c.head(url).status_code==200 and c.head(url).content==b''
    p=c.get(url,headers={'Range':'bytes=1-3'}); assert p.status_code==206 and p.content==b'ell'
    assert c.get(url,headers={'Range':'bytes=99-'}).status_code==416
    assert c.get(url,headers={'Range':'bytes=1-3','If-Range':'"wrong"'}).content==b'hello'

def test_hash_failure_cancel_and_quota_release(files_client):
    c,sid=files_client; uid=create(c,sid).json()['id']
    assert put(c,uid,b'wrong').status_code==422
    assert c.get(f'/api/v1/uploads/{uid}').json()['state']=='FAILED'
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes']==0
    uid=create(c,sid).json()['id']
    for _ in range(2): assert c.delete(f'/api/v1/uploads/{uid}',headers=csrf_headers(c)).status_code==200
    assert put(c,uid).status_code==409

def test_idempotency_name_normalization_and_version_conflict(files_client):
    c,sid=files_client; key=str(uuid.uuid4()); r=create(c,sid,name='CAFÉ.txt',key=key)
    assert r.status_code==201,r.text
    assert create(c,sid,name='CAFÉ.txt',key=key).json()['id']==r.json()['id']
    assert create(c,sid,name='other',key=key).status_code==409
    uid=r.json()['id']; put(c,uid); f=complete(c,uid).json()['file_id']
    assert create(c,sid,name='cafe\u0301.TXT').status_code==409
    a=create(c,sid,name='CAFÉ.txt',file_id=f,base_revision=1).json()['id']
    b=create(c,sid,name='CAFÉ.txt',file_id=f,base_revision=1).json()['id']
    put(c,a); put(c,b); assert complete(c,a).status_code==200
    assert complete(c,b).status_code==409
    assert c.get(f'/api/v1/files/{f}/versions').json()['total']==2
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes']==0

@pytest.mark.parametrize('name',['../a','NUL.txt','a/b','a\\b','x\n','.', 'a.'])
def test_unsafe_filename(files_client,name):
    c,sid=files_client; assert create(c,sid,name=name).status_code==422

def test_cleanup_expiry_grace_and_unknown_quarantine(files_client,auth_engine):
    from datetime import timedelta
    from file_platform.config import FileSettings
    from file_platform.models import UploadSession,ObjectRecord,utc_now
    from file_platform.cleanup import run_cleanup
    c,sid=files_client; store=c.app.state.object_store
    uid=create(c,sid).json()['id']; assert put(c,uid).status_code==200
    with Session(auth_engine) as db,db.begin():
        db.get(UploadSession,uid).expires_at=utc_now()-timedelta(seconds=10)
    store.objects['m2/objects/unknown']=b'orphan'
    run_cleanup(auth_engine,store,FileSettings())
    with Session(auth_engine) as db,db.begin():
        u=db.get(UploadSession,uid);assert u.state=='EXPIRED'
        o=db.get(ObjectRecord,u.active_attempt_id);assert o.state=='GARBAGE'
        o.delete_after=utc_now()-timedelta(seconds=1)
        key=o.object_key
        assert db.scalar(select(ObjectRecord).where(ObjectRecord.object_key=='m2/objects/unknown')).state=='QUARANTINED'
    assert key in store.objects
    run_cleanup(auth_engine,store,FileSettings())
    assert key not in store.objects and 'm2/objects/unknown' in store.objects
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes']==0

def test_download_response_always_releases_on_send_failure():
    import asyncio
    from file_platform.m2 import ClosingStreamingResponse
    closed=[]
    async def send(message): raise OSError('disconnect')
    async def receive(): return {'type':'http.disconnect'}
    response=ClosingStreamingResponse(iter([b'hello']),finalize=lambda:closed.append(True))
    from starlette.requests import ClientDisconnect
    with pytest.raises(ClientDisconnect):
        asyncio.run(response({'type':'http','asgi':{'spec_version':'2.4'}},receive,send))
    assert closed==[True]

def test_retained_file_guard_blocks_pending_and_published(files_client,auth_engine):
    from file_platform.m1 import ensure_no_retained_files
    from file_platform.auth import AuthError
    c,sid=files_client
    with Session(auth_engine) as db: ensure_no_retained_files(db,[sid])
    uid=create(c,sid).json()['id']
    with Session(auth_engine) as db,pytest.raises(AuthError,match='') as caught:
        ensure_no_retained_files(db,[sid])
    assert caught.value.code=='files_retained'
    c.delete(f'/api/v1/uploads/{uid}',headers=csrf_headers(c))
    with Session(auth_engine) as db: ensure_no_retained_files(db,[sid])
    uid=create(c,sid).json()['id'];put(c,uid);complete(c,uid)
    with Session(auth_engine) as db,pytest.raises(AuthError): ensure_no_retained_files(db,[sid])


def expire_attempt(engine, uid):
    from datetime import timedelta
    from file_platform.models import UploadSession, ObjectRecord, utc_now
    with Session(engine) as db, db.begin():
        u = db.get(UploadSession, uid)
        db.get(ObjectRecord, u.active_attempt_id).lease_until = utc_now() - timedelta(seconds=1)


@pytest.mark.parametrize('failure', ['storage_ack', 'database_commit'])
def test_written_object_recovers_after_upload_infrastructure_failure(files_client, auth_engine, monkeypatch, failure):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from file_platform.object_store import StorageError
    c, sid = files_client
    store = c.app.state.object_store
    uid = create(c, sid).json()['id']
    original_put = store.put
    armed = [False]
    writes = []

    def uncertain_put(*args):
        original_put(*args)
        writes.append(args[0])
        if failure == 'storage_ack':
            raise StorageError('Lost storage acknowledgement')
        armed[0] = True

    def fail_commit(db):
        if armed[0]:
            armed[0] = False
            raise OperationalError('injected commit failure', None, RuntimeError())

    monkeypatch.setattr(store, 'put', uncertain_put)
    event.listen(Session, 'before_commit', fail_commit)
    try:
        assert put(c, uid).status_code == 503
    finally:
        event.remove(Session, 'before_commit', fail_commit)
    assert c.get(f'/api/v1/uploads/{uid}').json()['state'] == 'UPLOADING'
    assert put(c, uid).status_code == 409  # An uncertain write must never be repeated.
    assert complete(c, uid).status_code == 409  # Active writer keeps its lease.
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes'] == 5
    expire_attempt(auth_engine, uid)
    recovered = complete(c, uid)
    assert recovered.status_code == 200, recovered.text
    assert complete(c, uid).json() == recovered.json()
    assert len(writes) == 1
    listing = c.get(f'/api/v1/spaces/{sid}/files').json()
    assert listing['total'] == 1 and listing['quota']['used_bytes'] == 5 and listing['quota']['reserved_bytes'] == 0


@pytest.mark.parametrize('failure', ['storage_read', 'database_commit'])
def test_complete_infrastructure_failure_preserves_recoverable_object(files_client, auth_engine, monkeypatch, failure):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from file_platform.models import FileVersion
    from file_platform.object_store import StorageError
    c, sid = files_client
    uid = create(c, sid).json()['id']
    assert put(c, uid).status_code == 200
    store = c.app.state.object_store
    original_stat = store.stat

    def unavailable_stat(key):
        raise StorageError('Temporary storage failure')

    def fail_publish(db):
        if any(isinstance(row, FileVersion) for row in db.identity_map.values()):
            raise OperationalError('injected publish commit failure', None, RuntimeError())

    if failure == 'storage_read':
        monkeypatch.setattr(store, 'stat', unavailable_stat)
    event.listen(Session, 'before_commit', fail_publish)
    try:
        assert complete(c, uid).status_code == 503
    finally:
        event.remove(Session, 'before_commit', fail_publish)
        monkeypatch.setattr(store, 'stat', original_stat)
    assert c.get(f'/api/v1/uploads/{uid}').json()['state'] == 'VERIFYING'
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes'] == 5
    assert complete(c, uid).status_code == 409
    expire_attempt(auth_engine, uid)
    assert complete(c, uid).status_code == 200
    listing = c.get(f'/api/v1/spaces/{sid}/files').json()
    assert listing['total'] == 1 and listing['quota']['used_bytes'] == 5 and listing['quota']['reserved_bytes'] == 0


def test_complete_obeys_storage_concurrency_limit(files_client, auth_engine):
    from dataclasses import replace
    from datetime import timedelta
    from file_platform.config import FileSettings
    from file_platform.models import UploadSession, ObjectRecord, utc_now
    c, sid = files_client
    c.app.state.files = replace(FileSettings(), upload_concurrency=1)
    first = create(c, sid, name='one.txt').json()['id']
    second = create(c, sid, name='two.txt').json()['id']
    assert put(c, first).status_code == 200
    assert put(c, second).status_code == 200
    with Session(auth_engine) as db, db.begin():
        u = db.get(UploadSession, first)
        o = db.get(ObjectRecord, u.active_attempt_id)
        o.state = 'WRITING'
        o.lease_until = utc_now() + timedelta(seconds=60)
    assert complete(c, second).status_code == 429
    expire_attempt(auth_engine, first)
    assert complete(c, second).status_code == 200
    assert complete(c, first).status_code == 200


@pytest.mark.parametrize('phase', ['upload', 'complete'])
def test_old_execution_cannot_publish_or_fail_reclaimed_attempt(files_client, auth_engine, monkeypatch, phase):
    from datetime import timedelta
    from file_platform.models import UploadSession, ObjectRecord, utc_now
    c, sid = files_client
    uid = create(c, sid).json()['id']
    store = c.app.state.object_store
    if phase == 'complete':
        assert put(c, uid).status_code == 200
    method = 'put' if phase == 'upload' else 'stat'
    original = getattr(store, method)

    def reclaimed(*args):
        result = original(*args)
        with Session(auth_engine) as db, db.begin():
            u = db.get(UploadSession, uid)
            db.get(ObjectRecord, u.active_attempt_id).lease_until = utc_now() + timedelta(seconds=600)
        return result

    monkeypatch.setattr(store, method, reclaimed)
    response = put(c, uid) if phase == 'upload' else complete(c, uid)
    assert response.status_code == 409
    assert response.json()['code'] == 'lease_lost'
    assert c.get(f'/api/v1/uploads/{uid}').json()['state'] == ('UPLOADING' if phase == 'upload' else 'VERIFYING')
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes'] == 5
    monkeypatch.setattr(store, method, original)
    expire_attempt(auth_engine, uid)
    assert complete(c, uid).status_code == 200


@pytest.mark.parametrize('content', [None, b'wrong'])
def test_recovery_rejects_missing_or_corrupt_object_and_releases_quota(files_client, auth_engine, content):
    from file_platform.models import UploadSession, ObjectRecord
    c, sid = files_client
    uid = create(c, sid).json()['id']
    assert put(c, uid).status_code == 200
    with Session(auth_engine) as db, db.begin():
        u = db.get(UploadSession, uid)
        o = db.get(ObjectRecord, u.active_attempt_id)
        u.state = 'UPLOADING'
        o.state = 'WRITING'
        key = o.object_key
    expire_attempt(auth_engine, uid)
    if content is None:
        c.app.state.object_store.objects.pop(key)
    else:
        c.app.state.object_store.objects[key] = content
    assert complete(c, uid).status_code == 422
    assert c.get(f'/api/v1/uploads/{uid}').json()['state'] == 'FAILED'
    listing = c.get(f'/api/v1/spaces/{sid}/files').json()
    assert listing['total'] == 0 and listing['quota']['used_bytes'] == 0 and listing['quota']['reserved_bytes'] == 0


def test_permission_revoked_during_verification_cannot_publish(files_client, auth_engine, account, monkeypatch):
    from file_platform.models import User, UploadSession, SpaceQuota, ObjectRecord
    c, sid = files_client
    uid = create(c, sid).json()['id']
    assert put(c, uid).status_code == 200
    store = c.app.state.object_store
    original = store.stat

    def revoke_and_stat(key):
        with Session(auth_engine) as db, db.begin():
            db.get(User, account.id).status = 'DISABLED'
        return original(key)

    monkeypatch.setattr(store, 'stat', revoke_and_stat)
    assert complete(c, uid).status_code == 401
    with Session(auth_engine) as db:
        u = db.get(UploadSession, uid)
        assert u.state == 'FAILED' and u.version_id is None
        assert db.get(ObjectRecord, u.active_attempt_id).state == 'GARBAGE'
        q = db.get(SpaceQuota, sid)
        assert q.used_bytes == 0 and q.reserved_bytes == 0


@pytest.mark.skipif(os.environ.get('RUN_MYSQL_INTEGRATION') != '1', reason='Requires real MySQL row locks')
def test_concurrent_reservations_cannot_exceed_space_quota(files_client):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Barrier
    from file_platform.config import FileSettings
    c, sid = files_client
    c.app.state.files = replace(FileSettings(), space_quota_bytes=10)
    headers = csrf_headers(c)
    barrier = Barrier(2)

    def reserve(index):
        barrier.wait(timeout=10)
        return c.post(f'/api/v1/spaces/{sid}/uploads',
            headers={**headers, 'Idempotency-Key': str(uuid.uuid4())},
            json={'name': f'race-{index}.txt', 'size': 6, 'sha256': hashlib.sha256(b'123456').hexdigest()})

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(reserve, range(2)))
    assert sorted(r.status_code for r in responses) == [201, 409]
    rejected = next(r for r in responses if r.status_code == 409)
    assert rejected.json()['code'] == 'quota_exceeded'
    listing = c.get(f'/api/v1/spaces/{sid}/files').json()
    assert listing['quota'] == {'limit_bytes': 10, 'used_bytes': 0, 'reserved_bytes': 6}
    uid = next(r.json()['id'] for r in responses if r.status_code == 201)
    assert c.delete(f'/api/v1/uploads/{uid}', headers=headers).status_code == 200
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes'] == 0
