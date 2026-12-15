"""Explicit maintenance bookkeeping; never runs external commands or verifies evidence."""
import argparse
import json
import sys

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from . import maintenance as m
from .config import DatabaseSettings
from .database import create_database
from .models import JobEnvironment


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--environment', required=True)
    result.add_argument('--binding', required=True)
    commands = result.add_subparsers(dest='action', required=True)
    commands.add_parser('status')
    commands.add_parser('register')
    begin = commands.add_parser('begin')
    begin.add_argument('--operation', required=True)
    begin.add_argument('--owner', required=True)
    begin.add_argument('--drain-seconds', type=int, default=300)
    for name in ('freeze', 'complete', 'reconcile', 'takeover', 'start-step', 'finish-step', 'heartbeat'):
        action = commands.add_parser(name)
        action.add_argument('--operation', required=True)
        action.add_argument('--owner', required=True)
        action.add_argument('--epoch', type=int, required=True)
        if name == 'reconcile': action.add_argument('--reason', required=True)
        if name in ('takeover', 'finish-step'): action.add_argument('--evidence', required=True)
        if name == 'takeover': action.add_argument('--new-owner', required=True)
        if name == 'start-step':
            action.add_argument('--kind', required=True, choices=['backup', 'migrate', 'publish', 'rollback', 'verify'])
            action.add_argument('--request', required=True)
        if name == 'finish-step': action.add_argument('--step', required=True)
        if name == 'heartbeat': action.add_argument('--ttl', type=int, default=300)
    return result


def run(engine, args):
    base = (engine, args.environment, args.binding)
    if args.action == 'status':
        with m._transaction(engine) as conn:
            control = dict(m._control(conn, args.environment, args.binding))
            executions = [dict(row) for row in conn.execute(select(m.environment_executions).where(
                m.environment_executions.c.environment_id == args.environment,
                m.environment_executions.c.status == 'ACTIVE'
            )).mappings()]
            steps = [dict(row) for row in conn.execute(select(m.maintenance_steps).where(
                m.maintenance_steps.c.operation_id == control['operation_id']
            ).order_by(m.maintenance_steps.c.ordinal)).mappings()] if control['operation_id'] else []
        return dict(control=control, active_executions=executions, steps=steps)
    if args.action == 'register':
        with m._transaction(engine) as conn:
            job = conn.execute(select(JobEnvironment.__table__).where(
                JobEnvironment.id == args.environment
            )).mappings().one_or_none()
            if job is None or job['binding'] != args.binding or job['recovery_mode']:
                raise m.MaintenanceError('Job environment must already have the matching active binding')
        m.register(*base)
        return {'status': 'REGISTERED'}
    if args.action == 'begin':
        return {'epoch': m.begin(*base, args.operation, args.owner, args.drain_seconds)}
    owned = (*base, args.operation, args.owner, args.epoch)
    if args.action == 'freeze': m.freeze(*owned)
    elif args.action == 'complete': m.complete(*owned)
    elif args.action == 'reconcile': m.mark_reconcile(*owned, args.reason)
    elif args.action == 'takeover':
        return {'epoch': m.takeover(*owned, args.new_owner, args.evidence)}
    elif args.action == 'start-step':
        return {'step_id': m.start_step(*owned, args.kind, args.request)}
    elif args.action == 'finish-step': m.finish_step(*owned, args.step, args.evidence)
    elif args.action == 'heartbeat': m.heartbeat(*owned, ttl=args.ttl)
    return {'status': 'RECORDED'}


def main(argv=None):
    args = parser().parse_args(argv)
    engine = None
    try:
        engine = create_database(DatabaseSettings.from_env())
        print(json.dumps(run(engine, args), default=lambda value: value.isoformat()))
        return 0
    except (m.MaintenanceError, ValueError):
        print('Maintenance request rejected; inspect status and environment binding', file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print('Database operation failed; inspect actual state before retrying', file=sys.stderr)
        return 1
    finally:
        if engine is not None: engine.dispose()


if __name__ == '__main__':
    raise SystemExit(main())
