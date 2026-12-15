"""M2 file lifecycle. All storage I/O happens outside short database transactions."""
from contextlib import contextmanager
from datetime import timedelta
import asyncio
import hashlib
import json
import re
import tempfile
import time
import unicodedata
from urllib.parse import quote
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import Field, field_validator, model_validator
from sqlalchemy import select, func, delete
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from .auth import AuthError, SESSION_COOKIE, cookie_token, check_csrf, locked_session
from .identity import has_scoped_permission
from .m1 import Body, parse_body, pagination, audit, space_allowed, team_scope, platform
from .models import (AuthorizationScope, Space, SpaceQuota, File, FileVersion, UploadSession,
                     QuotaReservation, ObjectRecord, DownloadLease, User, Team, new_id, utc_now)
from .object_store import StorageError

router = APIRouter(prefix='/api/v1', tags=['files'])
TERMINAL = {'COMPLETED', 'ABORTED', 'EXPIRED', 'FAILED'}
CHUNK = 256 * 1024


def error(status, code, message):
    raise AuthError(status, code, message)


def filename(value):
    value = unicodedata.normalize('NFC', value)
    key = unicodedata.normalize('NFKC', value).casefold()
    if (not value or len(value) > 255 or len(key) > 255 or len(value.encode('utf-8')) > 255
        or value != value.strip() or key.endswith(('.', ' '))
        or any(unicodedata.category(c).startswith('C') or c in '/\\:<>"|?*' for c in key)
        or key in {'.', '..'} or re.fullmatch(r'(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?',key)):
        raise ValueError('Invalid filename')
    return value, key


class CreateUpload(Body):
    name: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    file_id: str | None = None
    base_revision: int | None = Field(default=None, ge=1)

    @field_validator('name')
    @classmethod
    def valid_name(cls, value): return filename(value)[0]

    @model_validator(mode='after')
    def update_pair(self):
        if (self.file_id is None) != (self.base_revision is None): raise ValueError('Update requires file and revision')
        return self


def db_now(db):
    # Production leases use the database clock, not clocks on separate replicas.
    if db.bind.dialect.name == 'mysql':
        from sqlalchemy import text
        return db.scalar(text('SELECT UTC_TIMESTAMP(6)'))
    return utc_now()


@contextmanager
def transaction(request):
    token = cookie_token(request, SESSION_COOKIE)
    if request.method not in {'GET', 'HEAD'}: check_csrf(request, token)
    with Session(request.app.state.database, expire_on_commit=False) as db, db.begin():
        db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform').with_for_update())
        session, user, instant = locked_session(db, token, request.app.state.auth)
        if user.must_change_password: error(403,'password_change_required','请先修改临时密码')
        session.last_seen_at = instant
        yield db, user


def limits(request):
    from .config import FileSettings
    return getattr(request.app.state, 'files', FileSettings())


def require_space(db, user, sid, write=False):
    space = db.scalar(select(Space).where(Space.id == sid).with_for_update())
    if space is None or not space_allowed(db,user,space): error(404,'not_found','空间不存在或没有访问权限')
    if write and not can_write(db,user,space): error(403,'forbidden','没有上传权限')
    return space


def can_write(db,user,space):
    return can_action(db, user, space, 'file.upload')


def can_action(db,user,space,action):
    if space.kind == 'PERSONAL': return space.owner_user_id == user.id
    scope=team_scope(db,space.team_id)
    return scope is not None and has_scoped_permission(db,user.id,action,scope.id)


def quota(db, sid, config):
    row=db.get(SpaceQuota,sid)
    if row is None:
        row=SpaceQuota(space_id=sid,limit_bytes=config.space_quota_bytes,used_bytes=0,reserved_bytes=0)
        db.add(row); db.flush()
    return row


def upload_view(u):
    return {k:getattr(u,k) for k in ('id','state','expires_at','file_id','version_id')}


def owned_upload(db,user,uid,write=True):
    # Read the locator only after the platform/user locks; lock space before upload.
    locator=db.get(UploadSession,uid)
    if locator is None or locator.user_id != user.id: error(404,'not_found','上传不存在')
    space = require_space(db,user,locator.space_id,write=write)
    if write and locator.file_id and not can_action(db,user,space,'file.update'):
        error(403,'forbidden','没有更新版本权限')
    return db.scalar(select(UploadSession).where(UploadSession.id==uid).with_for_update())


