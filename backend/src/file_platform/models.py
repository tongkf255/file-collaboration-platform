"""Identity schema. File-level ACLs are implemented in a later migration."""
from datetime import datetime, timezone
import re
import uuid
from sqlalchemy import (String, Integer, Boolean, DateTime, ForeignKey, ForeignKeyConstraint,
                        UniqueConstraint, CheckConstraint, Index)
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import Mapped, mapped_column, validates
from .database import Base

TIME = DateTime().with_variant(DATETIME(fsp=6), "mysql")
OPTIONS = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4",
           "mysql_collate": "utf8mb4_0900_as_cs"}


def new_id():
    return str(uuid.uuid4())


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_username(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,63}", value):
        raise ValueError("Username must contain 3-64 ASCII letters, digits, dots, underscores or hyphens")
    return value.lower()


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE','DISABLED')", name="status"),
                     CheckConstraint("auth_version >= 1", name="auth_version"), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(64))
    username_key: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", server_default="ACTIVE")
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    auth_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    deleted_at: Mapped[datetime | None] = mapped_column(TIME)

    @validates("username")
    def validate_username(self, key, value):
        self.username_key = normalize_username(value)
        return value


class SessionRecord(Base):
    __tablename__ = "sessions"
    __table_args__ = (CheckConstraint("auth_version >= 1", name="auth_version"),
                     CheckConstraint("expires_at > created_at AND last_seen_at >= created_at", name="times"),
                     Index("ix_sessions_user_expiry", "user_id", "expires_at"), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    auth_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TIME)
    last_seen_at: Mapped[datetime] = mapped_column(TIME)
    expires_at: Mapped[datetime] = mapped_column(TIME)
    revoked_at: Mapped[datetime | None] = mapped_column(TIME)


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE','ARCHIVED')", name="status"), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", server_default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    deleted_at: Mapped[datetime | None] = mapped_column(TIME)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE','REMOVED')", name="status"), OPTIONS)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", server_default="ACTIVE")
    joined_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class AuthorizationScope(Base):
    __tablename__ = "authorization_scopes"
    __table_args__ = (
        UniqueConstraint("id", "scope_type", name="uq_scopes_id_type"),
        CheckConstraint("(scope_type = 'TEAM' AND team_id IS NOT NULL AND environment_key IS NULL AND platform_key IS NULL) OR (scope_type = 'ENVIRONMENT' AND team_id IS NULL AND environment_key IS NOT NULL AND CHAR_LENGTH(environment_key) > 0 AND platform_key IS NULL) OR (scope_type = 'PLATFORM' AND team_id IS NULL AND environment_key IS NULL AND platform_key IS NOT NULL AND platform_key = 'platform')", name="shape"),
        OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    scope_type: Mapped[str] = mapped_column(String(16))
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"), unique=True)
    environment_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    platform_key: Mapped[str | None] = mapped_column(String(16), unique=True)


class Role(Base):
    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("id", "scope_type", name="uq_roles_id_type"),
                     CheckConstraint("scope_type IN ('TEAM','ENVIRONMENT','PLATFORM')", name="scope_type"), OPTIONS)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(128))


class Permission(Base):
    __tablename__ = "permissions"
    __table_args__ = OPTIONS
    key: Mapped[str] = mapped_column(String(64), primary_key=True)


class RolePermission(Base):
    __tablename__ = "role_permissions"
    __table_args__ = OPTIONS
    role_id: Mapped[str] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"), primary_key=True)
    permission_key: Mapped[str] = mapped_column(ForeignKey("permissions.key", ondelete="RESTRICT"), primary_key=True)


class RoleBinding(Base):
    __tablename__ = "role_bindings"
    __table_args__ = (
        ForeignKeyConstraint(["scope_id", "scope_type"], ["authorization_scopes.id", "authorization_scopes.scope_type"], ondelete="RESTRICT", name="fk_bindings_scope_type"),
        ForeignKeyConstraint(["role_id", "scope_type"], ["roles.id", "roles.scope_type"], ondelete="RESTRICT", name="fk_bindings_role_type"), OPTIONS)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True)
    role_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(16))
    granted_by: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class Space(Base):
    __tablename__ = "spaces"
    __table_args__ = (
        CheckConstraint("(kind = 'PERSONAL' AND owner_user_id IS NOT NULL AND team_id IS NULL) OR (kind = 'TEAM' AND owner_user_id IS NULL AND team_id IS NOT NULL)", name="shape"),
        CheckConstraint("revision >= 1", name="revision"), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    owner_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"), unique=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_created_at", "created_at"), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(36))
    outcome: Mapped[str] = mapped_column(String(16), default="SUCCESS")
    request_id: Mapped[str] = mapped_column(String(36))

