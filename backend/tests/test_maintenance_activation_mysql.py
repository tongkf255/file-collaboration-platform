"""Opt-in real MySQL activation tests; external isolation/backup proof is simulated.

Run only in the disposable MySQL runner with RUN_MYSQL_MAINTENANCE=1,
MAINTENANCE_ENABLED=0, MYSQL_DATABASE=test_auth and MYSQL_USER=root (plus
MYSQL_HOST/PORT/PASSWORD_FILE). Each test owns a newly created random database;
the configured test_auth database is never migrated, cleaned or otherwise written.
These tests do not exercise the real node/OBS isolation collector.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import event, inspect, select, text

from file_platform import maintenance as m, maintenance_activation as activation
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.models import JobEnvironment


CONFIG = Path(__file__).parents[1] / 'alembic.ini'
LOCK_OWNER = text("SELECT IS_USED_LOCK('file-platform-schema-bootstrap')")


@pytest.fixture
def initial_mysql(tmp_path):
    if os.environ.get('RUN_MYSQL_MAINTENANCE') != '1':
        pytest.skip('Explicit disposable maintenance MySQL required')
    settings = DatabaseSettings.from_env()
    assert settings.database.startswith('test_')
    assert os.environ.get('MAINTENANCE_ENABLED', '0') == '0'
    # CREATE without IF NOT EXISTS: a collision must never authorize cleanup.
    database = 'test_activation_' + uuid4().hex
    admin = create_database(settings)
    engine = None
    created = False
    try:
        with admin.connect() as conn:
            conn.execute(text('CREATE DATABASE `' + database +
                              '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs'))
            created = True
            conn.commit()
        engine = create_database(replace(settings, database=database))
        config = Config(str(CONFIG))
        with engine.begin() as conn:
            assert conn.scalar(text('SELECT DATABASE()')) == database
            config.attributes['connection'] = conn
            command.upgrade(config, '0006_image_jobs')
        case = SimpleNamespace(engine=engine, directory=tmp_path,
                               env='test-' + uuid4().hex, binding=uuid4().hex * 2,
                               operation=uuid4().hex, bound=[], verified=[])
        with engine.begin() as conn:
            assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0006_image_jobs'
            assert not ({table.name for table in m.tables} & set(inspect(conn).get_table_names()))
            conn.execute(JobEnvironment.__table__.insert().values(
                id=case.env, binding=case.binding, recovery_mode=False))
        yield case
    finally:
        if engine is not None:
            engine.dispose()
        try:
            if created:
                with admin.connect() as conn:
                    conn.execute(text('DROP DATABASE `' + database + '`'))
                    conn.commit()
        finally:
            admin.dispose()


def run(case, operation=None, expected_server_uuid=None):
    operation = operation or case.operation
    if expected_server_uuid is None:
        with case.engine.connect() as observer:
            expected_server_uuid = observer.scalar(text('SELECT @@server_uuid'))

    def bind(connection_id):
        assert not case.bound
        with case.engine.connect() as observer:
            assert observer.scalar(text('SELECT CONNECTION_ID()')) != connection_id
            assert observer.scalar(LOCK_OWNER) == connection_id
        case.bound.append(connection_id)

    def simulated_external_proof():
        # Only MySQL lock observations are real; these hashes are test doubles,
        # never evidence of node isolation, backup freshness or OBS validation.
        with case.engine.connect() as observer:
            assert observer.scalar(LOCK_OWNER) == (case.bound[0] if case.bound else None)
            case.verified.append(observer.scalar(text('SELECT version_num FROM alembic_version')))
        return dict(environment_id=case.env, binding=case.binding, operation_id=operation,
                    evidence_sha256='b' * 64, backup_manifest_sha256='c' * 64,
                    source='SIMULATED_EXTERNAL_ISOLATION_AND_BACKUP')

    return activation.activate_initial(case.engine, case.env, case.binding, operation,
        'isolated-test-owner', config_path=CONFIG, journal_directory=case.directory,
        verify_external=simulated_external_proof, bind_migration_connection=bind,
        expected_server_uuid=expected_server_uuid)


def intent(case):
    return case.directory / ('initial-activation-' + case.env + '.json')


def test_mysql_locked_connection_wrong_server_refused_before_intent(initial_mysql):
    case = initial_mysql
    with patch.object(activation.command, 'upgrade') as upgrade:
        with pytest.raises(ValueError, match='different database server'):
            run(case, expected_server_uuid='wrong-server')
        upgrade.assert_not_called()
    assert not intent(case).exists()
    assert not case.bound
    with case.engine.connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0006_image_jobs'
        assert conn.scalar(LOCK_OWNER) is None


def assert_replay_blocked(case):
    retained = intent(case).read_bytes()
    with patch.object(activation.command, 'upgrade') as upgrade:
        for operation in (case.operation, uuid4().hex):
            with pytest.raises(ValueError, match='Prior activation intent'):
                run(case, operation)
        upgrade.assert_not_called()
    assert intent(case).read_bytes() == retained


def test_mysql_initial_upgrade_freezes_and_binds_real_lock_connection(initial_mysql):
    case = initial_mysql
    real_upgrade = command.upgrade

    def observed_upgrade(config, revision):
        conn = config.attributes['connection']
        assert conn.scalar(text('SELECT CONNECTION_ID()')) == case.bound[0]
        assert conn.scalar(LOCK_OWNER) == case.bound[0]
        assert revision == '0007_maintenance'
        return real_upgrade(config, revision)

    with patch.object(activation.command, 'upgrade', side_effect=observed_upgrade) as upgrade:
        assert run(case)['status'] == 'FROZEN'
        assert upgrade.call_count == 1
    assert case.verified == ['0006_image_jobs', '0006_image_jobs', '0007_maintenance']
    with case.engine.connect() as conn:
        activation._verify_schema(conn, '0007_maintenance')
        control = conn.execute(select(m.environment_controls)).mappings().one()
        assert (control['state'], control['maintenance_epoch'], control['operation_id']) == (
            'FROZEN', 1, case.operation)
        assert control['binding'] == case.binding
        assert conn.scalar(select(m.maintenance_runs.c.status)) == 'FROZEN'
        assert conn.scalar(LOCK_OWNER) is None
    assert json.loads(intent(case).read_text())['status'] == 'INTENT'
    result = case.directory / ('initial-activation-' + case.env + '-result.json')
    assert json.loads(result.read_text())['status'] == 'FROZEN'
    assert_replay_blocked(case)


def test_mysql_initial_partial_real_alembic_ddl_retains_intent(initial_mysql):
    case = initial_mysql

    def interrupt_after_create(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('CREATE TABLE ENVIRONMENT_CONTROLS'):
            raise RuntimeError('Injected interruption after MySQL committed first 0007 DDL')

    event.listen(case.engine, 'after_cursor_execute', interrupt_after_create)
    try:
        with pytest.raises(RuntimeError, match='requires reconciliation'):
            run(case)
    finally:
        event.remove(case.engine, 'after_cursor_execute', interrupt_after_create)
    with case.engine.connect() as conn:
        assert inspect(conn).has_table('environment_controls')
        assert not inspect(conn).has_table('maintenance_runs')
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0006_image_jobs'
        assert conn.execute(select(m.environment_controls)).first() is None
        assert conn.scalar(LOCK_OWNER) is None
    assert_replay_blocked(case)


def test_mysql_initial_lost_lock_after_real_upgrade_cannot_register(initial_mysql):
    case = initial_mysql
    real_upgrade = command.upgrade

    def lose_lock(config, revision):
        real_upgrade(config, revision)
        conn = config.attributes['connection']
        conn.commit()
        assert conn.scalar(text("SELECT RELEASE_LOCK('file-platform-schema-bootstrap')")) == 1
        conn.commit()

    with patch.object(activation.command, 'upgrade', side_effect=lose_lock):
        with pytest.raises(RuntimeError, match='requires reconciliation'):
            run(case)
    with case.engine.connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
        assert conn.execute(select(m.environment_controls)).first() is None
        assert conn.scalar(LOCK_OWNER) is None
    assert_replay_blocked(case)


@pytest.mark.parametrize('stage', ['before', 'after'])
def test_mysql_initial_real_default_drift_is_rejected(initial_mysql, stage):
    case = initial_mysql
    drift = text('ALTER TABLE job_environments ALTER COLUMN recovery_mode SET DEFAULT 1')
    real_upgrade = command.upgrade

    def drift_after_upgrade(config, revision):
        real_upgrade(config, revision)
        config.attributes['connection'].execute(drift)

    if stage == 'before':
        with case.engine.begin() as conn:
            conn.execute(drift)
        with patch.object(activation.command, 'upgrade') as upgrade:
            with pytest.raises(ValueError, match='schema differs'):
                run(case)
            upgrade.assert_not_called()
        assert not intent(case).exists()
    else:
        with patch.object(activation.command, 'upgrade', side_effect=drift_after_upgrade):
            with pytest.raises(RuntimeError, match='requires reconciliation'):
                run(case)
        with case.engine.connect() as conn:
            assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
            assert conn.execute(select(m.environment_controls)).first() is None
        assert_replay_blocked(case)
    with case.engine.connect() as conn:
        assert conn.scalar(LOCK_OWNER) is None