def release(db,u,consume=False):
    r=db.get(QuotaReservation,u.id)
    if r is not None and r.state=='RESERVED':
        q=db.get(SpaceQuota,u.space_id); q.reserved_bytes-=r.bytes
        if consume: q.used_bytes+=r.bytes
        r.state='CONSUMED' if consume else 'RELEASED'


def terminate(db,u,state,config):
    if u.state in TERMINAL: return
    u.state=state; release(db,u)
    obj=db.get(ObjectRecord,u.active_attempt_id) if u.active_attempt_id else None
    if obj is not None and obj.state not in {'LIVE','DELETED','QUARANTINED'}:
        obj.state='GARBAGE'
        obj.delete_after=max(db_now(db),obj.lease_until or db_now(db))+timedelta(seconds=config.cleanup_grace_seconds)


def ensure_live(db,u,config):
    if u.state in TERMINAL: error(409,'upload_finished','上传已经结束，请重新创建上传')
    if u.expires_at <= db_now(db): error(409,'upload_expired','上传已过期，请重新创建上传')


@router.get('/spaces/{space_id}/files')
def list_files(space_id:str,request:Request,bounds=Depends(pagination)):
    with transaction(request) as (db,user):
        space=require_space(db,user,space_id); q=quota(db,space.id,limits(request))
        limit,offset=bounds
        query=select(File,FileVersion).join(FileVersion,File.current_version_id==FileVersion.id).where(File.space_id==space.id,File.deleted_at.is_(None))
        items=[]
        for f,v in db.execute(query.order_by(File.name_key,File.id).limit(limit).offset(offset)):
            items.append(dict(id=f.id,name=f.name,size=v.size,sha256=v.sha256,current_version_id=v.id,revision=f.revision,created_at=f.created_at))
        return dict(items=items,total=db.scalar(select(func.count()).select_from(File).where(File.space_id==space.id,File.deleted_at.is_(None),File.current_version_id.is_not(None))),
                    quota={k:getattr(q,k) for k in ('limit_bytes','used_bytes','reserved_bytes')},can_upload=can_write(db,user,space),can_download=can_action(db,user,space,'file.download'),can_update=can_write(db,user,space) and can_action(db,user,space,'file.update'),can_delete=can_action(db,user,space,'file.delete'),max_file_bytes=limits(request).max_file_bytes)


