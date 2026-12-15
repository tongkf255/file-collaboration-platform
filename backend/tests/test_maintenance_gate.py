import importlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def gate_module():
    return importlib.import_module('file_platform.maintenance_gate')


def test_closed_gate_rejects_get_and_post_but_not_health(monkeypatch):
    gate = gate_module()
    app = FastAPI()
    app.state.database = object()
    app.state.maintenance = ('test', 'a' * 64)
    app.add_middleware(gate.MaintenanceMiddleware)
    reached = []
    @app.get('/api/v1/auth/me')
    def me():
        reached.append(True)
        return {}
    @app.get('/readyz')
    def ready(): return {'status': 'ready'}
    def reject(*args, **kwargs):
        raise gate.maintenance.MaintenanceError('blocked')
    monkeypatch.setattr(gate.maintenance, 'admit', reject)
    with TestClient(app) as client:
        for method in ('get', 'post'):
            response = getattr(client, method)('/api/v1/auth/me')
            assert response.status_code == 503
            assert response.json()['code'] == 'maintenance'
            assert response.headers['retry-after'] == '30'
        assert client.get('/readyz').status_code == 200
    assert reached == []


def test_execution_context_and_completion_after_response(monkeypatch):
    gate = gate_module()
    app = FastAPI()
    app.state.database = object()
    app.state.maintenance = ('test', 'a' * 64)
    app.add_middleware(gate.MaintenanceMiddleware)
    events = []
    monkeypatch.setattr(gate.maintenance, 'admit', lambda *a, **k: 'execution')
    monkeypatch.setattr(gate.maintenance, 'finish', lambda *a, **k: events.append('finish'))
    @app.get('/api/test')
    def operation():
        assert gate.current_execution.get() == 'execution'
        assert events == []
        events.append('business')
        return {'ok': True}
    with TestClient(app) as client:
        assert client.get('/api/test').status_code == 200
    assert events == ['business', 'finish']
    assert gate.current_execution.get() is None


def test_unknown_failure_does_not_clear_persistent_execution(monkeypatch):
    gate = gate_module()
    app = FastAPI()
    app.state.database = object()
    app.state.maintenance = ('test', 'a' * 64)
    app.add_middleware(gate.MaintenanceMiddleware)
    finished = []
    monkeypatch.setattr(gate.maintenance, 'admit', lambda *a, **k: 'execution')
    monkeypatch.setattr(gate.maintenance, 'finish', lambda *a, **k: finished.append(True))
    @app.get('/api/test')
    def operation(): raise RuntimeError('unknown result')
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get('/api/test').status_code == 500
    assert finished == []


def test_engine_guard_blocks_implicit_transactions_and_preserves_owner_path():
    from sqlalchemy import create_engine, text
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    gate.install_guard(engine, 'test', 'binding')
    execution = m.admit(engine, 'test', 'binding', 'http', 'test')
    epoch = m.begin(engine, 'test', 'binding', 'operation', 'owner')
    with pytest.raises(m.MaintenanceError):
        with engine.begin() as conn: conn.execute(text('SELECT 1'))
    token = gate.current_execution.set(execution)
    try:
        with engine.begin() as conn: assert conn.scalar(text('SELECT 1')) == 1
    finally:
        gate.current_execution.reset(token)
    m.finish(engine, 'test', 'binding', execution)
    m.freeze(engine, 'test', 'binding', 'operation', 'owner', epoch)
    with engine.connect().execution_options(fp_readiness_probe=True) as conn:
        assert conn.scalar(text('SELECT 1')) == 1
    step = m.start_step(engine, 'test', 'binding', 'operation', 'owner', epoch, 'verify', 'verify')
    m.finish_step(engine, 'test', 'binding', 'operation', 'owner', epoch, step, 'verified-health')
    m.complete(engine, 'test', 'binding', 'operation', 'owner', epoch)
    engine.dispose()


def test_configuration_is_explicit_and_validated(monkeypatch):
    gate = gate_module()
    monkeypatch.delenv('MAINTENANCE_ENABLED', raising=False)
    assert gate.configuration() is None
    monkeypatch.setenv('MAINTENANCE_ENABLED', '1')
    monkeypatch.delenv('JOBS_ENVIRONMENT_ID', raising=False)
    with pytest.raises(ValueError): gate.configuration()
    monkeypatch.setenv('JOBS_ENVIRONMENT_ID', 'test')
    monkeypatch.setenv('JOBS_ENVIRONMENT_BINDING', 'a' * 64)
    assert gate.configuration() == ('test', 'a' * 64)


def test_background_operation_drains_and_clears_context():
    from sqlalchemy import create_engine, select
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    gate.install_guard(engine, 'test', 'binding')
    with gate.background_execution(engine, 'worker'):
        assert gate.current_execution.get()
        epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
        with engine.begin() as conn:
            assert m.guard(conn, 'test', 'binding', gate.current_execution.get())['state'] == 'DRAINING'
        with pytest.raises(m.MaintenanceError):
            with gate.background_execution(engine, 'worker'): pass
    assert gate.current_execution.get() is None
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        assert conn.scalar(select(m.environment_executions.c.status)) == 'FINISHED'
    engine.dispose()


