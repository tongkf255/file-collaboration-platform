"""Durable image jobs. Database fencing is authoritative; broker delivery is not."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
import os
import re
from typing import Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from .config import FileSettings, ConfigurationError, required
from .models import (AuthorizationScope, ImageJob, JobAttempt, JobOutbox, JobEnvironment,
    WorkerHeartbeat, File, FileVersion, ObjectRecord, Space, SpaceQuota, User, AuditEvent, new_id)
from .m1 import Body, parse_body, pagination, space_allowed, audit
from .m2 import db_now, transaction as request_transaction, require_space, can_write, can_action, quota, error

router = APIRouter(prefix='/api/v1', tags=['image-jobs'])
ACTIVE = ('QUEUED', 'RUNNING')
OUTPUT_PREFIX = 'm3/jobs/'
ERRORS = {
    'invalid_image': '不是支持的静态图片，或图片损坏、尺寸超过上限',
    'output_too_large': '处理结果超过预留容量',
    'access_changed': '输入已删除，或任务发起人失去了访问权限',
    'worker_lost': '处理进程中断，已达到自动重试上限',
    'storage_unavailable': '文件存储暂不可用，已达到自动重试上限',
    'unsupported_schema': '任务格式不受支持，请联系管理员',
    'delivery_failed': '任务长时间未被领取，请联系管理员',
    'processing_failed': '图片处理失败',
    'temporary_storage_full': '待清理的处理结果已达到暂存上限，请等待清理后重试',
}


@dataclass(frozen=True)
class JobSettings:
    environment_id: str
    binding: str
    lease_seconds: int = 60
    protect_seconds: int = 300
    max_input_bytes: int = 20 * 1024 * 1024

    @classmethod
    def from_env(cls):
        enabled = os.environ.get('JOBS_ENABLED', '0')
        if enabled == '0': return None
        if enabled != '1': raise ConfigurationError('Invalid JOBS_ENABLED')
        env = required('JOBS_ENVIRONMENT_ID')
        binding = required('JOBS_ENVIRONMENT_BINDING')
        if not re.fullmatch(r'[a-z0-9-]{1,64}', env) or not re.fullmatch(r'[a-f0-9]{64}', binding):
            raise ConfigurationError('Invalid job environment identity')
        if binding != environment_binding():
            raise ConfigurationError('Actual resource configuration does not match environment binding')
        return cls(env, binding)


RESOURCE_FIELDS = ('JOBS_ENVIRONMENT_ID','MYSQL_HOST','MYSQL_PORT','MYSQL_DATABASE',
    'JOBS_REDIS_HOST','OBS_ENDPOINT','OBS_BUCKET','JOBS_CLUSTER_ID','POD_NAMESPACE')


def resource_binding(config):
    """Hash the same non-secret resource fields without accessing process environment."""
    values = {}
    for name in RESOURCE_FIELDS:
        value = config.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ConfigurationError(f'Missing configuration: {name}')
        values[name] = value
    values.update(source_prefix='m2/objects/',result_prefix=OUTPUT_PREFIX,queue=values['JOBS_ENVIRONMENT_ID']+'.images.v1')
    return hashlib.sha256(json.dumps(values,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def environment_binding():
    return resource_binding({name: required(name) for name in RESOURCE_FIELDS})


@contextmanager
def transaction(engine):
    with Session(engine, expire_on_commit=False) as db, db.begin():
        scope = db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform').with_for_update())
        if scope is None:
            raise ConfigurationError('Platform serialization scope is missing')
        yield db


def check_environment(db, config):
    if config is None:
        raise ConfigurationError('Image jobs are disabled')
    env = db.get(JobEnvironment, config.environment_id)
    if env is None or env.binding != config.binding or env.recovery_mode:
        raise ConfigurationError('Job environment is unbound or in recovery mode')


def permitted(db, job):
    user = db.get(User, job.created_by)
    version = db.get(FileVersion, job.input_version_id)
    file = db.get(File, version.file_id) if version else None
    space = db.get(Space, job.space_id)
    obj = db.get(ObjectRecord, version.object_id) if version else None
    return bool(user and user.status == 'ACTIVE' and user.deleted_at is None
        and file and file.deleted_at is None and file.space_id == job.space_id
        and obj and obj.state == 'LIVE' and space and space_allowed(db, user, space)
        and can_write(db, user, space) and can_action(db, user, space, 'file.download'))


def record(db, job, action):
    db.add(AuditEvent(actor_id=job.created_by, action=action, target_type='image_job',
                      target_id=job.id, request_id=new_id()))


def reserve(db, job, files):
    amount = (2 if job.kind == 'THUMBNAIL' else 10) * 1024 * 1024
    q = quota(db, job.space_id, files)
    if q.used_bytes + q.reserved_bytes + amount > q.limit_bytes:
        error(409, 'quota_exceeded', '空间剩余容量不足以保存处理结果')
    q.reserved_bytes += amount
    job.reserved_bytes = amount


def finish(db, job, state, code=None):
    if job.state not in ACTIVE:
        return
    q = db.get(SpaceQuota, job.space_id)
    q.reserved_bytes -= job.reserved_bytes
    job.reserved_bytes = 0
    job.state, job.error_code, job.finished_at = state, code, db_now(db)
    abandon(db, job)
    record(db, job, 'job.' + state.lower())


def abandon(db, job):
    attempt = db.get(JobAttempt, job.active_attempt_id) if job.active_attempt_id else None
    if attempt and attempt.state == 'RUNNING':
        attempt.state = 'ABANDONED'
        obj = db.get(ObjectRecord, attempt.object_id)
        obj.state = 'GARBAGE'
        obj.delete_after = attempt.protect_until
    job.active_attempt_id = None


def enqueue(db, job):
    outbox = db.get(JobOutbox, job.id)
    if outbox is None:
        outbox = JobOutbox(job_id=job.id, deliveries=0)
        db.add(outbox)
    outbox.available_at = job.available_at
    outbox.published_at = outbox.claim_id = outbox.claim_until = None


def fail_attempt(db, job, code, transient=True):
    abandon(db, job)
    if transient and job.generation_attempts < 3:
        job.state = 'QUEUED'
        job.error_code = code
        job.available_at = db_now(db) + timedelta(seconds=10 * 2 ** (job.generation_attempts - 1))
        enqueue(db, job)
    else:
        finish(db, job, 'FAILED', code)


def input_protected(db, object_id):
    """Creation protects queued input; expired/cancelled processes get a bounded grace."""
    now = db_now(db)
    query = select(ImageJob.id).join(FileVersion, ImageJob.input_version_id == FileVersion.id).where(FileVersion.object_id == object_id)
    if db.scalar(query.where(ImageJob.state.in_(ACTIVE)).limit(1)):
        return True
    return bool(db.scalar(query.join(JobAttempt, JobAttempt.job_id == ImageJob.id)
                          .where(JobAttempt.protect_until > now).limit(1)))


def cancel_input(db, file_id):
    for job in db.scalars(select(ImageJob).join(FileVersion, ImageJob.input_version_id == FileVersion.id)
                         .where(FileVersion.file_id == file_id, ImageJob.state.in_(ACTIVE))):
        finish(db, job, 'CANCELLED', 'access_changed')


def view(db, job, user):
    version = db.get(FileVersion, job.input_version_id)
    file = db.get(File, version.file_id)
    creator = db.get(User, job.created_by)
    result_version = db.scalar(select(FileVersion.id).join(JobAttempt, JobAttempt.object_id == FileVersion.object_id)
        .where(JobAttempt.job_id == job.id, JobAttempt.state == 'SUCCEEDED')) if job.result_file_id else None
    return dict(id=job.id, kind=job.kind, state=job.state, input_name=file.name,
        input_version_id=version.id, input_version_no=version.version_no,
        created_by=creator.username, created_at=job.created_at, finished_at=job.finished_at,
        result_file_id=job.result_file_id, result_version_id=result_version, attempts=job.attempts,
        error_code=job.error_code, error_message=ERRORS.get(job.error_code),
        can_cancel=job.created_by == user.id and job.state in ACTIVE,
        can_retry=job.created_by == user.id and job.state in ('FAILED','CANCELLED')
            and job.generation < 2 and permitted(db, job))


class CreateJob(Body):
    version_id: str
    kind: Literal['THUMBNAIL', 'COMPRESS']


@router.post('/spaces/{space_id}/jobs', status_code=201)
def create_job(space_id: str, request: Request, body=Depends(parse_body(CreateJob))):
    config = getattr(request.app.state, 'jobs', None)
    key = request.headers.get('Idempotency-Key', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', key):
        error(422, 'idempotency_key_required', '请提供有效的幂等键')
    digest = hashlib.sha256(json.dumps([space_id, body.model_dump()], sort_keys=True).encode()).hexdigest()
    with request_transaction(request) as (db, user):
        check_environment(db, config)
        require_space(db, user, space_id, write=True)
        old = db.scalar(select(ImageJob).where(ImageJob.created_by == user.id, ImageJob.idempotency_key == key))
        if old:
            if old.request_hash != digest:
                error(409, 'idempotency_conflict', '同一请求标识不能用于不同任务')
            return view(db, old, user)
        version = db.get(FileVersion, body.version_id)
        file = db.get(File, version.file_id) if version else None
        if not file or file.space_id != space_id or file.deleted_at is not None:
            error(404, 'not_found', '文件版本不存在')
        if version.size > config.max_input_bytes:
            error(413, 'image_too_large', '图片处理仅支持不超过 20 MiB 的文件')
        if db.scalar(select(func.count()).select_from(ImageJob).where(ImageJob.created_by == user.id, ImageJob.state.in_(ACTIVE))) >= 4:
            error(429, 'too_many_jobs', '最多同时提交四个图片处理任务')
        job = ImageJob(environment_id=config.environment_id, space_id=space_id, input_version_id=version.id,
            created_by=user.id, kind=body.kind, state='QUEUED', idempotency_key=key, request_hash=digest,
            available_at=db_now(db), recovery_checked_at=db_now(db))
        if not permitted(db, job):
            error(409, 'input_unavailable', '输入版本不可用')
        reserve(db, job, request.app.state.files)
        db.add(job); db.flush()
        enqueue(db, job)
        audit(db, request, user, 'job.create', 'image_job', job.id)
        return view(db, job, user)


@router.get('/spaces/{space_id}/jobs')
def list_jobs(space_id: str, request: Request, bounds=Depends(pagination)):
    with request_transaction(request) as (db, user):
        check_environment(db, getattr(request.app.state, 'jobs', None))
        require_space(db, user, space_id)
        limit, offset = bounds
        query = select(ImageJob).where(ImageJob.space_id == space_id)
        return dict(items=[view(db, j, user) for j in db.scalars(query.order_by(ImageJob.created_at.desc(), ImageJob.id).limit(limit).offset(offset))],
            total=db.scalar(select(func.count()).select_from(ImageJob).where(ImageJob.space_id == space_id)))


def owned(db, user, jid):
    job = db.get(ImageJob, jid)
    if job is None or job.created_by != user.id:
        error(404, 'not_found', '任务不存在')
    require_space(db, user, job.space_id)
    return job


@router.post('/jobs/{job_id}/cancel')
def cancel(job_id: str, request: Request):
    with request_transaction(request) as (db, user):
        check_environment(db, getattr(request.app.state, 'jobs', None))
        job = owned(db, user, job_id)
        finish(db, job, 'CANCELLED')
        return view(db, job, user)


@router.post('/jobs/{job_id}/retry')
def retry(job_id: str, request: Request):
    with request_transaction(request) as (db, user):
        check_environment(db, getattr(request.app.state, 'jobs', None))
        job = owned(db, user, job_id)
        if job.state not in ('FAILED', 'CANCELLED') or job.generation >= 2:
            error(409, 'retry_unavailable', '该任务不能再次重试')
        if job.task_schema_version != 1 or not permitted(db, job):
            error(409, 'input_unavailable', '输入或权限已变化，不能重试')
        if job.environment_id != request.app.state.jobs.environment_id:
            error(409, 'environment_changed', '旧环境任务仅作为历史保留，请重新创建任务')
        if db.scalar(select(func.count()).select_from(ImageJob).where(ImageJob.created_by == user.id, ImageJob.state.in_(ACTIVE))) >= 4:
            error(429, 'too_many_jobs', '最多同时提交四个图片处理任务')
        reserve(db, job, request.app.state.files)
        job.generation += 1
        job.generation_attempts = 0
        job.state, job.error_code, job.finished_at = 'QUEUED', None, None
        job.available_at = db_now(db)
        enqueue(db, job)
        db.get(JobOutbox, job.id).deliveries = 0
        audit(db, request, user, 'job.retry', 'image_job', job.id)
        return view(db, job, user)


def claim(engine, config, job_id):
    with transaction(engine) as db:
        check_environment(db, config)
        job = db.get(ImageJob, job_id)
        now = db_now(db)
        if not job or job.environment_id != config.environment_id or job.state != 'QUEUED' or job.available_at > now:
            return None
        if job.task_schema_version != 1:
            finish(db, job, 'FAILED', 'unsupported_schema'); return None
        if not permitted(db, job):
            finish(db, job, 'CANCELLED', 'access_changed'); return None
        staged=select(func.coalesce(func.sum(ObjectRecord.size),0)).select_from(ObjectRecord).join(
            JobAttempt,JobAttempt.object_id==ObjectRecord.id).join(ImageJob,ImageJob.id==JobAttempt.job_id).where(
            ObjectRecord.state.not_in(('LIVE','DELETED')))
        for scope in (ImageJob.space_id==job.space_id,ImageJob.created_by==job.created_by):
            if db.scalar(staged.where(scope))+job.reserved_bytes>100*1024*1024:
                finish(db,job,'FAILED','temporary_storage_full');return None
        aid, oid = new_id(), new_id()
        key = f'{OUTPUT_PREFIX}{job.id}/attempt/{aid}/result.jpg'
        lease = now + timedelta(seconds=config.lease_seconds)
        protection = now + timedelta(seconds=config.protect_seconds)
        obj = ObjectRecord(id=oid, object_key=key, size=job.reserved_bytes, state='WRITING', lease_until=protection)
        db.add(obj); db.flush()
        job.attempts += 1
        job.generation_attempts += 1
        attempt = JobAttempt(id=aid, job_id=job.id, ordinal=job.attempts, object_id=oid,
            state='RUNNING', heartbeat_at=now, lease_until=lease, protect_until=protection)
        db.add(attempt)
        job.state, job.active_attempt_id, job.error_code = 'RUNNING', aid, None
        version = db.get(FileVersion, job.input_version_id)
        source = db.get(ObjectRecord, version.object_id)
        record(db, job, 'job.started')
        return dict(job_id=job.id, attempt_id=aid, input_key=source.object_key, input_size=version.size,
            input_sha256=version.sha256, output_key=key, output_limit=job.reserved_bytes, kind=job.kind)


def active(db, config, jid, aid):
    check_environment(db, config)
    job, attempt = db.get(ImageJob, jid), db.get(JobAttempt, aid)
    if (not job or job.environment_id != config.environment_id or job.task_schema_version != 1
        or job.state != 'RUNNING' or job.active_attempt_id != aid or not attempt
        or attempt.job_id != jid or attempt.state != 'RUNNING' or attempt.lease_until <= db_now(db)):
        return None
    return job, attempt


def heartbeat(engine, config, jid, aid):
    with transaction(engine) as db:
        pair = active(db, config, jid, aid)
        if pair is None: return False
        job, attempt = pair
        if not permitted(db, job):
            finish(db, job, 'CANCELLED', 'access_changed'); return False
        now = db_now(db)
        attempt.heartbeat_at = now
        attempt.lease_until = now + timedelta(seconds=config.lease_seconds)
        attempt.protect_until = now + timedelta(seconds=config.protect_seconds)
        db.get(ObjectRecord, attempt.object_id).lease_until = attempt.protect_until
        return True


def publish(engine, config, jid, aid, size, sha256):
    """Caller must read back and hash storage before calling; stale attempts cannot publish."""
    with transaction(engine) as db:
        pair = active(db, config, jid, aid)
        if pair is None: return False
        job, attempt = pair
        if not permitted(db, job):
            finish(db, job, 'CANCELLED', 'access_changed'); return False
        if size <= 0 or size > job.reserved_bytes or not re.fullmatch('[a-f0-9]{64}', sha256):
            fail_attempt(db, job, 'output_too_large', False); return False
        obj = db.get(ObjectRecord, attempt.object_id)
        if obj.state != 'WRITING': return False
        name = ('缩略图' if job.kind == 'THUMBNAIL' else '压缩图片') + '-' + job.id + '.jpg'
        stem, suffix = name[:-4], 1
        while db.scalar(select(File.id).where(File.space_id == job.space_id, File.name_key == name.casefold())):
            name = f'{stem}-{suffix}.jpg'
            suffix += 1
        file = File(space_id=job.space_id, name=name, name_key=name.casefold(), created_by=job.created_by)
        db.add(file); db.flush()
        version = FileVersion(file_id=file.id, object_id=obj.id, version_no=1, size=size, sha256=sha256, created_by=job.created_by)
        db.add(version); db.flush()
        file.current_version_id = version.id
        obj.state, obj.size, obj.sha256, obj.lease_until = 'LIVE', size, sha256, None
        q = db.get(SpaceQuota, job.space_id)
        q.reserved_bytes -= job.reserved_bytes
        q.used_bytes += size
        job.reserved_bytes = 0
        job.state, job.result_file_id, job.finished_at = 'SUCCEEDED', file.id, db_now(db)
        attempt.state = 'SUCCEEDED'
        job.active_attempt_id = None
        record(db, job, 'job.succeeded')
        return True


def failure(engine, config, jid, aid, code, transient=True):
    with transaction(engine) as db:
        pair = active(db, config, jid, aid)
        if pair: fail_attempt(db, pair[0], code, transient)


def recover(engine, config, *, queue_empty=False, batch=100):
    if not 1 <= batch <= 1000: raise ValueError('Invalid recovery batch size')
    with transaction(engine) as db:
        check_environment(db, config)
        now = db_now(db)
        worker_live = db.scalar(select(WorkerHeartbeat.id).where(WorkerHeartbeat.environment_id == config.environment_id,
            WorkerHeartbeat.task_schema_version == 1, WorkerHeartbeat.expires_at > now).limit(1))
        jobs = db.scalars(select(ImageJob).where(ImageJob.environment_id == config.environment_id,
            ImageJob.state.in_(ACTIVE)).order_by(ImageJob.recovery_checked_at, ImageJob.id).limit(batch))
        for job in jobs:
            job.recovery_checked_at = now
            if job.task_schema_version != 1:
                finish(db, job, 'FAILED', 'unsupported_schema'); continue
            if not permitted(db, job):
                finish(db, job, 'CANCELLED', 'access_changed'); continue
            if job.state == 'RUNNING':
                attempt = db.get(JobAttempt, job.active_attempt_id)
                if attempt is None or attempt.lease_until <= now:
                    fail_attempt(db, job, 'worker_lost')
            else:
                outbox = db.get(JobOutbox, job.id)
                if outbox is None:
                    enqueue(db, job)
                elif outbox.published_at and outbox.published_at <= now - timedelta(seconds=120) and queue_empty and worker_live:
                    if outbox.deliveries >= 10:
                        finish(db, job, 'FAILED', 'delivery_failed')
                    else:
                        enqueue(db, job)


def dispatch(engine, config, send, *, batch=100):
    """Claim before sending, commit sent marker after; crashes may deliver twice."""
    if not 1 <= batch <= 1000: raise ValueError('Invalid dispatch batch size')
    with transaction(engine) as db:
        check_environment(db, config)
        now = db_now(db)
        ids = list(db.scalars(select(JobOutbox.job_id).join(ImageJob).where(
            ImageJob.environment_id == config.environment_id, ImageJob.state == 'QUEUED',
            ImageJob.task_schema_version == 1, JobOutbox.published_at.is_(None),
            (JobOutbox.claim_until.is_(None) | (JobOutbox.claim_until <= now)),
            JobOutbox.available_at <= now).order_by(JobOutbox.available_at).limit(batch)))
    sent = 0
    for jid in ids:
        with transaction(engine) as db:
            check_environment(db, config)
            outbox, job, now = db.get(JobOutbox, jid), db.get(ImageJob, jid), db_now(db)
            if (outbox.published_at or job.state != 'QUEUED' or job.task_schema_version != 1
                or outbox.available_at > now or job.environment_id != config.environment_id
                or (outbox.claim_until and outbox.claim_until > now)): continue
            token = new_id()
            outbox.claim_id, outbox.claim_until = token, now + timedelta(seconds=30)
        try:
            send(jid)
        except Exception:
            # Lease expiry retries the same outbox; no payload/credential error is logged.
            if getattr(engine, '_fp_maintenance', None) is not None:
                raise
            continue
        with transaction(engine) as db:
            check_environment(db, config)
            outbox = db.get(JobOutbox, jid)
            if outbox.claim_id == token:
                outbox.published_at = db_now(db)
                outbox.deliveries += 1
                outbox.claim_id = outbox.claim_until = None
                sent += 1
    return sent


def record_worker_heartbeat(engine, config, worker_id):
    with transaction(engine) as db:
        check_environment(db, config)
        row = db.get(WorkerHeartbeat, worker_id)
        if row is None:
            row = WorkerHeartbeat(id=worker_id, environment_id=config.environment_id, task_schema_version=1)
            db.add(row)
        if row.environment_id != config.environment_id:
            raise ConfigurationError('Worker belongs to a different environment')
        row.expires_at = db_now(db) + timedelta(seconds=config.lease_seconds)
