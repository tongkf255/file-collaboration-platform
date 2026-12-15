"""Explicit new maintenance run after external isolation and result reconciliation."""
from sqlalchemy import select
from file_platform import maintenance as m


def continue_reconciled(engine, environment_id, binding, operation_id, owner, epoch,
                        new_operation, new_owner, evidence_ref):
    if not new_operation or new_operation==operation_id or len(new_operation)>48 or not new_owner or not evidence_ref:
        raise ValueError('Distinct run and verified external reconciliation required')
    with m._transaction(engine) as conn:
        row=m._owned(conn,environment_id,binding,operation_id,owner,epoch,allow_expired=True)
        if row['state']!='RECOVERY':raise ValueError('Explicit recovery required')
        if conn.execute(select(m.maintenance_runs).where(m.maintenance_runs.c.operation_id==new_operation)).first():
            raise ValueError('New run already exists; no replay')
        # Caller has checked all controllers/probes stopped and external outcomes.
        conn.execute(m.environment_executions.update().where(m.environment_executions.c.environment_id==environment_id,m.environment_executions.c.status=='ACTIVE').values(status='RECONCILED',evidence_ref=evidence_ref))
        conn.execute(m.maintenance_steps.update().where(m.maintenance_steps.c.operation_id==operation_id,m.maintenance_steps.c.status=='RUNNING').values(status='RECONCILED',evidence_ref=evidence_ref))
        m._set(conn,m.maintenance_runs,'operation_id',operation_id,status='RECONCILE_REQUIRED',reason='Reconciled and superseded by '+new_operation,evidence_ref=evidence_ref)
        next_epoch=epoch+1
        m._set(conn,m.environment_controls,'environment_id',environment_id,state='FROZEN',maintenance_epoch=next_epoch,operation_id=new_operation,owner=new_owner,owner_deadline=m._now(conn)+m.timedelta(seconds=900))
        conn.execute(m.maintenance_runs.insert().values(operation_id=new_operation,environment_id=environment_id,owner=new_owner,maintenance_epoch=next_epoch,status='FROZEN',evidence_ref=evidence_ref))
        return next_epoch
