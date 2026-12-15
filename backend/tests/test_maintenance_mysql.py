"""Only an explicitly selected disposable MySQL database may run these tests."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import os
import threading
import uuid

import pytest
from sqlalchemy import delete
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform import maintenance as m


@pytest.fixture
def environment():
    if os.environ.get('RUN_MYSQL_MAINTENANCE') != '1':
        pytest.skip('Explicit disposable maintenance MySQL required')
    config = DatabaseSettings.from_env()
    assert config.database.startswith('test_')
    assert os.environ.get('MAINTENANCE_ENABLED', '0') == '0'
    engine = create_database(config)
    m.metadata.create_all(engine, tables=m.tables)
    environment_id = 'test-' + uuid.uuid4().hex
    binding = uuid.uuid4().hex * 2
    m.register(engine, environment_id, binding)
    yield engine, environment_id, binding
    with engine.begin() as conn:
        for table in reversed(m.tables):
            conn.execute(delete(table).where(table.c.environment_id == environment_id))
    engine.dispose()


def test_maintenance_waits_for_business_commit(environment):
    engine, env, binding = environment
    started = threading.Event()
    def begin():
        started.set()
        return m.begin(engine, env, binding, uuid.uuid4().hex, 'operator')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as conn:
            m.guard(conn, env, binding)
            future = pool.submit(begin)
            assert started.wait(2)
            with pytest.raises(TimeoutError): future.result(timeout=0.3)
        assert future.result(timeout=5) == 1
    with engine.begin() as conn, pytest.raises(m.MaintenanceError):
        m.guard(conn, env, binding)


def test_concurrent_maintenance_has_one_owner(environment):
    engine, env, binding = environment
    barrier = threading.Barrier(2)
    def begin(index):
        barrier.wait(timeout=5)
        try: return m.begin(engine, env, binding, uuid.uuid4().hex, 'operator-' + str(index))
        except m.MaintenanceError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(begin, (1, 2)))
    assert results.count(1) == 1
    assert results.count(None) == 1


def test_expired_owner_and_backup_receipt_are_fenced(environment):
    import runpy
    from pathlib import Path
    from sqlalchemy import text
    engine, env, binding = environment
    op = uuid.uuid4().hex
    epoch = m.begin(engine, env, binding, op, 'operator')
    owned = engine, env, binding, op, 'operator', epoch
    m.freeze(*owned)
    step = m.start_step(*owned, 'backup', 'first')
    receipt = dict(environment_id=env, binding=binding, operation_id=op,
                   owner='operator', maintenance_epoch=epoch, step_id=step)
    base = Path(__file__).resolve().parents[1]
    path = base/'ops/backup/backup.py'
    if not path.exists(): path = base.parent/'ops/backup/backup.py'
    validate = runpy.run_path(str(path))['validate_backup_authority']
    with engine.begin() as conn:
        class Session:
            def query(self, sql): return str(conn.scalar(text(sql)))
        validate(Session(), '0007_maintenance', receipt)
        conn.execute(text("UPDATE environment_controls SET owner_deadline=UTC_TIMESTAMP() "
                          "WHERE environment_id=:env"), dict(env=env))
        with pytest.raises(RuntimeError):
            validate(Session(), '0007_maintenance', receipt)
    with pytest.raises(m.MaintenanceError): m.heartbeat(*owned)
    with pytest.raises(m.MaintenanceError): m.finish_step(*owned, step, 'late')
    m.mark_reconcile(*owned, 'expired')
    newer = m.takeover(*owned, 'new', 'processes-isolated')
    m.heartbeat(engine, env, binding, op, 'new', newer)
    with pytest.raises(m.MaintenanceError): m.heartbeat(*owned)


def test_frozen_rejects_new_and_old_execution(environment):
    engine, env, binding = environment
    token = m.admit(engine, env, binding, 'worker', 'worker')
    op = uuid.uuid4().hex
    epoch = m.begin(engine, env, binding, op, 'operator')
    with engine.begin() as conn: m.guard(conn, env, binding, token)
    with pytest.raises(m.MaintenanceError): m.freeze(engine, env, binding, op, 'operator', epoch)
    m.finish(engine, env, binding, token)
    m.freeze(engine, env, binding, op, 'operator', epoch)
    with pytest.raises(m.MaintenanceError): m.admit(engine, env, binding, 'http', 'api')
    with engine.begin() as conn, pytest.raises(m.MaintenanceError): m.guard(conn, env, binding, token)


def test_business_identity_can_drain_but_cannot_change_maintenance(environment):
    from dataclasses import replace
    from pathlib import Path
    import runpy
    import secrets
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from file_platform.maintenance_gate import install_guard, current_execution
    root, env, binding = environment
    config = DatabaseSettings.from_env()
    base = Path(__file__).resolve().parents[1]
    policy = base / 'ops/iam/provision_database.py'
    if not policy.exists(): policy = base.parent / 'ops/iam/provision_database.py'
    grants = runpy.run_path(str(policy))['MAINTENANCE_BUSINESS_GRANTS']
    name = 'test_m4_' + uuid.uuid4().hex[:12]
    password = secrets.token_hex(24)
    scoped = None
    try:
        with root.begin() as conn:
            conn.execute(text(f"CREATE USER '{name}'@'%' IDENTIFIED BY :password"), {'password': password})
            for table, privileges in grants.items():
                conn.execute(text(f"GRANT {privileges} ON `{config.database}`.`{table}` TO '{name}'@'%'")).close()
        scoped = create_database(replace(config, user=name, password=password))
        install_guard(scoped, env, binding)
        execution = m.admit(scoped, env, binding, 'http', 'api')
        epoch = m.begin(root, env, binding, uuid.uuid4().hex, 'operator')
        token = current_execution.set(execution)
        try:
            with scoped.begin() as conn: assert conn.scalar(text('SELECT 1')) == 1
            for query in (
                'UPDATE environment_controls SET state=state WHERE 1=0',
                'DELETE FROM environment_executions WHERE 1=0',
                'UPDATE environment_executions SET deadline=deadline WHERE 1=0',
                'SELECT * FROM maintenance_runs',
                'SELECT * FROM maintenance_steps',
            ):
                with scoped.begin() as conn, pytest.raises(DBAPIError): conn.execute(text(query))
        finally:
            current_execution.reset(token)
        m.finish(scoped, env, binding, execution, owner='api')
        with pytest.raises(m.MaintenanceError):
            with scoped.begin(): pass
    finally:
        if scoped is not None: scoped.dispose()
        with root.begin() as conn: conn.execute(text(f"DROP USER IF EXISTS '{name}'@'%'")).close()


def test_only_one_maintenance_step_starts_and_old_result_is_fenced(environment):
    engine, env, binding = environment
    op = uuid.uuid4().hex
    epoch = m.begin(engine, env, binding, op, 'operator')
    m.freeze(engine, env, binding, op, 'operator', epoch)
    barrier = threading.Barrier(2)
    def start(index):
        barrier.wait(timeout=5)
        try: return m.start_step(engine, env, binding, op, 'operator', epoch, 'publish', str(index))
        except m.MaintenanceError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        steps = list(pool.map(start, (1, 2)))
    assert sum(step is not None for step in steps) == 1
    step = next(step for step in steps if step is not None)
    m.mark_reconcile(engine, env, binding, op, 'operator', epoch, 'lost executor')
    newer = m.takeover(engine, env, binding, op, 'operator', epoch, 'replacement', 'verified isolation')
    m.freeze(engine, env, binding, op, 'replacement', newer)
    with pytest.raises(m.MaintenanceError):
        m.finish_step(engine, env, binding, op, 'operator', epoch, step, 'late response')


def test_backup_receipt_checks_real_state_and_epoch(environment):
    from pathlib import Path
    import runpy
    from sqlalchemy import text
    engine, env, binding = environment
    base = Path(__file__).resolve().parents[1]
    path = base / 'ops/backup/backup.py'
    if not path.exists(): path = base.parent / 'ops/backup/backup.py'
    validate = runpy.run_path(str(path))['validate_backup_authority']
    class Session:
        def query(self, sql):
            with engine.connect() as conn:
                return str(conn.scalar(text(sql)))
    session = Session()
    op, owner = uuid.uuid4().hex, "operator'\\测试"
    epoch = m.begin(engine, env, binding, op, owner)
    m.freeze(engine, env, binding, op, owner, epoch)
    step = m.start_step(engine, env, binding, op, owner, epoch, 'backup', 'backup-1')
    receipt = dict(environment_id=env, binding=binding, operation_id=op,
                   owner=owner, maintenance_epoch=epoch, step_id=step)
    validate(session, '0007_maintenance', receipt)
    for key, value in [('binding', 'wrong'), ('owner', owner.upper()), ('maintenance_epoch', epoch + 1),
                       ('step_id', 'unknown')]:
        with pytest.raises(RuntimeError):
            validate(session, '0007_maintenance', dict(receipt, **{key: value}))
    m.mark_reconcile(engine, env, binding, op, owner, epoch, 'executor lost')
    with pytest.raises(RuntimeError): validate(session, '0007_maintenance', receipt)
    newer = m.takeover(engine, env, binding, op, owner, epoch, 'replacement', 'isolation checked')
    m.freeze(engine, env, binding, op, 'replacement', newer)
    with pytest.raises(RuntimeError): validate(session, '0007_maintenance', receipt)


def test_operator_identity_controls_maintenance_without_business_access(environment):
    from dataclasses import replace
    from pathlib import Path
    import runpy
    import secrets
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    root, env, binding = environment
    config = DatabaseSettings.from_env()
    base = Path(__file__).resolve().parents[1]
    policy = base / 'ops/iam/provision_database.py'
    if not policy.exists(): policy = base.parent / 'ops/iam/provision_database.py'
    grants = runpy.run_path(str(policy))['MAINTENANCE_OPERATOR_GRANTS']
    name = 'test_m4op_' + uuid.uuid4().hex[:12]
    password = secrets.token_hex(24)
    scoped = None
    try:
        with root.begin() as conn:
            conn.execute(text(f"CREATE USER '{name}'@'%' IDENTIFIED BY :password"), {'password': password})
            for table, privileges in grants.items():
                conn.execute(text(f"GRANT {privileges} ON `{config.database}`.`{table}` TO '{name}'@'%'")).close()
        scoped = create_database(replace(config, user=name, password=password))
        op = uuid.uuid4().hex
        epoch = m.begin(scoped, env, binding, op, 'operator')
        m.freeze(scoped, env, binding, op, 'operator', epoch)
        from ops.deploy.release_component import database_state
        assert database_state((scoped, env, binding, op, 'operator', epoch)) == {
            'db_revision': '0007_maintenance', 'retained_task_formats': []}
        step = m.start_step(scoped, env, binding, op, 'operator', epoch, 'verify', 'health')
        m.finish_step(scoped, env, binding, op, 'operator', epoch, step, 'health-evidence')
        m.complete(scoped, env, binding, op, 'operator', epoch)
        for query in ('SELECT * FROM users', 'SELECT * FROM files', 'SELECT * FROM mysql.user',
                      'SELECT * FROM image_jobs', 'SELECT request_hash FROM image_jobs',
                      'UPDATE image_jobs SET task_schema_version=2 WHERE 1=0',
                      'DELETE FROM image_jobs WHERE 1=0',
                      'DELETE FROM maintenance_runs WHERE 1=0', 'CREATE TABLE denied_operator_probe(id INT)'):
            with scoped.begin() as conn, pytest.raises(DBAPIError): conn.execute(text(query))
    finally:
        if scoped is not None: scoped.dispose()
        with root.begin() as conn: conn.execute(text(f"DROP USER IF EXISTS '{name}'@'%'")).close()
