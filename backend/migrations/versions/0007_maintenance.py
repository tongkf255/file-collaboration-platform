"""Persistent maintenance coordination; additive only, never registers an environment."""
from alembic import op
from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, UniqueConstraint

revision = '0007_maintenance'
down_revision = '0006_image_jobs'
branch_labels = None
depends_on = None
OPTIONS = dict(mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_0900_as_cs')


def upgrade():
    op.create_table(
        "environment_controls",
        Column("environment_id", String(64), primary_key=True),
        Column("binding", String(64), nullable=False),
        Column("state", String(16), nullable=False),
        Column("maintenance_epoch", Integer, nullable=False),
        Column("admission_epoch", Integer, nullable=False),
        Column("operation_id", String(64)), Column("owner", String(128)),
        Column("drain_deadline", DateTime),
        Column("owner_deadline", DateTime),
        CheckConstraint("state IN ('OPEN','DRAINING','FROZEN','RECOVERY')", name='state'),
        CheckConstraint('maintenance_epoch >= 0 AND admission_epoch >= 0', name='epochs'),
        **OPTIONS,
    )
    op.create_table(
        "maintenance_runs",
        Column("operation_id", String(64), primary_key=True),
        Column("environment_id", String(64), nullable=False),
        Column("owner", String(128), nullable=False),
        Column("maintenance_epoch", Integer, nullable=False),
        Column("status", String(32), nullable=False),
        Column("reason", String(512)), Column("evidence_ref", String(255)),
        CheckConstraint("status IN ('DRAINING','FROZEN','SUCCEEDED','RECONCILE_REQUIRED')", name='status'),
        **OPTIONS,
    )
    op.create_table(
        "environment_executions",
        Column("execution_id", String(64), primary_key=True),
        Column("environment_id", String(64), nullable=False),
        Column("admission_epoch", Integer, nullable=False),
        Column("kind", String(32), nullable=False),
        Column("owner", String(128), nullable=False),
        Column("deadline", DateTime, nullable=False),
        Column("status", String(16), nullable=False),
        Column("evidence_ref", String(255)),
        CheckConstraint("status IN ('ACTIVE','FINISHED','RECONCILED')", name='status'),
        **OPTIONS,
    )
    op.create_table(
        'maintenance_steps',
        Column('step_id', String(64), primary_key=True),
        Column('environment_id', String(64), nullable=False),
        Column('operation_id', String(64), nullable=False),
        Column('maintenance_epoch', Integer, nullable=False),
        Column('ordinal', Integer, nullable=False),
        Column('kind', String(16), nullable=False),
        Column('request_id', String(64), nullable=False),
        Column('status', String(16), nullable=False),
        Column('evidence_ref', String(255)),
        UniqueConstraint('operation_id', 'request_id', name='uq_maintenance_step_request'),
        UniqueConstraint('operation_id', 'ordinal', name='uq_maintenance_step_order'),
        CheckConstraint("status IN ('RUNNING','SUCCEEDED','RECONCILED')", name='status'),
        **OPTIONS,
    )
    op.create_index('ix_environment_executions_environment_id', 'environment_executions', ['environment_id'])


def downgrade():
    raise RuntimeError('Maintenance fencing history requires an explicitly reviewed recovery; automatic downgrade is forbidden')
