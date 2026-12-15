"""Persistent maintenance coordination. Call guard before any business locks.

Lifecycle functions require a separately privileged database identity. This core
does not authenticate callers. No network calls or implicit schema creation occur.
SQLite supports state tests only; production locking requires MySQL/InnoDB.
"""
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, Table, UniqueConstraint, func, select

from .database import Base

metadata = Base.metadata
OPTIONS = dict(mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_0900_as_cs')
environment_controls = Table(
    "environment_controls", metadata,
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
maintenance_runs = Table(
    "maintenance_runs", metadata,
    Column("operation_id", String(64), primary_key=True),
    Column("environment_id", String(64), nullable=False),
    Column("owner", String(128), nullable=False),
    Column("maintenance_epoch", Integer, nullable=False),
    Column("status", String(32), nullable=False),
    Column("reason", String(512)), Column("evidence_ref", String(255)),
    CheckConstraint("status IN ('DRAINING','FROZEN','SUCCEEDED','RECONCILE_REQUIRED')", name='status'),
    **OPTIONS,
)
environment_executions = Table(
    "environment_executions", metadata,
    Column("execution_id", String(64), primary_key=True),
    Column("environment_id", String(64), nullable=False, index=True),
    Column("admission_epoch", Integer, nullable=False),
    Column("kind", String(32), nullable=False),
    Column("owner", String(128), nullable=False),
    Column("deadline", DateTime, nullable=False),
    Column("status", String(16), nullable=False),
    Column("evidence_ref", String(255)),
    CheckConstraint("status IN ('ACTIVE','FINISHED','RECONCILED')", name='status'),
    **OPTIONS,
)
maintenance_steps = Table(
    'maintenance_steps', metadata,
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
tables = [environment_controls, maintenance_runs, environment_executions, maintenance_steps]


class MaintenanceError(ValueError):
    """Unknown binding, blocked state or stale execution/maintenance identity."""


@contextmanager
def _transaction(engine):
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        with conn.begin():
            yield conn


def _now(conn):
    clock = func.utc_timestamp() if conn.dialect.name == "mysql" else func.current_timestamp()
    return conn.scalar(select(clock))


def _control(conn, environment_id, binding, *, exclusive=False):
    row = conn.execute(select(environment_controls).where(
        environment_controls.c.environment_id == environment_id
    ).with_for_update(read=not exclusive)).mappings().one_or_none()
    if row is None or row["binding"] != binding:
        raise MaintenanceError("Unknown environment binding")
    return row


def _set(conn, table, key, value, **values):
    conn.execute(table.update().where(table.c[key] == value).values(**values))


def register(engine, environment_id, binding):
    """Explicit provisioning only; never silently rebind an existing environment."""
    if not environment_id or not binding:
        raise MaintenanceError("Environment and binding are required")
    with _transaction(engine) as conn:
        row = conn.execute(select(environment_controls).where(
            environment_controls.c.environment_id == environment_id
        ).with_for_update()).mappings().one_or_none()
        if row:
            if row["binding"] != binding:
                raise MaintenanceError("Environment binding mismatch")
            return
        conn.execute(environment_controls.insert().values(
            environment_id=environment_id, binding=binding, state="OPEN",
            maintenance_epoch=0, admission_epoch=0))


def admit(engine, environment_id, binding, kind, owner, ttl=300):
    if not kind or not owner or ttl <= 0:
        raise MaintenanceError("Execution identity and positive TTL are required")
    with _transaction(engine) as conn:
        row = _control(conn, environment_id, binding)
        if row["state"] != "OPEN":
            raise MaintenanceError("Maintenance blocks new executions")
        token = uuid4().hex
        conn.execute(environment_executions.insert().values(
            execution_id=token, environment_id=environment_id,
            admission_epoch=row["maintenance_epoch"], kind=kind, owner=owner,
            deadline=_now(conn)+timedelta(seconds=ttl), status="ACTIVE"))
        return token


def guard(conn, environment_id, binding, execution_id=None):
    """Shared lock remains held through caller transaction commit/rollback."""
    row = _control(conn, environment_id, binding)
    if row["state"] not in ("OPEN", "DRAINING"):
        raise MaintenanceError("Maintenance blocks business transactions")
    if execution_id is None:
        if row["state"] != "OPEN":
            raise MaintenanceError("Drain requires a registered execution")
        return row
    execution = conn.execute(select(environment_executions).where(
        environment_executions.c.execution_id == execution_id
    ).with_for_update(read=True)).mappings().one_or_none()
    now = _now(conn)
    epoch = row["maintenance_epoch"] if row["state"] == "OPEN" else row["admission_epoch"]
    if (execution is None or execution["environment_id"] != environment_id
            or execution["status"] != "ACTIVE" or execution["admission_epoch"] != epoch
            or execution["deadline"] <= now
            or (row["state"] == "DRAINING" and row["drain_deadline"] <= now)):
        raise MaintenanceError("Execution expired, unregistered or fenced")
    return row


def finish(engine, environment_id, binding, execution_id, owner=None):
    with _transaction(engine) as conn:
        guard(conn, environment_id, binding, execution_id)
        execution = conn.execute(select(environment_executions).where(
            environment_executions.c.execution_id == execution_id
        ).with_for_update()).mappings().one()
        if owner is not None and execution["owner"] != owner:
            raise MaintenanceError("Execution owner mismatch")
        _set(conn, environment_executions, "execution_id", execution_id, status="FINISHED")


def begin(engine, environment_id, binding, operation_id, owner, drain_seconds=300):
    if not operation_id or not owner or drain_seconds <= 0:
        raise MaintenanceError("Maintenance identity and positive deadline are required")
    with _transaction(engine) as conn:
        row = _control(conn, environment_id, binding, exclusive=True)
        if row["state"] != "OPEN":
            raise MaintenanceError("Environment already in maintenance")
        epoch = row["maintenance_epoch"]+1
        conn.execute(maintenance_runs.insert().values(operation_id=operation_id,
            environment_id=environment_id, owner=owner, maintenance_epoch=epoch,
            status="DRAINING"))
        _set(conn, environment_controls, "environment_id", environment_id,
             state="DRAINING", operation_id=operation_id, owner=owner,
             admission_epoch=row["maintenance_epoch"], maintenance_epoch=epoch,
             drain_deadline=_now(conn)+timedelta(seconds=drain_seconds),
             owner_deadline=_now(conn)+timedelta(seconds=300))
        return epoch


def _owned(conn, environment_id, binding, operation_id, owner, epoch, *, allow_expired=False):
    row = _control(conn, environment_id, binding, exclusive=True)
    if (row["state"] == "OPEN" or row["operation_id"] != operation_id
            or row["owner"] != owner or row["maintenance_epoch"] != epoch):
        raise MaintenanceError("Maintenance ownership mismatch")
    if not allow_expired and (row['owner_deadline'] is None or row['owner_deadline'] <= _now(conn)):
        raise MaintenanceError('Maintenance owner expired; reconcile before takeover')
    return row


def heartbeat(engine, environment_id, binding, operation_id, owner, epoch, ttl=300):
    """Renew a live owner only; neither drain nor remote execution is extended."""
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        raise MaintenanceError('Owner TTL must be an integer from 1 to 3600 seconds')
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch)
        if row['state'] not in ('DRAINING', 'FROZEN'):
            raise MaintenanceError('Recovery requires reconciliation, not heartbeat')
        _set(conn, environment_controls, 'environment_id', environment_id,
             owner_deadline=_now(conn)+timedelta(seconds=ttl))


def freeze(engine, environment_id, binding, operation_id, owner, epoch):
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch)
        live = conn.scalar(select(func.count()).select_from(environment_executions).where(
            environment_executions.c.environment_id == environment_id,
            environment_executions.c.status == "ACTIVE"))
        if row["state"] != "DRAINING" or live:
            raise MaintenanceError("Drain incomplete; expired executions require reconciliation")
        _set(conn, environment_controls, "environment_id", environment_id, state="FROZEN")
        _set(conn, maintenance_runs, "operation_id", operation_id, status="FROZEN")


def complete(engine, environment_id, binding, operation_id, owner, epoch):
    """Caller must first verify maintenance steps and health; no timed reopening."""
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch)
        if row["state"] != "FROZEN":
            raise MaintenanceError("Only verified frozen maintenance can complete")
        latest = conn.execute(select(maintenance_steps).where(
            maintenance_steps.c.operation_id == operation_id
        ).order_by(maintenance_steps.c.ordinal.desc()).limit(1)).mappings().one_or_none()
        if (latest is None or latest['kind'] != 'verify' or latest['status'] != 'SUCCEEDED'
                or latest['maintenance_epoch'] != epoch):
            raise MaintenanceError('Latest step must verify this maintenance epoch')
        _set(conn, maintenance_runs, "operation_id", operation_id, status="SUCCEEDED")
        _set(conn, environment_controls, "environment_id", environment_id,
             state="OPEN", owner=None, operation_id=None, drain_deadline=None, owner_deadline=None,
             admission_epoch=epoch)


