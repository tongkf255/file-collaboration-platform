"""Real locks/DDL only in an explicitly enabled, already migrated test database."""
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, inspect, select, text

from file_platform import maintenance as m, maintenance_migration as migration
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.maintenance_gate import install_guard


@pytest.fixture
def frozen_mysql():
    if os.environ.get('RUN_MYSQL_MAINTENANCE') != '1':
        pytest.skip('Explicit disposable maintenance MySQL required')
    settings = DatabaseSettings.from_env()
    assert settings.database.startswith('test_')
    assert os.environ.get('MAINTENANCE_ENABLED', '0') == '0'
    control, ddl = create_database(settings), create_database(settings)
    env, binding, op = 'test-' + uuid4().hex, uuid4().hex * 2, uuid4().hex
    partial_table = 'test_migration_partial_' + uuid4().hex[:12]
    try:
        with control.connect() as conn:
            assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
            assert set(table.name for table in m.tables) <= set(inspect(conn).get_table_names())
        m.register(control, env, binding)
        epoch = m.begin(control, env, binding, op, 'test-migrator')
        m.freeze(control, env, binding, op, 'test-migrator', epoch)
        install_guard(control, env, binding)
        install_guard(ddl, env, binding)
        yield (control, env, binding, op, 'test-migrator', epoch), ddl, partial_table
    finally:
        # Only this fixture's synthetic table/coordination records are removed.
        # No production migration, restore, downgrade or business cleanup occurs.
        with control.connect().execution_options(fp_maintenance_control=True) as conn:
            conn.execute(text('DROP TABLE IF EXISTS `' + partial_table + '`'))
            conn.commit()
            with conn.begin():
                for table in reversed(m.tables):
                    conn.execute(delete(table).where(table.c.environment_id == env))
        control.dispose()
        ddl.dispose()


def run(fixture):
    owned, ddl, _ = fixture
    return migration.run_migration_step(*owned, migration_engine=ddl,
        request_id='migration-1', config_path=Path(__file__).parents[1] / 'alembic.ini')


def state(fixture):
    owned, _, _ = fixture
    with m._transaction(owned[0]) as conn:
        return (conn.scalar(select(m.environment_controls.c.state).where(
                    m.environment_controls.c.environment_id == owned[1])),
                conn.scalar(select(m.maintenance_steps.c.status).where(
                    m.maintenance_steps.c.operation_id == owned[3])))


def test_mysql_same_head_verifies_actual_schema_and_releases_lock(frozen_mysql):
    result = run(frozen_mysql)
    assert result['status'] == 'SUCCEEDED'
    assert state(frozen_mysql) == ('FROZEN', 'SUCCEEDED')
    with m._transaction(frozen_mysql[0][0]) as conn:
        assert conn.scalar(text("SELECT IS_USED_LOCK('file-platform-schema-bootstrap')")) is None
    with pytest.raises(m.MaintenanceError):
        run(frozen_mysql)


def test_mysql_partial_ddl_is_retained_for_recovery(frozen_mysql):
    _, _, partial_table = frozen_mysql
    def partial(config, revision):
        conn = config.attributes['connection']
        conn.execute(text('CREATE TABLE `' + partial_table + '` (id INT PRIMARY KEY) ENGINE=InnoDB'))
        raise RuntimeError('Executor interrupted after MySQL implicit DDL commit')
    with patch.object(migration.command, 'upgrade', side_effect=partial) as upgrade:
        with pytest.raises(RuntimeError, match='do not replay or downgrade'):
            run(frozen_mysql)
        assert state(frozen_mysql) == ('RECOVERY', 'RUNNING')
        with m._transaction(frozen_mysql[0][0]) as conn:
            assert inspect(conn).has_table(partial_table)
            assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '0007_maintenance'
        with pytest.raises(m.MaintenanceError):
            run(frozen_mysql)
        assert upgrade.call_count == 1


def test_mysql_lost_schema_lock_does_not_finish_step(frozen_mysql):
    def lost_lock(config, revision):
        conn = config.attributes['connection']
        assert conn.scalar(text("SELECT RELEASE_LOCK('file-platform-schema-bootstrap')")) == 1
        conn.commit()
    with patch.object(migration.command, 'upgrade', side_effect=lost_lock):
        with pytest.raises(RuntimeError):
            run(frozen_mysql)
    assert state(frozen_mysql) == ('RECOVERY', 'RUNNING')
