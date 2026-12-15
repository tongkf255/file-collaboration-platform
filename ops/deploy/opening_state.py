"""Database-only opening precheck. Never grants permission to reopen.

The caller must separately verify the SQL identity, live cluster/workloads,
HTTP, backup bytes/receipt and maintenance-aware schedules. This snapshot is
not a durable authorization and must be rechecked under the opening lock.
"""
from sqlalchemy import func, select
from file_platform import maintenance as m


def inspect_opening_state(engine, environment_id, binding, operation_id, owner,
                          epoch, *, backup_step_id):
    if not isinstance(backup_step_id,str) or not backup_step_id.strip():
        raise ValueError('Bound backup step required')
    with m._transaction(engine) as conn:
        control=m._owned(conn,environment_id,binding,operation_id,owner,epoch)
        if control['state']!='FROZEN':
            raise ValueError('Opening precheck requires FROZEN')
        run=conn.execute(select(m.maintenance_runs).where(
            m.maintenance_runs.c.operation_id==operation_id)).mappings().one()
        if (run['environment_id']!=environment_id or run['owner']!=owner
                or run['maintenance_epoch']!=epoch or run['status']!='FROZEN'):
            raise ValueError('Maintenance run does not match owner')
        active=conn.scalar(select(func.count()).select_from(m.environment_executions).where(
            m.environment_executions.c.environment_id==environment_id,
            m.environment_executions.c.status=='ACTIVE'))
        if active:
            raise ValueError('Active executions require reconciliation even if expired')
        steps=conn.execute(select(m.maintenance_steps).where(
            m.maintenance_steps.c.operation_id==operation_id
        ).order_by(m.maintenance_steps.c.ordinal)).mappings().all()
        if not steps or any(s['environment_id']!=environment_id
                or s['maintenance_epoch']!=epoch or s['status']!='SUCCEEDED'
                or not isinstance(s['evidence_ref'],str) or not s['evidence_ref'].strip()
                for s in steps):
            raise ValueError('All current-operation steps must be confirmed successful')
        backup=next((s for s in steps if s['step_id']==backup_step_id),None)
        if backup is None or backup['kind']!='backup':
            raise ValueError('Backup must be a successful step of this operation')
        return dict(status='FROZEN_DATABASE_PRECHECKED',environment_id=environment_id,
            binding=binding,operation_id=operation_id,owner=owner,maintenance_epoch=epoch,
            backup_step_id=backup_step_id,steps=[dict(step_id=s['step_id'],ordinal=s['ordinal'],
                kind=s['kind'],evidence_ref=s['evidence_ref']) for s in steps],
            business_verified=False,opening_authorized=False)
