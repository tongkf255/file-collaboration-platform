"""Durable image jobs, attempts, outbox and explicit environment binding."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0006_image_jobs'
down_revision = '0005_file_deletion'
branch_labels = None
depends_on = None
OPTIONS = dict(mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_0900_as_cs')
TIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql')


def ref(name, target, length=36, **kwargs):
    return sa.Column(name, sa.String(length), sa.ForeignKey(target, ondelete='RESTRICT'), **kwargs)


def upgrade():
    op.create_table('job_environments',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('binding', sa.String(64), nullable=False),
        sa.Column('recovery_mode', sa.Boolean(), nullable=False), **OPTIONS)
    op.create_table('image_jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        ref('environment_id', 'job_environments.id', 64, nullable=False),
        sa.Column('task_schema_version', sa.Integer(), nullable=False),
        ref('space_id', 'spaces.id', nullable=False),
        ref('input_version_id', 'file_versions.id', nullable=False),
        ref('created_by', 'users.id', nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('idempotency_key', sa.String(128), nullable=False),
        sa.Column('request_hash', sa.String(64), nullable=False),
        sa.Column('reserved_bytes', sa.BigInteger(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('generation', sa.Integer(), nullable=False),
        sa.Column('generation_attempts', sa.Integer(), nullable=False),
        sa.Column('recovery_checked_at', TIME, nullable=False),
        sa.Column('active_attempt_id', sa.String(36)),
        ref('result_file_id', 'files.id'),
        sa.Column('error_code', sa.String(64)),
        sa.Column('available_at', TIME, nullable=False),
        sa.Column('created_at', TIME, nullable=False),
        sa.Column('finished_at', TIME),
        sa.UniqueConstraint('created_by', 'idempotency_key', name='uq_job_user_key'),
        sa.CheckConstraint("state IN ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')", name='state'),
        sa.CheckConstraint("kind IN ('THUMBNAIL','COMPRESS')", name='kind'),
        sa.CheckConstraint('reserved_bytes >= 0 AND attempts BETWEEN 0 AND 9 AND generation BETWEEN 0 AND 2 AND generation_attempts BETWEEN 0 AND 3', name='values'), **OPTIONS)
    op.create_index('ix_jobs_recovery', 'image_jobs', ['environment_id', 'state', 'available_at'])
    op.create_table('job_attempts',
        sa.Column('id', sa.String(36), primary_key=True),
        ref('job_id', 'image_jobs.id', nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        ref('object_id', 'object_records.id', nullable=False, unique=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('heartbeat_at', TIME, nullable=False),
        sa.Column('lease_until', TIME, nullable=False),
        sa.Column('protect_until', TIME, nullable=False),
        sa.UniqueConstraint('job_id', 'ordinal', name='uq_job_attempt'),
        sa.CheckConstraint("state IN ('RUNNING','ABANDONED','SUCCEEDED')", name='state'),
        sa.CheckConstraint('ordinal BETWEEN 1 AND 9', name='ordinal'), **OPTIONS)
    op.create_table('job_outbox',
        ref('job_id', 'image_jobs.id', primary_key=True),
        sa.Column('available_at', TIME, nullable=False),
        sa.Column('published_at', TIME),
        sa.Column('claim_id', sa.String(36)),
        sa.Column('claim_until', TIME),
        sa.Column('deliveries', sa.Integer(), nullable=False), **OPTIONS)
    op.create_index('ix_job_outbox_due', 'job_outbox', ['available_at'])
    op.create_table('worker_heartbeats',
        sa.Column('id', sa.String(64), primary_key=True),
        ref('environment_id', 'job_environments.id', 64, nullable=False),
        sa.Column('task_schema_version', sa.Integer(), nullable=False),
        sa.Column('expires_at', TIME, nullable=False), **OPTIONS)


def downgrade():
    raise RuntimeError('Image job history cannot safely be removed by a schema downgrade')
