from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, event, select, text, MetaData, DefaultClause, Column, Integer, String
from alembic.migration import MigrationContext
from sqlalchemy.exc import SQLAlchemyError

from file_platform import maintenance as m, maintenance_migration as migration, operations
from file_platform.maintenance_gate import install_guard


CONFIG = Path(__file__).parents[1] / 'alembic.ini'


@pytest.fixture
def frozen(request):
    engine = create_engine('sqlite://')
    @event.listens_for(engine, 'connect')
    def sqlite_functions(conn, _):
        conn.create_function('CHAR_LENGTH', 1, len)
    schema = m.metadata
    if getattr(request, 'param', None) == 'default-drift':
        schema = MetaData()
        for table in m.metadata.sorted_tables:
            table.to_metadata(schema)
        schema.tables['users'].c.status.server_default = DefaultClause('DISABLED')
    schema.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)'))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0007_maintenance')"))
    m.register(engine, 'test', 'binding')
    epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    install_guard(engine, 'test', 'binding')
    yield engine, 'test', 'binding', 'op', 'owner', epoch
    engine.dispose()


def snapshot(engine):
    with m._transaction(engine) as conn:
        return (conn.scalar(select(m.environment_controls.c.state)),
                conn.scalar(select(m.maintenance_steps.c.status)))


@contextmanager
def fake_lock(engine, *, coordinated):
    assert coordinated is True
    assert snapshot(engine) == ('FROZEN', 'RUNNING')  # intent committed first
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        try:
            yield conn
        finally:
            conn.rollback()


def run(frozen, request='migration-1'):
    return migration.run_migration_step(*frozen, migration_engine=frozen[0],
        request_id=request, config_path=CONFIG)


def test_verified_schema_finishes_only_after_lock_release_and_never_replays(frozen):
    events = []
    @contextmanager
    def lock(*args, **kwargs):
        with fake_lock(*args, **kwargs) as conn:
            yield conn
        events.append('released')
    original = m.finish_step
    def finish(*args):
        assert events == ['released']
        return original(*args)
    with patch.object(migration, 'maintenance_connection', lock), \
            patch.object(migration, 'assert_schema_lock'), \
            patch.object(migration.command, 'upgrade') as upgrade, \
            patch.object(m, 'finish_step', side_effect=finish):
        result = run(frozen)
        assert result['revision'] == '0007_maintenance'
        assert snapshot(frozen[0]) == ('FROZEN', 'SUCCEEDED')
        with pytest.raises(m.MaintenanceError, match='replay'):
            run(frozen)
        assert upgrade.call_count == 1


@pytest.mark.parametrize('duration, succeeds', [(600, True), (901, False)])
def test_migration_phase_lease_is_bounded(frozen, monkeypatch, duration, succeeds):
    from datetime import timedelta
    with m._transaction(frozen[0]) as conn: now = [m._now(conn)]
    monkeypatch.setattr(m, '_now', lambda conn: now[0])
    def upgrade(*args): now[0] += timedelta(seconds=duration)
    with patch.object(migration, 'maintenance_connection', fake_lock), \
            patch.object(migration, 'assert_schema_lock'), \
            patch.object(migration.command, 'upgrade', side_effect=upgrade):
        if succeeds:
            assert run(frozen)['status'] == 'SUCCEEDED'
        else:
            with pytest.raises(RuntimeError): run(frozen)
            assert snapshot(frozen[0]) == ('RECOVERY', 'RUNNING')


@pytest.mark.parametrize('failure', ['partial-ddl', 'wrong-revision', 'schema-drift',
                                     'lost-lock', 'release', 'disconnect'])
def test_uncertain_migration_retains_intent_and_enters_recovery(frozen, failure):
    def upgrade(config, revision):
        conn = config.attributes['connection']
        if failure in {'partial-ddl', 'schema-drift'}:
            conn.execute(text('CREATE TABLE unexpected_partial (id INTEGER)'))
            conn.commit()  # model MySQL committed DDL
        if failure == 'partial-ddl':
            raise RuntimeError('DDL interrupted after a committed statement')
        if failure == 'wrong-revision':
            conn.execute(text("UPDATE alembic_version SET version_num='0006_image_jobs'"))
        if failure == 'disconnect':
            raise ConnectionError('connection outcome unknown')
    @contextmanager
    def lock(*args, **kwargs):
        with fake_lock(*args, **kwargs) as conn:
            yield conn
        if failure == 'release':
            raise operations.MaintenanceError('release not confirmed')
    with patch.object(migration, 'maintenance_connection', lock), \
            patch.object(migration.command, 'upgrade', side_effect=upgrade), \
            patch.object(migration, 'assert_schema_lock',
                side_effect=[None, operations.MaintenanceError('lost')] if failure == 'lost-lock' else None):
        with pytest.raises(RuntimeError, match='do not replay or downgrade'):
            run(frozen)
        assert snapshot(frozen[0]) == ('RECOVERY', 'RUNNING')
        with pytest.raises(m.MaintenanceError):
            run(frozen, 'different-request')
    if failure in {'partial-ddl', 'schema-drift'}:
        with m._transaction(frozen[0]) as conn:
            assert conn.scalar(text("SELECT COUNT(*) FROM sqlite_master WHERE name='unexpected_partial'")) == 1


