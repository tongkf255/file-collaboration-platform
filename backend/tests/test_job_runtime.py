import importlib.util


def test_broker_configuration_uses_json_fencing_compatible_timeouts():
    assert importlib.util.find_spec('file_platform.job_runtime') is not None, 'queue runtime not implemented'
    from file_platform.job_runtime import make_celery
    app = make_celery('redis://test@localhost:6379/0', 'test-environment')
    assert app.conf.accept_content == ['json']
    assert app.conf.task_serializer == 'json'
    assert app.conf.worker_prefetch_multiplier == 1
    assert app.conf.task_acks_late and app.conf.task_reject_on_worker_lost
    assert app.conf.task_time_limit < 300
    assert app.conf.broker_transport_options['visibility_timeout'] > app.conf.task_time_limit
    assert not app.conf.worker_enable_remote_control
    assert app.conf.result_backend is None
    assert app.conf.task_default_queue == 'test-environment.images.v1'


def test_worker_presence_stays_healthy_while_frozen_without_cleanup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from file_platform import maintenance as m, job_runtime as runtime
    from file_platform.maintenance_gate import install_guard
    from file_platform.models import JobEnvironment
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables + [JobEnvironment.__table__])
    m.register(engine, 'test', 'binding')
    with engine.begin() as conn:
        conn.execute(JobEnvironment.__table__.insert().values(id='test', binding='binding', recovery_mode=False))
    install_guard(engine, 'test', 'binding')
    epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    touched = []
    monkeypatch.setattr(runtime, 'mark_worker', lambda *a: touched.append('write'))
    monkeypatch.setattr(runtime, 'sweep_temporary', lambda *a: touched.append('delete'))
    path = tmp_path / 'heartbeat'
    runtime.worker_presence(engine, SimpleNamespace(environment_id='test', binding='binding'), 'worker', path)
    assert path.read_text()
    assert touched == []
    engine.dispose()