# M2: root-level files, immutable object attempts, and durable resource accounting.
from sqlalchemy import BigInteger


class SpaceQuota(Base):
    __tablename__ = 'space_quotas'
    __table_args__ = (CheckConstraint('limit_bytes >= 0 AND used_bytes >= 0 AND reserved_bytes >= 0 AND used_bytes + reserved_bytes <= limit_bytes', name='capacity'), OPTIONS)
    space_id: Mapped[str] = mapped_column(ForeignKey('spaces.id', ondelete='RESTRICT'), primary_key=True)
    limit_bytes: Mapped[int] = mapped_column(BigInteger)
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, default=0)


class File(Base):
    __tablename__ = 'files'
    __table_args__ = (UniqueConstraint('space_id', 'name_key', name='uq_files_space_name'), ForeignKeyConstraint(['current_version_id','id'], ['file_versions.id','file_versions.file_id'], name='fk_files_current_version', use_alter=True, ondelete='RESTRICT'), CheckConstraint('revision >= 1', name='revision'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    space_id: Mapped[str] = mapped_column(ForeignKey('spaces.id', ondelete='RESTRICT'))
    name: Mapped[str] = mapped_column(String(255))
    name_key: Mapped[str | None] = mapped_column(String(255))
    deleted_at: Mapped[datetime | None] = mapped_column(TIME)
    deleted_by: Mapped[str | None] = mapped_column(ForeignKey('users.id', ondelete='RESTRICT'))
    purge_after: Mapped[datetime | None] = mapped_column(TIME)
    purged_at: Mapped[datetime | None] = mapped_column(TIME)
    # Publication installs this pointer after inserting the immutable version.
    current_version_id: Mapped[str | None] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='RESTRICT'))
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class UploadSession(Base):
    __tablename__ = 'upload_sessions'
    __table_args__ = (UniqueConstraint('user_id', 'idempotency_key', name='uq_upload_user_key'),
        CheckConstraint("state IN ('CREATED','UPLOADING','VERIFYING','COMPLETED','ABORTED','EXPIRED','FAILED')", name='state'),
        CheckConstraint('size >= 0', name='size'), Index('ix_upload_expiry', 'state', 'expires_at'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    space_id: Mapped[str] = mapped_column(ForeignKey('spaces.id', ondelete='RESTRICT'))
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='RESTRICT'))
    file_id: Mapped[str | None] = mapped_column(ForeignKey('files.id', ondelete='RESTRICT'))
    base_revision: Mapped[int | None] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(255))
    name_key: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default='CREATED')
    active_attempt_id: Mapped[str | None] = mapped_column(String(36))
    version_id: Mapped[str | None] = mapped_column(String(36))
    expires_at: Mapped[datetime] = mapped_column(TIME)
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class QuotaReservation(Base):
    __tablename__ = 'quota_reservations'
    __table_args__ = (CheckConstraint("state IN ('RESERVED','CONSUMED','RELEASED')", name='state'), CheckConstraint('bytes >= 0',name='bytes'), OPTIONS)
    upload_id: Mapped[str] = mapped_column(ForeignKey('upload_sessions.id', ondelete='RESTRICT'), primary_key=True)
    space_id: Mapped[str] = mapped_column(ForeignKey('space_quotas.space_id', ondelete='RESTRICT'))
    bytes: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), default='RESERVED')