def mark_reconcile(engine, environment_id, binding, operation_id, owner, epoch, reason):
    if not reason:
        raise MaintenanceError("Reconciliation reason is required")
    with _transaction(engine) as conn:
        _owned(conn, environment_id, binding, operation_id, owner, epoch, allow_expired=True)
        _set(conn, environment_controls, "environment_id", environment_id, state="RECOVERY")
        _set(conn, maintenance_runs, "operation_id", operation_id,
             status="RECONCILE_REQUIRED", reason=reason)


def takeover(engine, environment_id, binding, operation_id, owner, epoch,
             new_owner, isolation_evidence_ref):
    """Privileged caller has verified ALL old processes isolated and results reconciled.

    A reference records that external evidence; this function cannot verify remote
    termination or OBS results. Never call based on an expired lease alone.
    """
    if not new_owner or not isolation_evidence_ref or not isolation_evidence_ref.strip():
        raise MaintenanceError("New owner and verified isolation evidence are required")
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch, allow_expired=True)
        if row["state"] != "RECOVERY":
            raise MaintenanceError("Takeover requires explicit reconciliation")
        conn.execute(environment_executions.update().where(
            environment_executions.c.environment_id == environment_id,
            environment_executions.c.status == "ACTIVE"
        ).values(status="RECONCILED", evidence_ref=isolation_evidence_ref))
        conn.execute(maintenance_steps.update().where(
            maintenance_steps.c.operation_id == operation_id,
            maintenance_steps.c.status == 'RUNNING'
        ).values(status='RECONCILED', evidence_ref=isolation_evidence_ref))
        _set(conn, environment_controls, "environment_id", environment_id,
             state="DRAINING", owner=new_owner, maintenance_epoch=epoch+1,
             owner_deadline=_now(conn)+timedelta(seconds=300))
        _set(conn, maintenance_runs, "operation_id", operation_id, owner=new_owner,
             maintenance_epoch=epoch+1, status="DRAINING", evidence_ref=isolation_evidence_ref)
        return epoch+1