@pytest.mark.parametrize('phase', ['before-ddl', 'after-ddl'])
def test_takeover_cannot_issue_or_complete_old_migration(frozen, phase):
    def takeover():
        m.mark_reconcile(*frozen, 'old executor isolated')
        m.takeover(*frozen, 'new-owner', 'verified isolation')
    @contextmanager
    def lock(*args, **kwargs):
        with fake_lock(*args, **kwargs) as conn:
            if phase == 'before-ddl':
                takeover()
            yield conn
    with patch.object(migration, 'maintenance_connection', lock), \
            patch.object(migration, 'assert_schema_lock'), \
            patch.object(migration.command, 'upgrade', side_effect=lambda *_: takeover()) as upgrade:
        with pytest.raises(RuntimeError):
            run(frozen)
        assert upgrade.call_count == (0 if phase == 'before-ddl' else 1)
        assert snapshot(frozen[0]) == ('DRAINING', 'RECONCILED')


@pytest.mark.parametrize('revision', ['0006_image_jobs', 'unknown-revision'])
def test_bootstrap_and_unrelated_revisions_do_not_run_ddl(frozen, revision):
    with m._transaction(frozen[0]) as conn:
        conn.execute(text('UPDATE alembic_version SET version_num=:revision'), {'revision': revision})
    with patch.object(migration, 'maintenance_connection', fake_lock), \
            patch.object(migration, 'assert_schema_lock'), \
            patch.object(migration.command, 'upgrade') as upgrade:
        with pytest.raises(RuntimeError):
            run(frozen)
        upgrade.assert_not_called()
        assert snapshot(frozen[0]) == ('RECOVERY', 'RUNNING')


def test_first_activation_without_coordination_tables_never_runs_migration():
    engine = create_engine('sqlite://')
    try:
        with patch.object(migration, 'maintenance_connection') as lock, \
                patch.object(migration.command, 'upgrade') as upgrade:
            with pytest.raises(SQLAlchemyError):
                run((engine, 'test', 'binding', 'op', 'owner', 1))
            lock.assert_not_called()
            upgrade.assert_not_called()
        with engine.connect() as conn:
            assert conn.scalar(text('SELECT COUNT(*) FROM sqlite_master')) == 0
    finally:
        engine.dispose()


def test_old_epoch_cannot_record_intent_or_acquire_schema_lock(frozen):
    with patch.object(migration, 'maintenance_connection') as lock:
        with pytest.raises(m.MaintenanceError):
            run((*frozen[:-1], frozen[-1] + 1))
        lock.assert_not_called()
    assert snapshot(frozen[0]) == ('FROZEN', None)


@pytest.mark.parametrize('frozen', ['default-drift'], indirect=True)
def test_changed_server_default_cannot_finish_migration(frozen):
    with patch.object(migration, 'maintenance_connection', fake_lock), \
            patch.object(migration, 'assert_schema_lock'), \
            patch.object(migration.command, 'upgrade'):
        with pytest.raises(RuntimeError, match='do not replay'):
            run(frozen)
    assert snapshot(frozen[0]) == ('RECOVERY', 'RUNNING')


@pytest.mark.parametrize('column_type,expected,reflected,different', [
    (Integer(), '1', "'1'", False),
    (Integer(), '0', "'0'", False),
    (String(16), 'ACTIVE', "'ACTIVE'", False),
    (String(16), 'ACTIVE', "'DISABLED'", True),
    (String(16), 'ACTIVE', "'active'", True),
])
def test_mysql_default_normalization_preserves_real_default_drift(
        column_type, expected, reflected, different):
    context = MigrationContext.configure(dialect_name='mysql',
        opts={'compare_server_default': True})
    actual_column = Column('value', column_type)
    expected_column = Column('value', column_type, server_default=expected)
    assert context.impl.compare_server_default(
        actual_column, expected_column, expected, reflected) is different


def test_lock_contention_keeps_committed_intent_for_recovery(frozen):
    with patch.object(migration, 'maintenance_connection',
            side_effect=operations.MaintenanceError('Another migration is running')), \
            patch.object(migration.command, 'upgrade') as upgrade:
        with pytest.raises(RuntimeError):
            run(frozen)
        upgrade.assert_not_called()
    assert snapshot(frozen[0]) == ('RECOVERY', 'RUNNING')


def mock_mysql():
    engine = MagicMock()
    engine.dialect.name = 'mysql'
    engine._fp_maintenance = ('test', 'binding')
    conn = engine.connect.return_value.__enter__.return_value
    conn.execution_options.return_value = conn
    conn.in_transaction.return_value = False
    return engine, conn


@pytest.mark.parametrize('results', [[1, 0, 1], [1, 1, 0], [1, 1, None]])
def test_schema_mutex_rejects_lost_ownership_and_unknown_release(results):
    engine, conn = mock_mysql()
    conn.scalar.side_effect = results
    with pytest.raises(operations.MaintenanceError):
        with operations.maintenance_connection(engine, coordinated=True):
            pass
    conn.execution_options.assert_called_once_with(fp_maintenance_control=True)


def test_bare_migration_rejects_enabled_gate_without_connecting():
    engine, conn = mock_mysql()
    with pytest.raises(operations.MaintenanceError, match='coordinated'):
        operations.migrate(engine, CONFIG)
    engine.connect.assert_not_called()


def test_bare_migration_rejects_registered_environment_even_without_gate(frozen):
    @contextmanager
    def lock(engine):
        with engine.connect().execution_options(fp_maintenance_control=True) as conn:
            yield conn
    with patch.object(operations, 'maintenance_connection', lock), \
            patch.object(operations.command, 'upgrade') as upgrade:
        with pytest.raises(operations.MaintenanceError, match='Registered'):
            operations.migrate(frozen[0], CONFIG)
        upgrade.assert_not_called()