class ObjectRecord(Base):
    __tablename__ = 'object_records'
    __table_args__ = (CheckConstraint("state IN ('WRITING','STAGED','LIVE','GARBAGE','DELETING','DELETED','QUARANTINED')",name='state'), Index('ix_object_cleanup','state','delete_after'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    upload_id: Mapped[str | None] = mapped_column(ForeignKey('upload_sessions.id',ondelete='RESTRICT'))
    object_key: Mapped[str] = mapped_column(String(512), unique=True)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    lease_until: Mapped[datetime | None] = mapped_column(TIME)
    delete_after: Mapped[datetime | None] = mapped_column(TIME)
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class FileVersion(Base):
    __tablename__ = 'file_versions'
    __table_args__ = (UniqueConstraint('id','file_id',name='uq_version_file'), UniqueConstraint('file_id','version_no',name='uq_version_number'), CheckConstraint('version_no >= 1 AND size >= 0',name='values'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    file_id: Mapped[str] = mapped_column(ForeignKey('files.id',ondelete='RESTRICT'))
    object_id: Mapped[str] = mapped_column(ForeignKey('object_records.id',ondelete='RESTRICT'), unique=True)
    version_no: Mapped[int] = mapped_column(Integer)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(ForeignKey('users.id',ondelete='RESTRICT'))
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class DownloadLease(Base):
    __tablename__ = 'download_leases'
    __table_args__ = (Index('ix_download_expiry','expires_at'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id',ondelete='RESTRICT'))
    expires_at: Mapped[datetime] = mapped_column(TIME)


class CleanupCursor(Base):
    __tablename__ = 'cleanup_cursors'
    __table_args__ = OPTIONS
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    marker: Mapped[str | None] = mapped_column(String(512))


class CleanupEvent(Base):
    __tablename__ = 'cleanup_events'
    __table_args__ = OPTIONS
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    object_id: Mapped[str | None] = mapped_column(ForeignKey('object_records.id',ondelete='RESTRICT'))
    action: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)


class JobEnvironment(Base):
    __tablename__ = 'job_environments'
    __table_args__ = OPTIONS
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    binding: Mapped[str] = mapped_column(String(64))
    recovery_mode: Mapped[bool] = mapped_column(Boolean, default=True)


class ImageJob(Base):
    __tablename__ = 'image_jobs'
    __table_args__ = (
        UniqueConstraint('created_by', 'idempotency_key', name='uq_job_user_key'),
        CheckConstraint("state IN ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')", name='state'),
        CheckConstraint("kind IN ('THUMBNAIL','COMPRESS')", name='kind'),
        CheckConstraint('reserved_bytes >= 0 AND attempts BETWEEN 0 AND 9 AND generation BETWEEN 0 AND 2 AND generation_attempts BETWEEN 0 AND 3', name='values'),
        Index('ix_jobs_recovery', 'environment_id', 'state', 'available_at'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    environment_id: Mapped[str] = mapped_column(ForeignKey('job_environments.id', ondelete='RESTRICT'))
    task_schema_version: Mapped[int] = mapped_column(Integer, default=1)
    space_id: Mapped[str] = mapped_column(ForeignKey('spaces.id', ondelete='RESTRICT'))
    input_version_id: Mapped[str] = mapped_column(ForeignKey('file_versions.id', ondelete='RESTRICT'))
    created_by: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='RESTRICT'))
    kind: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), default='QUEUED')
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    generation_attempts: Mapped[int] = mapped_column(Integer, default=0)
    recovery_checked_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    active_attempt_id: Mapped[str | None] = mapped_column(String(36))
    result_file_id: Mapped[str | None] = mapped_column(ForeignKey('files.id', ondelete='RESTRICT'))
    error_code: Mapped[str | None] = mapped_column(String(64))
    available_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(TIME, default=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(TIME)


class JobAttempt(Base):
    __tablename__ = 'job_attempts'
    __table_args__ = (UniqueConstraint('job_id', 'ordinal', name='uq_job_attempt'),
        CheckConstraint("state IN ('RUNNING','ABANDONED','SUCCEEDED')", name='state'),
        CheckConstraint('ordinal BETWEEN 1 AND 9', name='ordinal'), OPTIONS)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(ForeignKey('image_jobs.id', ondelete='RESTRICT'))
    ordinal: Mapped[int] = mapped_column(Integer)
    object_id: Mapped[str] = mapped_column(ForeignKey('object_records.id', ondelete='RESTRICT'), unique=True)
    state: Mapped[str] = mapped_column(String(16))
    heartbeat_at: Mapped[datetime] = mapped_column(TIME)
    lease_until: Mapped[datetime] = mapped_column(TIME)
    protect_until: Mapped[datetime] = mapped_column(TIME)


class JobOutbox(Base):
    __tablename__ = 'job_outbox'
    __table_args__ = (Index('ix_job_outbox_due', 'available_at'), OPTIONS)
    job_id: Mapped[str] = mapped_column(ForeignKey('image_jobs.id', ondelete='RESTRICT'), primary_key=True)
    available_at: Mapped[datetime] = mapped_column(TIME)
    published_at: Mapped[datetime | None] = mapped_column(TIME)
    claim_id: Mapped[str | None] = mapped_column(String(36))
    claim_until: Mapped[datetime | None] = mapped_column(TIME)
    deliveries: Mapped[int] = mapped_column(Integer, default=0)


class WorkerHeartbeat(Base):
    __tablename__ = 'worker_heartbeats'
    __table_args__ = OPTIONS
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey('job_environments.id', ondelete='RESTRICT'))
    task_schema_version: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(TIME)
