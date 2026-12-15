import pytest
from sqlalchemy import create_engine,select
from file_platform import maintenance as m
from ops.deploy.reconciled_run import continue_reconciled

def test_new_run_retains_old_step_and_never_opens():
 e=create_engine('sqlite://');m.metadata.create_all(e,tables=m.tables);m.register(e,'env','binding');epoch=m.begin(e,'env','binding','old','owner');owned=e,'env','binding','old','owner',epoch;m.freeze(*owned);step=m.start_step(*owned,'publish','http');m.mark_reconcile(*owned,'failed')
 assert continue_reconciled(*owned,'new','next','verified-proof')==2
 with e.connect() as c:
  assert c.scalar(select(m.environment_controls.c.state))=='FROZEN'
  assert c.scalar(select(m.maintenance_steps.c.status).where(m.maintenance_steps.c.step_id==step))=='RECONCILED'
  assert len(c.execute(select(m.maintenance_runs)).all())==2
 with pytest.raises(ValueError):continue_reconciled(*owned,'new','next','verified-proof')
 e.dispose()
