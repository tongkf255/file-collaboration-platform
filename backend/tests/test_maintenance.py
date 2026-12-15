"""SQLite verifies state rules only; shared/exclusive locking needs MySQL."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, func, select, update

from file_platform import maintenance as m


@pytest.fixture
def engine():
    engine = create_engine("sqlite://")
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, "test", "isolated")
    yield engine
    engine.dispose()


def test_binding_and_open_admission(engine):
    token = m.admit(engine, "test", "isolated", "request", "process")
    with engine.begin() as conn:
        assert m.guard(conn, "test", "isolated", token)["state"] == "OPEN"
        for env, binding in [("missing", "isolated"), ("test", "wrong")]:
            with pytest.raises(m.MaintenanceError):
                m.guard(conn, env, binding)
    with pytest.raises(m.MaintenanceError):
        m.register(engine, "test", "wrong")
    m.finish(engine, "test", "isolated", token)
    with engine.begin() as conn, pytest.raises(m.MaintenanceError):
        m.guard(conn, "test", "isolated", token)


def test_drain_freeze_complete_and_stale_token(engine):
    token = m.admit(engine, "test", "isolated", "worker", "process")
    epoch = m.begin(engine, "test", "isolated", "op", "owner")
    with pytest.raises(m.MaintenanceError):
        m.admit(engine, "test", "isolated", "request", "process")
    with engine.begin() as conn:
        assert m.guard(conn, "test", "isolated", token)["state"] == "DRAINING"
        with pytest.raises(m.MaintenanceError):
            m.guard(conn, "test", "isolated")
    with pytest.raises(m.MaintenanceError):
        m.freeze(engine, "test", "isolated", "op", "owner", epoch)
    m.finish(engine, "test", "isolated", token)
    m.freeze(engine, "test", "isolated", "op", "owner", epoch)
    with engine.begin() as conn, pytest.raises(m.MaintenanceError):
        m.guard(conn, "test", "isolated")
    for operation, owner, number in [("wrong", "owner", epoch), ("op", "wrong", epoch), ("op", "owner", epoch-1)]:
        with pytest.raises(m.MaintenanceError):
            m.complete(engine, "test", "isolated", operation, owner, number)
    step = m.start_step(engine, "test", "isolated", "op", "owner", epoch, "verify", "verify")
    m.finish_step(engine, "test", "isolated", "op", "owner", epoch, step, "verified-health")
    m.complete(engine, "test", "isolated", "op", "owner", epoch)
    with engine.begin() as conn:
        assert m.guard(conn, "test", "isolated")["state"] == "OPEN"
        with pytest.raises(m.MaintenanceError):
            m.guard(conn, "test", "isolated", token)


def test_expired_execution_never_auto_releases(engine):
    token = m.admit(engine, "test", "isolated", "cleaner", "process")
    epoch = m.begin(engine, "test", "isolated", "op", "owner")
    with engine.begin() as conn:
        conn.execute(update(m.environment_executions).values(deadline=datetime.now(UTC).replace(tzinfo=None)-timedelta(seconds=10)))
    with engine.begin() as conn, pytest.raises(m.MaintenanceError):
        m.guard(conn, "test", "isolated", token)
    with pytest.raises(m.MaintenanceError):
        m.finish(engine, "test", "isolated", token)
    with pytest.raises(m.MaintenanceError):
        m.freeze(engine, "test", "isolated", "op", "owner", epoch)
    m.mark_reconcile(engine, "test", "isolated", "op", "owner", epoch, "lost process")
    with pytest.raises(m.MaintenanceError):
        m.takeover(engine, "test", "isolated", "op", "owner", epoch, "new-owner", "")
    next_epoch = m.takeover(engine, "test", "isolated", "op", "owner", epoch, "new-owner", "verified-isolation-001")
    assert next_epoch > epoch
    with pytest.raises(m.MaintenanceError):
        m.freeze(engine, "test", "isolated", "op", "owner", epoch)
    m.freeze(engine, "test", "isolated", "op", "new-owner", next_epoch)
    step = m.start_step(engine, "test", "isolated", "op", "new-owner", next_epoch, "verify", "verify")
    m.finish_step(engine, "test", "isolated", "op", "new-owner", next_epoch, step, "verified-health")
    m.complete(engine, "test", "isolated", "op", "new-owner", next_epoch)
    with engine.connect() as conn:
        record = conn.execute(select(m.environment_executions)).mappings().one()
        assert record["status"] == "RECONCILED"
        assert record["evidence_ref"] == "verified-isolation-001"


def test_drain_deadline_and_no_premature_completion(engine):
    token = m.admit(engine, "test", "isolated", "request", "process")
    epoch = m.begin(engine, "test", "isolated", "op", "owner")
    with pytest.raises(m.MaintenanceError):
        m.complete(engine, "test", "isolated", "op", "owner", epoch)
    with pytest.raises(m.MaintenanceError):
        m.begin(engine, "test", "isolated", "another", "owner")
    with engine.begin() as conn:
        conn.execute(update(m.environment_controls).values(drain_deadline=datetime.now(UTC).replace(tzinfo=None)-timedelta(seconds=10)))
        with pytest.raises(m.MaintenanceError):
            m.guard(conn, "test", "isolated", token)


def test_cross_environment_and_owner_token_rejected(engine):
    m.register(engine, "other", "isolated")
    token = m.admit(engine, "test", "isolated", "request", "process")
    with engine.begin() as conn, pytest.raises(m.MaintenanceError):
        m.guard(conn, "other", "isolated", token)
    with pytest.raises(m.MaintenanceError):
        m.finish(engine, "test", "isolated", token, owner="wrong")
    m.finish(engine, "test", "isolated", token, owner="process")


@pytest.mark.parametrize("method", ["freeze", "complete", "mark_reconcile", "takeover"])
@pytest.mark.parametrize("bad", ["binding", "operation", "owner", "epoch"])
def test_all_maintenance_mutations_reject_wrong_identity(engine, method, bad):
    epoch = m.begin(engine, "test", "isolated", "op", "owner")
    args = [engine, "test", "isolated", "op", "owner", epoch]
    index = {"binding": 2, "operation": 3, "owner": 4, "epoch": 5}[bad]
    args[index] = -1 if bad == "epoch" else "wrong"
    if method == "mark_reconcile":
        args.append("lost process")
    if method == "takeover":
        m.mark_reconcile(engine, "test", "isolated", "op", "owner", epoch, "lost")
        args.extend(["new", "evidence"])
    with pytest.raises(m.MaintenanceError):
        getattr(m, method)(*args)


def test_frozen_state_persists_across_connections(engine):
    epoch = m.begin(engine, "test", "isolated", "op", "owner")
    m.freeze(engine, "test", "isolated", "op", "owner", epoch)
    m.register(engine, "test", "isolated")
    with engine.begin() as conn:
        with pytest.raises(m.MaintenanceError):
            m.guard(conn, "test", "isolated")
        assert conn.scalar(select(m.environment_controls.c.state)) == "FROZEN"


def test_additive_migration_matches_metadata_and_refuses_downgrade():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import event
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.autogenerate import compare_metadata
    from file_platform import models
    engine = create_engine('sqlite://')
    @event.listens_for(engine, 'connect')
    def functions(conn, _): conn.create_function('CHAR_LENGTH', 1, len)
    names = {table.name for table in m.tables}
    m.metadata.create_all(engine, tables=[t for t in m.metadata.sorted_tables if t.name not in names])
    path = Path(__file__).parents[1] / 'migrations/versions/0007_maintenance.py'
    spec = importlib.util.spec_from_file_location('migration0007', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == '0006_image_jobs'
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn, opts={'target_metadata': m.metadata})
        with Operations.context(ctx): migration.upgrade()
        differences = compare_metadata(ctx, m.metadata)
        differences = [d for d in differences if not (d[0] == 'add_fk' and d[1].name == 'fk_files_current_version')]
        assert differences == []
        assert conn.scalar(select(func.count()).select_from(m.environment_controls)) == 0
    with pytest.raises(RuntimeError): migration.downgrade()
    engine.dispose()


def test_maintenance_step_rejects_unknown_and_concurrent_operations(engine):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    with pytest.raises(m.MaintenanceError):
        m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'backup', 'request-1')
    m.freeze(engine, 'test', 'isolated', 'op', 'owner', epoch)
    with pytest.raises(m.MaintenanceError):
        m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'arbitrary-shell', 'request-1')
    step = m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'backup', 'request-1')
    with pytest.raises(m.MaintenanceError):
        m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'migrate', 'request-2')
    with pytest.raises(m.MaintenanceError):
        m.complete(engine, 'test', 'isolated', 'op', 'owner', epoch)
    m.finish_step(engine, 'test', 'isolated', 'op', 'owner', epoch, step, 'backup-evidence')
    with pytest.raises(m.MaintenanceError):
        m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'backup', 'request-1')
    with pytest.raises(m.MaintenanceError):
        m.complete(engine, 'test', 'isolated', 'op', 'owner', epoch)
    verified = m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'verify', 'request-3')
    m.finish_step(engine, 'test', 'isolated', 'op', 'owner', epoch, verified, 'health-evidence')
    m.complete(engine, 'test', 'isolated', 'op', 'owner', epoch)


def test_late_step_result_cannot_complete_after_takeover(engine):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    m.freeze(engine, 'test', 'isolated', 'op', 'owner', epoch)
    step = m.start_step(engine, 'test', 'isolated', 'op', 'owner', epoch, 'publish', 'request-1')
    m.mark_reconcile(engine, 'test', 'isolated', 'op', 'owner', epoch, 'executor lost')
    newer = m.takeover(engine, 'test', 'isolated', 'op', 'owner', epoch, 'new', 'verified isolation')
    m.freeze(engine, 'test', 'isolated', 'op', 'new', newer)
    with pytest.raises(m.MaintenanceError):
        m.finish_step(engine, 'test', 'isolated', 'op', 'owner', epoch, step, 'late success')
    with pytest.raises(m.MaintenanceError):
        m.finish_step(engine, 'test', 'isolated', 'op', 'new', newer, step, 'relabel old result')
