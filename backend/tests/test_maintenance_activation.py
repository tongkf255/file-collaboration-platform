from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, inspect, select, text

from file_platform import maintenance as m, maintenance_activation as activation
from file_platform.models import JobEnvironment


CONFIG = Path(__file__).parents[1] / 'alembic.ini'
BINDING = 'a' * 64


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine('sqlite://')
    @event.listens_for(engine, 'connect')
    def sqlite_functions(conn, _):
        conn.create_function('CHAR_LENGTH', 1, len)
        conn.create_function('CONNECTION_ID', 0, lambda: 123)
    m.metadata.create_all(engine, tables=[t for t in m.metadata.sorted_tables if t not in m.tables])
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)'))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0006_image_jobs')"))
        conn.execute(JobEnvironment.__table__.insert().values(id='test-env', binding=BINDING, recovery_mode=False))
    yield engine, tmp_path
    engine.dispose()


@contextmanager
def lock(engine, *, coordinated):
    assert coordinated is True
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        yield conn


def proof():
    return dict(environment_id='test-env', binding=BINDING, operation_id='op',
                evidence_sha256='b' * 64, backup_manifest_sha256='c' * 64)


def upgrade(config, revision):
    assert revision == '0007_maintenance'
    conn = config.attributes['connection']
    m.metadata.create_all(conn, tables=m.tables)
    conn.execute(text("UPDATE alembic_version SET version_num='0007_maintenance'"))


def run(legacy, verifier=proof):
    engine, directory = legacy
    return activation.activate_initial(engine, 'test-env', BINDING, 'op', 'owner',
        config_path=CONFIG, journal_directory=directory, verify_external=verifier)


def test_first_enable_runs_only_0007_and_registers_frozen_atomically(legacy):
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation, 'assert_schema_lock'), \
            patch.object(activation.command, 'upgrade', side_effect=upgrade) as ddl:
        result = run(legacy)
        assert result['status'] == 'FROZEN'
        with legacy[0].connect() as conn:
            assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
            assert conn.scalar(select(m.maintenance_runs.c.status)) == 'FROZEN'
            assert conn.scalar(select(m.environment_controls.c.maintenance_epoch)) == 1
        with pytest.raises(ValueError, match='Prior activation intent'):
            run(legacy)
        assert ddl.call_count == 1


def test_actual_connection_is_bound_before_in_lock_verification(legacy):
    events = []
    def verifier():
        events.append('verify')
        return proof()
    def bind(connection_id):
        assert connection_id == 123
        events.append('bind')
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation, 'assert_schema_lock'), \
            patch.object(activation.command, 'upgrade', side_effect=upgrade):
        activation.activate_initial(legacy[0], 'test-env', BINDING, 'op', 'owner',
            config_path=CONFIG, journal_directory=legacy[1], verify_external=verifier,
            bind_migration_connection=bind)
    assert events == ['verify', 'bind', 'verify', 'verify']


@pytest.mark.parametrize('state', ['partial', 'complete'])
def test_existing_ddl_is_classified_and_never_replayed(legacy, state):
    with legacy[0].begin() as conn:
        if state == 'partial':
            m.environment_controls.create(conn)
        else:
            m.metadata.create_all(conn, tables=m.tables)
            conn.execute(text("UPDATE alembic_version SET version_num='0007_maintenance'"))
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation.command, 'upgrade') as ddl:
        with pytest.raises(ValueError, match='Initial activation refused'):
            run(legacy)
        ddl.assert_not_called()


def test_partial_ddl_failure_retains_intent_and_table_without_retry(legacy):
    def partial(config, revision):
        conn = config.attributes['connection']
        m.environment_controls.create(conn)
        conn.commit()
        raise RuntimeError('interrupted')
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation, 'assert_schema_lock'), \
            patch.object(activation.command, 'upgrade', side_effect=partial) as ddl:
        with pytest.raises(RuntimeError, match='requires reconciliation'):
            run(legacy)
        with legacy[0].connect() as conn:
            assert inspect(conn).has_table('environment_controls')
            assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0006_image_jobs'
        assert (legacy[1] / 'initial-activation-test-env.json').is_file()
        with pytest.raises(ValueError, match='Prior activation intent'):
            run(legacy)
        assert ddl.call_count == 1


def test_late_isolation_failure_leaves_new_schema_unregistered_and_blocked(legacy):
    calls = 0
    def verifier():
        nonlocal calls
        calls += 1
        if calls == 3: raise ValueError('node restarted')
        return proof()
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation, 'assert_schema_lock'), \
            patch.object(activation.command, 'upgrade', side_effect=upgrade):
        with pytest.raises(RuntimeError): run(legacy, verifier)
    with legacy[0].connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
        assert conn.execute(select(m.environment_controls)).first() is None


def test_bad_binding_and_schema_drift_rejected_before_intent(legacy):
    with legacy[0].begin() as conn:
        conn.execute(JobEnvironment.__table__.update().values(binding='wrong'))
    with patch.object(activation, 'maintenance_connection', lock), \
            patch.object(activation.command, 'upgrade') as ddl:
        with pytest.raises(ValueError, match='binding'): run(legacy)
        ddl.assert_not_called()
    assert list(legacy[1].iterdir()) == []


@pytest.mark.parametrize('failure', ['lock-release', 'result-save'])
def test_finalization_failure_requires_recovery_and_never_reports_success(legacy, failure):
    @contextmanager
    def failing_lock(engine, *, coordinated):
        with lock(engine, coordinated=coordinated) as conn:
            yield conn
        if failure == 'lock-release':
            raise RuntimeError('Schema lock release was not confirmed')

    save = activation._save
    def failing_save(path, record):
        if failure == 'result-save' and path.name.endswith('-result.json'):
            raise OSError('Result could not be persisted')
        return save(path, record)

    with patch.object(activation, 'maintenance_connection', failing_lock), \
            patch.object(activation, 'assert_schema_lock'), \
            patch.object(activation, '_save', side_effect=failing_save), \
            patch.object(activation.command, 'upgrade', side_effect=upgrade) as ddl:
        with pytest.raises(RuntimeError, match='requires reconciliation'):
            run(legacy)
        with pytest.raises(ValueError, match='Prior activation intent'):
            run(legacy)
        assert ddl.call_count == 1
    with legacy[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert conn.scalar(select(m.maintenance_runs.c.status)) == 'RECONCILE_REQUIRED'
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
    assert (legacy[1] / 'initial-activation-test-env.json').exists()
    assert not (legacy[1] / 'initial-activation-test-env-result.json').exists()
    with pytest.raises(m.MaintenanceError):
        m.start_step(legacy[0], 'test-env', BINDING, 'op', 'owner', 1, 'publish', 'next')
