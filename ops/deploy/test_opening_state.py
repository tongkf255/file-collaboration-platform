import pytest
from sqlalchemy import create_engine, select, update
from file_platform import maintenance as m
from ops.deploy.opening_state import inspect_opening_state

@pytest.fixture
def case():
    engine=create_engine('sqlite://')
    m.metadata.create_all(engine,tables=m.tables)
    m.register(engine,'test','binding')
    epoch=m.begin(engine,'test','binding','op','owner')
    owned=engine,'test','binding','op','owner',epoch
    m.freeze(*owned)
    step=m.start_step(*owned,'backup','backup')
    m.finish_step(*owned,step,'backup-proof')
    yield owned,step
    engine.dispose()

def test_snapshot_does_not_open(case):
    owned,step=case
    result=inspect_opening_state(*owned,backup_step_id=step)
    assert result['status']=='FROZEN_DATABASE_PRECHECKED'
    with owned[0].connect() as c:
        assert c.scalar(select(m.environment_controls.c.state))=='FROZEN'

@pytest.mark.parametrize('mutation', ['running','reconciled','foreign_epoch','missing_evidence','active','wrong_backup'])
def test_rejects_unfinished_or_unbound_state(case,mutation):
    owned,step=case
    with owned[0].begin() as c:
        changes={'running':dict(status='RUNNING'),'reconciled':dict(status='RECONCILED'),
                 'foreign_epoch':dict(maintenance_epoch=99),'missing_evidence':dict(evidence_ref=None)}
        if mutation in changes:c.execute(update(m.maintenance_steps).values(**changes[mutation]))
        if mutation=='active':
            from datetime import datetime
            c.execute(m.environment_executions.insert().values(execution_id='x',environment_id='test',admission_epoch=0,kind='request',owner='p',deadline=datetime(2000,1,1),status='ACTIVE'))
    with pytest.raises(ValueError):
        inspect_opening_state(*owned,backup_step_id='wrong' if mutation=='wrong_backup' else step)

def test_stale_owner_rejected(case):
    owned,step=case
    with pytest.raises(ValueError):
        inspect_opening_state(*owned[:4],'other',owned[5],backup_step_id=step)