def start_step(engine, environment_id, binding, operation_id, owner, epoch, kind, request_id):
    """Persist intent before external I/O. A repeated request requires inspection, not replay."""
    if kind not in {'backup', 'migrate', 'publish', 'rollback', 'verify'}:
        raise MaintenanceError('Unknown maintenance step')
    if not request_id or len(request_id) > 64:
        raise MaintenanceError('A bounded request identity is required')
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch)
        if row['state'] != 'FROZEN':
            raise MaintenanceError('Maintenance step requires frozen environment')
        steps = list(conn.execute(select(maintenance_steps).where(
            maintenance_steps.c.operation_id == operation_id
        )).mappings())
        if any(step['status'] == 'RUNNING' or step['request_id'] == request_id for step in steps):
            raise MaintenanceError('Existing step requires inspection; replay is forbidden')
        step_id = uuid4().hex
        conn.execute(maintenance_steps.insert().values(step_id=step_id,
            environment_id=environment_id, operation_id=operation_id,
            maintenance_epoch=epoch, ordinal=max((s['ordinal'] for s in steps), default=0)+1,
            kind=kind, request_id=request_id, status='RUNNING'))
        return step_id


def finish_step(engine, environment_id, binding, operation_id, owner, epoch, step_id, evidence_ref):
    """Caller verifies the actual result; a string reference is not evidence authentication."""
    if not evidence_ref or not evidence_ref.strip() or len(evidence_ref) > 255:
        raise MaintenanceError('Verified step evidence is required')
    with _transaction(engine) as conn:
        row = _owned(conn, environment_id, binding, operation_id, owner, epoch)
        step = conn.execute(select(maintenance_steps).where(
            maintenance_steps.c.step_id == step_id
        ).with_for_update()).mappings().one_or_none()
        if (row['state'] != 'FROZEN' or step is None or step['operation_id'] != operation_id
                or step['environment_id'] != environment_id or step['maintenance_epoch'] != epoch
                or step['status'] != 'RUNNING'):
            raise MaintenanceError('Step ownership or state mismatch')
        _set(conn, maintenance_steps, 'step_id', step_id, status='SUCCEEDED', evidence_ref=evidence_ref)