def test_background_exception_keeps_execution_for_reconciliation():
    from sqlalchemy import create_engine, select
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    gate.install_guard(engine, 'test', 'binding')
    with pytest.raises(RuntimeError):
        with gate.background_execution(engine, 'cleaner'):
            raise RuntimeError('OBS outcome unknown')
    assert gate.current_execution.get() is None
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        assert conn.scalar(select(m.environment_executions.c.status)) == 'ACTIVE'
    engine.dispose()


def test_streaming_execution_remains_active_until_final_body(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    gate = gate_module()
    events = []
    monkeypatch.setattr(gate.maintenance, 'admit', lambda *a, **k: 'stream')
    monkeypatch.setattr(gate.maintenance, 'finish', lambda *a, **k: events.append('finished'))
    async def application(scope, receive, send):
        assert gate.current_execution.get() == 'stream'
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
        assert 'finished' not in events
        await send({'type': 'http.response.body', 'body': b'last', 'more_body': False})
        assert 'finished' not in events
    async def send(message): events.append(message['type'])
    async def receive(): return {'type': 'http.disconnect'}
    scope = {'type': 'http', 'path': '/api/download', 'app': SimpleNamespace(
        state=SimpleNamespace(database=object(), maintenance=('test', 'binding')))}
    asyncio.run(gate.MaintenanceMiddleware(application)(scope, receive, send))
    assert events[-1] == 'finished'


def test_stream_disconnect_keeps_execution_for_external_io_reconciliation(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    gate = gate_module()
    finished = []
    monkeypatch.setattr(gate.maintenance, 'admit', lambda *a, **k: 'stream')
    monkeypatch.setattr(gate.maintenance, 'finish', lambda *a, **k: finished.append(True))
    async def application(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
    async def send(message): pass
    async def receive(): return {'type': 'http.disconnect'}
    scope = {'type': 'http', 'path': '/api/download', 'app': SimpleNamespace(
        state=SimpleNamespace(database=object(), maintenance=('test', 'binding')))}
    asyncio.run(gate.MaintenanceMiddleware(application)(scope, receive, send))
    assert not finished
    assert gate.current_execution.get() is None


def test_startup_checks_binding_during_frozen_without_business_admission():
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from file_platform.models import JobEnvironment
    from file_platform.config import ConfigurationError
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables + [JobEnvironment.__table__])
    m.register(engine, 'test', 'binding')
    with engine.begin() as conn:
        conn.execute(JobEnvironment.__table__.insert().values(id='test', binding='binding', recovery_mode=False))
    gate.install_guard(engine, 'test', 'binding')
    epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    gate.check_startup_environment(engine, SimpleNamespace(environment_id='test', binding='binding'))
    with pytest.raises(ConfigurationError):
        gate.check_startup_environment(engine, SimpleNamespace(environment_id='test', binding='wrong'))
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        assert conn.scalar(m.environment_controls.select().with_only_columns(m.environment_controls.c.state)) == 'FROZEN'
    with pytest.raises(m.MaintenanceError):
        with engine.begin(): pass
    engine.dispose()


def test_cleaner_reported_io_errors_remain_registered(monkeypatch):
    from sqlalchemy import create_engine, select
    from file_platform import cleanup
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    gate.install_guard(engine, 'test', 'binding')
    monkeypatch.setattr(cleanup, '_run_cleanup', lambda *a, **k: {'errors': 1})
    with pytest.raises(cleanup.StorageError): cleanup.run_cleanup(engine, None, None)
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        assert conn.scalar(select(m.environment_executions.c.status)) == 'ACTIVE'
    engine.dispose()


def test_post_response_failure_keeps_execution(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    gate = gate_module()
    finished = []
    monkeypatch.setattr(gate.maintenance, 'admit', lambda *a, **k: 'stream')
    monkeypatch.setattr(gate.maintenance, 'finish', lambda *a, **k: finished.append(True))
    async def application(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'done'})
        raise RuntimeError('background cleanup outcome unknown')
    async def send(message): pass
    async def receive(): return {'type': 'http.disconnect'}
    scope = {'type': 'http', 'path': '/api/download', 'app': SimpleNamespace(
        state=SimpleNamespace(database=object(), maintenance=('test', 'binding')))}
    with pytest.raises(RuntimeError):
        asyncio.run(gate.MaintenanceMiddleware(application)(scope, receive, send))
    assert not finished


def test_maintenance_binding_is_checked_without_jobs():
    from sqlalchemy import create_engine
    from file_platform.config import ConfigurationError
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    gate.install_guard(engine, 'test', 'binding')
    with pytest.raises(ConfigurationError): gate.check_startup_environment(engine, None)
    m.register(engine, 'test', 'wrong')
    with pytest.raises(ConfigurationError): gate.check_startup_environment(engine, None)
    with engine.connect().execution_options(fp_readiness_probe=True) as conn:
        with pytest.raises(ConfigurationError): gate.check_maintenance_binding(conn, ('test', 'binding'))
    engine.dispose()


def test_readiness_accepts_frozen_but_rejects_wrong_binding():
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from file_platform.main import create_app
    gate = gate_module()
    m = gate.maintenance
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    gate.install_guard(engine, 'test', 'binding')
    epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    app = create_app()
    app.state.database = engine
    app.state.redis = SimpleNamespace(ping=lambda: True)
    app.state.maintenance = ('test', 'binding')
    endpoint = next(route.endpoint for route in app.routes if getattr(route, 'path', None) == '/readyz')
    assert endpoint().status_code == 200
    app.state.maintenance = ('test', 'wrong')
    assert endpoint().status_code == 503
    engine.dispose()