@router.post('/spaces/{space_id}/uploads',status_code=201)
def create_upload(space_id:str,request:Request,body=Depends(parse_body(CreateUpload))):
    key=request.headers.get('Idempotency-Key','')
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',key): error(422,'idempotency_key_required','请提供有效的幂等键')
    config=limits(request)
    if body.size > config.max_file_bytes: error(413,'file_too_large','文件超过大小上限')
    digest=hashlib.sha256(json.dumps({'space_id':space_id,**body.model_dump()},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with transaction(request) as (db,user):
        space=require_space(db,user,space_id,write=True)
        if body.file_id and not can_action(db,user,space,'file.update'):
            error(403,'forbidden','没有更新版本权限')
        old=db.scalar(select(UploadSession).where(UploadSession.user_id==user.id,UploadSession.idempotency_key==key))
        if old is not None:
            if old.request_hash != digest: error(409,'idempotency_conflict','同一幂等键不能用于不同内容')
            return upload_view(old)
        name,name_key=filename(body.name)
        if body.file_id:
            f=db.get(File,body.file_id)
            if f is None or f.deleted_at is not None or f.space_id!=space_id: error(404,'not_found','文件不存在')
            if f.revision!=body.base_revision: error(409,'revision_conflict','文件版本已变化，请刷新后重新确认')
            if f.name_key!=name_key: error(409,'name_conflict','更新版本不能重命名文件')
        elif db.scalar(select(File.id).where(File.space_id==space_id,File.name_key==name_key)):
            error(409,'name_conflict','同名文件已存在，请明确选择更新版本')
        q=quota(db,space_id,config)
        if q.used_bytes+q.reserved_bytes+body.size>q.limit_bytes: error(409,'quota_exceeded','空间剩余容量不足')
        u=UploadSession(space_id=space_id,user_id=user.id,file_id=body.file_id,base_revision=body.base_revision,name=name,name_key=name_key,size=body.size,sha256=body.sha256,idempotency_key=key,request_hash=digest,state='CREATED',expires_at=db_now(db)+timedelta(seconds=config.upload_seconds))
        db.add(u);db.flush();q.reserved_bytes+=body.size
        db.add(QuotaReservation(upload_id=u.id,space_id=space_id,bytes=body.size,state='RESERVED'))
        audit(db,request,user,'file.upload_create','UPLOAD',u.id)
        return upload_view(u)


@router.get('/uploads/{upload_id}')
def get_upload(upload_id:str,request:Request):
    with transaction(request) as (db,user): return upload_view(owned_upload(db,user,upload_id,write=False))


@router.delete('/uploads/{upload_id}')
def cancel_upload(upload_id:str,request:Request):
    with transaction(request) as (db,user):
        u=owned_upload(db,user,upload_id,write=False)
        if u.state=='COMPLETED': error(409,'already_completed','文件已经发布，不能取消')
        if u.state not in TERMINAL:
            terminate(db,u,'ABORTED',limits(request));audit(db,request,user,'file.upload_cancel','UPLOAD',u.id)
        return upload_view(u)


def fail_attempt(engine,uid,attempt,config,claim):
    # Works even after the user's session/permission has been revoked.
    with Session(engine) as db,db.begin():
        db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform').with_for_update())
        u=db.get(UploadSession,uid)
        o=db.get(ObjectRecord,attempt)
        if u and u.active_attempt_id==attempt and o is not None and o.lease_until==claim:
            terminate(db,u,'FAILED',config)


@router.put('/uploads/{upload_id}/content')
async def upload_content(upload_id:str,request:Request):
    if request.headers.get('content-type','').split(';',1)[0].strip()!='application/octet-stream': error(415,'binary_required','请使用二进制文件内容')
    config=limits(request);engine=request.app.state.database;store=request.app.state.object_store
    with transaction(request) as (db,user):
        u=owned_upload(db,user,upload_id);ensure_live(db,u,config)
        if u.state!='CREATED': error(409,'upload_busy','上传正在处理或已接收，请查询状态')
        active=db.scalar(select(func.count()).select_from(ObjectRecord).where(ObjectRecord.state=='WRITING',ObjectRecord.lease_until>db_now(db)))
        if active>=config.upload_concurrency: error(429,'upload_capacity','上传繁忙，请稍后重试')
        attempt=new_id();now=db_now(db)
        obj=ObjectRecord(id=attempt,upload_id=u.id,object_key=f'm2/objects/{u.space_id}/{u.id}/{attempt}',size=u.size,sha256=u.sha256,state='WRITING',lease_until=now+timedelta(seconds=config.operation_seconds))
        db.add(obj);u.active_attempt_id=attempt;u.state='UPLOADING'
        size,expected,key=u.size,u.sha256,obj.object_key
        claim=obj.lease_until
    try:
        with tempfile.TemporaryFile() as content:
            total=0;digest=hashlib.sha256()
            async with asyncio.timeout(config.operation_seconds):
                async for chunk in request.stream():
                    total+=len(chunk)
                    if total>size: error(422,'size_mismatch','文件长度与声明不一致')
                    digest.update(chunk);content.write(chunk)
            if total!=size or digest.hexdigest()!=expected: error(422,'checksum_mismatch','文件长度或 SHA-256 校验失败')
            # Recheck after client transfer and before starting a network write.
            with transaction(request) as (db,user):
                u=owned_upload(db,user,upload_id);o=db.get(ObjectRecord,attempt)
                ensure_live(db,u,config)
                if u.active_attempt_id!=attempt or o.state!='WRITING' or o.lease_until!=claim or o.lease_until<=db_now(db): error(409,'lease_lost','上传执行已失效')
                o.lease_until=db_now(db)+timedelta(seconds=config.operation_seconds)
                claim=o.lease_until
            content.seek(0)
            await asyncio.to_thread(store.put,key,content,size,expected)
        with transaction(request) as (db,user):
            u=owned_upload(db,user,upload_id);o=db.get(ObjectRecord,attempt);ensure_live(db,u,config)
            if u.active_attempt_id!=attempt or o.state!='WRITING' or o.lease_until!=claim or o.lease_until<=db_now(db): error(409,'lease_lost','上传执行已失效')
            o.state='STAGED';o.lease_until=None;u.state='VERIFYING'
            return upload_view(u)
    except (StorageError, SQLAlchemyError):
        # The write/commit may have succeeded. Keep its unique key and reservation;
        # completion can reconcile it after the original execution lease expires.
        raise
    except BaseException:
        fail_attempt(engine,upload_id,attempt,config,claim)
        raise


def verify_object(store,key,size,expected):
    meta=store.stat(key)
    if meta is None or meta['size']!=size: error(422,'checksum_mismatch','对象长度校验失败')
    stream=store.open(key);digest=hashlib.sha256();total=0
    try:
        while chunk:=stream.read(CHUNK):
            total+=len(chunk)
            if total>size: error(422,'checksum_mismatch','对象长度校验失败')
            digest.update(chunk)
    finally: stream.close()
    if total!=size or digest.hexdigest()!=expected: error(422,'checksum_mismatch','对象 SHA-256 校验失败')


@router.post('/uploads/{upload_id}/complete')
def complete_upload(upload_id:str,request:Request,body=Depends(parse_body(Body))):
    config=limits(request);engine=request.app.state.database
    with transaction(request) as (db,user):
        u=owned_upload(db,user,upload_id)
        if u.state=='COMPLETED': return upload_view(u)
        ensure_live(db,u,config)
        if u.state not in {'UPLOADING','VERIFYING'}: error(409,'content_required','文件尚未接收完成')
        o=db.get(ObjectRecord,u.active_attempt_id)
        now=db_now(db)
        recoverable=o.state=='WRITING' and o.lease_until is not None and o.lease_until<=now
        if o.state!='STAGED' and not recoverable: error(409,'upload_busy','对象正在处理')
        active=db.scalar(select(func.count()).select_from(ObjectRecord).where(ObjectRecord.state=='WRITING',ObjectRecord.lease_until>now))
        if active>=config.upload_concurrency: error(429,'upload_capacity','上传繁忙，请稍后重试')
        o.state='WRITING';o.lease_until=now+timedelta(seconds=config.operation_seconds)
        claim=o.lease_until
        attempt,key,size,sha=o.id,o.object_key,u.size,u.sha256
    try:
        verify_object(request.app.state.object_store,key,size,sha)
        failure=None
        with transaction(request) as (db,user):
            u=owned_upload(db,user,upload_id);o=db.get(ObjectRecord,attempt);ensure_live(db,u,config)
            if u.active_attempt_id!=attempt or o.state!='WRITING' or o.lease_until!=claim or o.lease_until<=db_now(db): error(409,'lease_lost','上传执行已失效')
            f=db.get(File,u.file_id) if u.file_id else None
            if ((f is not None and (f.deleted_at is not None or f.revision!=u.base_revision)) or
                (f is None and db.scalar(select(File.id).where(File.space_id==u.space_id,File.name_key==u.name_key)))):
                terminate(db,u,'FAILED',config);failure=AuthError(409,'revision_conflict','文件已被更新或同名文件已创建，请刷新后重新确认')
                audit(db,request,user,'file.upload_conflict','UPLOAD',u.id)
            else:
                if f is None:
                    f=File(space_id=u.space_id,name=u.name,name_key=u.name_key,revision=1,created_by=user.id);db.add(f);db.flush()
                else: f.revision+=1
                v=FileVersion(file_id=f.id,object_id=o.id,version_no=f.revision,size=u.size,sha256=u.sha256,created_by=user.id)
                db.add(v);db.flush();f.current_version_id=v.id
                u.file_id=f.id;u.version_id=v.id;u.state='COMPLETED';o.state='LIVE';o.lease_until=None;release(db,u,consume=True)
                audit(db,request,user,'file.version_publish','FILE',f.id)
                result=upload_view(u)
        if failure: raise failure
        return result
    except (StorageError, SQLAlchemyError):
        # Retry only through verification, never by rewriting this object key.
        raise
    except BaseException:
        fail_attempt(engine,upload_id,attempt,config,claim)
        raise


def authorized_file(db,user,fid):
    f=db.get(File,fid)
    if f is None: error(404,'not_found','文件不存在')
    if f.deleted_at is not None:
        space=db.get(Space,f.space_id)
        if not can_recover(db,user,f,space) or f.purged_at is not None or f.purge_after<=db_now(db):
            error(404,'not_found','文件不存在或保护期已结束')
        return f
    require_space(db,user,f.space_id)
    return f


def manages_deleted(db, user, space):
    if platform(db, user): return True
    scope = team_scope(db, space.team_id)
    return scope is not None and has_scoped_permission(db, user.id, 'team.manage_members', scope.id)


def can_recover(db,user,f,space):
    if space is None or space.kind!='TEAM': return False
    team=db.get(Team,space.team_id)
    return (team is not None and team.status=='ACTIVE' and team.deleted_at is None and
            (manages_deleted(db,user,space) or (f.deleted_by==user.id and space_allowed(db,user,space))))


def deletion_view(db, f, space):
    actor = db.get(User, f.deleted_by)
    now = db_now(db)
    return dict(id=f.id, name=f.name, current_version_id=f.current_version_id, space_name=space.name,
                deleted_by=actor.username if actor else '未知账号', deleted_at=f.deleted_at, purge_after=f.purge_after,
                remaining_seconds=max(0, int((f.purge_after-now).total_seconds())),
                can_restore=f.purged_at is None and f.purge_after > now)


@router.delete('/files/{file_id}')
def delete_file(file_id: str, request: Request):
    with transaction(request) as (db, user):
        f = db.get(File, file_id)
        if f is None: error(404, 'not_found', '文件不存在')
        space = require_space(db, user, f.space_id)
        if not can_action(db,user,space,'file.delete'):
            error(403,'forbidden','没有删除权限')
        if f.deleted_at is not None: return dict(state='DELETED', recoverable=space.kind=='TEAM' and f.purged_at is None and f.purge_after>db_now(db))
        now = db_now(db)
        f.deleted_at=now; f.deleted_by=user.id
        f.purge_after=now+timedelta(days=7) if space.kind=='TEAM' else now
        from .jobs import cancel_input
        cancel_input(db, f.id)
        # In-flight updates cannot resurrect this file after deletion.
        for u in db.scalars(select(UploadSession).where(UploadSession.file_id==f.id, UploadSession.state.not_in(TERMINAL))):
            terminate(db,u,'ABORTED',limits(request))
        if space.kind=='PERSONAL':
            from .cleanup import begin_purge
            begin_purge(db,f,now)
        audit(db,request,user,'file.delete','FILE',f.id)
        return dict(state='DELETED', recoverable=space.kind=='TEAM', purge_after=f.purge_after)


@router.get('/deleted-files')
def deleted_files(request: Request, bounds=Depends(pagination)):
    with transaction(request) as (db,user):
        visible=[]
        query=select(File,Space).join(Space,File.space_id==Space.id).join(Team,Space.team_id==Team.id).where(
            Space.kind=='TEAM',Team.status=='ACTIVE',Team.deleted_at.is_(None),File.deleted_at.is_not(None),File.purged_at.is_(None))
        for f,space in db.execute(query.order_by(File.deleted_at.desc(),File.id)):
            if can_recover(db,user,f,space): visible.append(deletion_view(db,f,space))
        limit,offset=bounds
        return dict(items=visible[offset:offset+limit],total=len(visible))


@router.post('/files/{file_id}/restore')
def restore_file(file_id: str, request: Request):
    with transaction(request) as (db,user):
        f=db.get(File,file_id); space=db.get(Space,f.space_id) if f else None
        if f is None or not can_recover(db,user,f,space):
            error(404,'not_found','删除记录不存在或无权撤回')
        if f.deleted_at is None: return dict(state='RESTORED')
        if f.purged_at is not None or f.purge_after<=db_now(db): error(409,'recovery_expired','保护期已结束，不能撤回删除')
        f.deleted_at=None; f.purge_after=None
        # The retained deleter makes successful restore retries idempotent.
        audit(db,request,user,'file.restore','FILE',f.id)
        return dict(state='RESTORED')


@router.get('/files/{file_id}/versions')
def versions(file_id:str,request:Request,bounds=Depends(pagination)):
    with transaction(request) as (db,user):
        authorized_file(db,user,file_id);limit,offset=bounds
        rows=db.scalars(select(FileVersion).where(FileVersion.file_id==file_id).order_by(FileVersion.version_no.desc()).offset(offset).limit(limit))
        return dict(items=[{k:getattr(v,k) for k in ('id','version_no','size','sha256','created_at')} for v in rows],total=db.scalar(select(func.count()).select_from(FileVersion).where(FileVersion.file_id==file_id)))


def require_download(db,user,f):
    space=db.get(Space,f.space_id)
    recycle_exception = f.deleted_at is not None and manages_deleted(db,user,space)
    if not recycle_exception and not can_action(db,user,space,'file.download'):
        error(403,'forbidden','没有下载权限')


@router.get('/files/{file_id}/content')
def current_content(file_id:str,request:Request):
    with transaction(request) as (db,user):
        f=authorized_file(db,user,file_id)
        require_download(db,user,f)
        return RedirectResponse(f'/api/v1/files/{f.id}/versions/{f.current_version_id}/content',status_code=307,headers={'Cache-Control':'private, no-store'})


def byte_range(header,size):
    if header is None: return None
    match=re.fullmatch(r'bytes=(\d*)-(\d*)',header)
    if not match or not any(match.groups()) or size==0: error(416,'invalid_range','不支持该字节范围')
    first,last=match.groups()
    if not first:
        length=int(last)
        if length==0: error(416,'invalid_range','不支持该字节范围')
        return max(0,size-length),size-1
    start=int(first);end=min(int(last),size-1) if last else size-1
    if start>=size or start>end: error(416,'invalid_range','不支持该字节范围')
    return start,end


def release_download(engine,lid):
    with Session(engine) as db,db.begin(): db.execute(delete(DownloadLease).where(DownloadLease.id==lid))


class ClosingStreamingResponse(StreamingResponse):
    """Close even when headers fail or the iterator was never entered."""
    def __init__(self,*args,finalize,deadline=None,**kwargs):
        super().__init__(*args,**kwargs);self.finalize=finalize;self.deadline=deadline

    async def __call__(self,scope,receive,send):
        import anyio
        try:
            with anyio.fail_after(None if self.deadline is None else max(0,self.deadline-time.monotonic())):
                await super().__call__(scope,receive,send)
        finally:
            # Shield teardown from the disconnect cancellation scope.
            import anyio
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self.finalize)


@router.api_route('/files/{file_id}/versions/{version_id}/content',methods=['GET','HEAD'])
def version_content(file_id:str,version_id:str,request:Request):
    config=limits(request);engine=request.app.state.database
    deadline=time.monotonic()+config.download_seconds
    with transaction(request) as (db,user):
        f=authorized_file(db,user,file_id)
        require_download(db,user,f)
        v=db.get(FileVersion,version_id)
        if v is None or v.file_id!=file_id: error(404,'not_found','文件版本不存在')
        o=db.get(ObjectRecord,v.object_id)
        if o.state!='LIVE': error(503,'object_unavailable','文件对象暂不可用')
        key,size,sha,name=o.object_key,v.size,v.sha256,f.name
        etag='"'+sha+'"';headers={'ETag':etag,'Accept-Ranges':'bytes','Content-Disposition':f"attachment; filename=download; filename*=UTF-8''{quote(name,safe='')}",'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Content-Type':'application/octet-stream'}
        requested=request.headers.get('range') if request.method=='GET' else None
        if request.headers.get('if-range') not in (None,etag): requested=None
        try: bounds=byte_range(requested,size)
        except AuthError as exc:
            exc.headers={'Content-Range':f'bytes */{size}'};raise
        start,end=bounds if bounds else (0,size-1);headers['Content-Length']=str(end-start+1)
        if bounds: headers['Content-Range']=f'bytes {start}-{end}/{size}'
        if request.method=='HEAD': return Response(headers=headers)
        now=db_now(db);db.execute(delete(DownloadLease).where(DownloadLease.expires_at<=now))
        active=db.scalar(select(func.count()).select_from(DownloadLease))
        mine=db.scalar(select(func.count()).select_from(DownloadLease).where(DownloadLease.user_id==user.id))
        if active>=config.download_concurrency or mine>=config.download_per_user: error(429,'download_capacity','下载并发已达上限，请稍后重试')
        # Keep admission occupied through bounded SDK close/teardown as well.
        lease=DownloadLease(user_id=user.id,expires_at=now+timedelta(seconds=config.download_seconds+35));db.add(lease);db.flush();lid=lease.id
        audit(db,request,user,'file.download','FILE',file_id)
    try: stream=request.app.state.object_store.open(key,start=start if bounds else None,end=end if bounds else None)
    except BaseException:
        release_download(engine,lid);raise
    def finish():
        try: stream.close()
        finally: release_download(engine,lid)
    async def chunks():
        import anyio
        remaining=end-start+1
        try:
            while remaining:
                if time.monotonic()>=deadline: raise StorageError('Download deadline exceeded')
                chunk=await anyio.to_thread.run_sync(stream.read,min(CHUNK,remaining),abandon_on_cancel=True)
                if not chunk: raise StorageError('Object content truncated')
                remaining-=len(chunk);yield chunk
        finally:
            pass  # The response owns cleanup, including an unstarted iterator.
    return ClosingStreamingResponse(chunks(),status_code=206 if bounds else 200,headers=headers,finalize=finish,deadline=deadline)
