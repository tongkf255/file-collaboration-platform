import pytest
from sqlalchemy import create_engine, select

from file_platform import maintenance as m
from file_platform.maintenance_cli import parser, run
from file_platform.models import JobEnvironment


@pytest.fixture
def environment():
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables + [JobEnvironment.__table__])
    with engine.begin() as conn:
        conn.execute(JobEnvironment.__table__.insert().values(id='test', binding='binding', recovery_mode=False))
    yield engine
    engine.dispose()


def command(engine, *arguments):
    return run(engine, parser().parse_args(['--environment', 'test', '--binding', 'binding', *arguments]))


def test_cli_records_steps_and_requires_verification_before_opening(environment):
    engine = environment
    command(engine, 'register')
    assert command(engine, 'status')['control']['state'] == 'OPEN'
    epoch = command(engine, 'begin', '--operation', 'op', '--owner', 'owner')['epoch']
    identity = ['--operation', 'op', '--owner', 'owner', '--epoch', str(epoch)]
    assert command(engine, 'heartbeat', *identity, '--ttl', '300') == {'status': 'RECORDED'}
    command(engine, 'freeze', *identity)
    with pytest.raises(m.MaintenanceError): command(engine, 'complete', *identity)
    step = command(engine, 'start-step', *identity, '--kind', 'verify', '--request', 'check-1')['step_id']
    snapshot = command(engine, 'status')
    assert snapshot['steps'][0]['status'] == 'RUNNING'
    command(engine, 'finish-step', *identity, '--step', step, '--evidence', 'verified-health.json')
    command(engine, 'complete', *identity)
    assert command(engine, 'status')['control']['state'] == 'OPEN'
    with engine.connect() as conn:
        assert conn.scalar(select(m.maintenance_steps.c.evidence_ref)) == 'verified-health.json'


def test_registration_rejects_unmatched_existing_job_binding(environment):
    with environment.begin() as conn:
        conn.execute(JobEnvironment.__table__.update().values(binding='different'))
    with pytest.raises(m.MaintenanceError): command(environment, 'register')
    with environment.connect() as conn:
        assert conn.execute(select(m.environment_controls)).first() is None
