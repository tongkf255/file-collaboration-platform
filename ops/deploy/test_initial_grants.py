from unittest.mock import patch
import pytest
from sqlalchemy import select, create_engine
from file_platform import maintenance as m
from ops.deploy import initial_grants as grants
from ops.deploy.test_release_component import inputs, host_lock
from ops.deploy.test_workload_step import resources
from file_platform.jobs import resource_binding


@pytest.fixture
def frozen():
    engine=create_engine('sqlite://');m.metadata.create_all(engine,tables=m.tables)
    binding=resource_binding(dict(resources(),MYSQL_DATABASE='test_unit'))
    m.register(engine,'test',binding);epoch=m.begin(engine,'test',binding,'op','owner')
    m.freeze(engine,'test',binding,'op','owner',epoch)
    yield engine,'test',binding,'op','owner',epoch
    engine.dispose()


@pytest.fixture
def args(inputs):
    return dict({k:v for k,v in inputs.items() if k not in ('snapshot','current','candidate','verified_pairs','resource_config')},
        resource_config=dict(resources(),MYSQL_DATABASE='test_unit'),pod='mysql-test')


@pytest.fixture(autouse=True)
def target():
    with patch.object(grants,'verify_target'), patch.object(grants,'database_identity',return_value=('test_unit','a'*36)):
        yield


def test_install_has_durable_running_step_and_stays_frozen(frozen,args):
    def install(**kwargs):
        assert kwargs['expected_server_uuid']=='a'*36
        assert list(args['directory'].glob('initial-grants-*-intent.json'))
        kwargs['check_authority']()
        with frozen[0].connect() as conn:assert conn.scalar(select(m.maintenance_steps.c.status))=='RUNNING'
    with patch.object(grants,'provision',side_effect=install) as run:
        result=grants.run_initial_grants(*frozen,**args)
        assert result['status']=='GRANTS_INSTALLED' and result['privileges_verified'] is False
        with pytest.raises(ValueError):grants.run_initial_grants(*frozen,**args)
        assert run.call_count==1
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='FROZEN'
        assert conn.scalar(select(m.maintenance_steps.c.status))=='SUCCEEDED'
    with pytest.raises(m.MaintenanceError):m.complete(*frozen)


@pytest.mark.parametrize('failure',['partial','takeover','late'])
def test_incomplete_install_keeps_evidence_and_never_replays(frozen,args,failure):
    clock=[0]
    def install(**kwargs):
        kwargs['check_authority']()
        if failure=='partial':raise RuntimeError('partial installation')
        if failure=='takeover':
            m.mark_reconcile(*frozen,'isolated old executor');m.takeover(*frozen,'new','evidence')
        if failure=='late':clock[0]=601
        kwargs['check_authority']()
    with patch.object(grants,'provision',side_effect=install), patch.object(grants.time,'monotonic',side_effect=lambda:clock[0]):
        with pytest.raises(RuntimeError):grants.run_initial_grants(*frozen,**args)
    assert list(args['directory'].glob('initial-grants-*-intent.json'))
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))==('DRAINING' if failure=='takeover' else 'RECOVERY')
        assert conn.scalar(select(m.maintenance_steps.c.status)) in ('RUNNING','RECONCILED')
    with patch.object(grants,'provision') as run:
        with pytest.raises((ValueError,m.MaintenanceError)):grants.run_initial_grants(*frozen,**args)
        run.assert_not_called()


def test_database_target_mismatch_never_installs(frozen,args):
    with patch.object(grants,'database_identity',return_value=('wrong','a'*36)), patch.object(grants,'provision') as run:
        with pytest.raises(ValueError):grants.run_initial_grants(*frozen,**args)
        run.assert_not_called()
    with frozen[0].connect() as conn:assert conn.execute(select(m.maintenance_steps)).first() is None


@pytest.mark.parametrize('failure',['database','revision','save','finish'])
def test_post_install_failure_never_records_success(frozen,args,failure):
    from sqlalchemy import text
    original_save=grants._save
    def save(path,value):
        if failure=='save' and str(path).endswith('-result.json'):raise OSError('disk full')
        return original_save(path,value)
    def install(**kwargs):
        kwargs['check_authority']()
        if failure=='revision':
            with frozen[0].begin() as conn:conn.execute(text("UPDATE alembic_version SET version_num='unexpected'"))
    identities=[('test_unit','a'*36),('changed' if failure=='database' else 'test_unit','a'*36)]
    with patch.object(grants,'provision',side_effect=install), patch.object(grants,'database_identity',side_effect=identities), patch.object(grants,'_save',side_effect=save):
        if failure=='finish':
            with patch.object(m,'finish_step',side_effect=m.MaintenanceError('lost result')):
                with pytest.raises(RuntimeError):grants.run_initial_grants(*frozen,**args)
        else:
            with pytest.raises(RuntimeError):grants.run_initial_grants(*frozen,**args)
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'
        assert conn.scalar(select(m.maintenance_steps.c.status))=='RUNNING'
