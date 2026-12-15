"""Coordinated scheduled backup entry point; not a timer or installed CLI.

The trusted read-only health collector must probe real dependencies and enforce
the supplied I/O timeout. This module validates its bound result, not the truth
of caller-invented observations. A hung collector never reaches complete; late
results are rejected. Recovery always requires explicit process reconciliation.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import maintenance as m
from .maintenance_backup import run_backup_step


def validate_health(result, expected):
    """Accept only the fixed collector schema, with every dependency ready."""
    if not isinstance(result, dict) or set(result) != set(expected) | {'ready', 'checks'}:
        raise ValueError('Invalid maintenance health result structure')
    if any(type(result[key]) is not type(value) or result[key] != value
           for key, value in expected.items()):
        raise ValueError('Maintenance health identity mismatch')
    checks = result['checks']
    if (result['ready'] is not True or not isinstance(checks, dict)
            or set(checks) != {'mysql', 'redis', 'obs', 'schema'}
            or any(value is not True for value in checks.values())):
        raise ValueError('Maintenance dependencies are not ready')
    return dict(expected, ready=True, checks=dict(checks))


def _active(owned):
    engine, environment, binding, operation, owner, epoch = owned
    with m._transaction(engine) as conn:
        row = m._owned(conn, environment, binding, operation, owner, epoch)
        if row['state'] != 'DRAINING':
            raise m.MaintenanceError('Scheduled backup no longer owns draining environment')
        return conn.scalar(select(func.count()).select_from(m.environment_executions).where(
            m.environment_executions.c.environment_id == environment,
            m.environment_executions.c.status == 'ACTIVE'))


def run_scheduled_backup(engine, environment_id, binding, *, directory, release, health_check,
                         drain_timeout=300, poll_interval=1, health_timeout=60,
                         monotonic=time.monotonic, sleep=time.sleep):
    """One OPEN -> drain -> backup -> verified OPEN run, without automatic replay.

    directory is an existing private durable backup directory. health_check is
    a trusted fixed collector called as health_check(expected, timeout=seconds).
    It must return the exact identity fields plus ready=True and four true
    checks (mysql/redis/obs/schema), observing schema 0007 and FROZEN state.
    No credentials or root process setup are performed here.
    """
    directory = Path(directory).resolve()
    if (not directory.is_dir() or not isinstance(release, str) or not release.strip()
            or not callable(health_check)):
        raise ValueError('Existing backup directory, release and health collector required')
    for value, maximum in ((drain_timeout, 600), (poll_interval, 10), (health_timeout, 60)):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= maximum:
            raise ValueError('Invalid scheduled backup time budget')
    if poll_interval < 0.1:
        raise ValueError('Polling interval must be at least 0.1 seconds')
    operation, owner = uuid4().hex, 'scheduled-backup-' + uuid4().hex
    # begin performs the authoritative atomic OPEN check. A timer must not
    # adopt, clear or bypass a previous unfinished maintenance operation.
    epoch = m.begin(engine, environment_id, binding, operation, owner,
                    drain_seconds=math.ceil(drain_timeout))
    owned = engine, environment_id, binding, operation, owner, epoch
    try:
        deadline = monotonic() + drain_timeout
        for attempt in range(math.ceil(drain_timeout / poll_interval) + 1):
            m.heartbeat(*owned)
            if not _active(owned):
                break
            remaining = deadline - monotonic()
            if remaining <= 0 or attempt >= math.ceil(drain_timeout / poll_interval):
                raise TimeoutError('Active executions did not drain')
            sleep(min(poll_interval, remaining))
        m.freeze(*owned)
        # Bounded phase lease: 600s child timeout plus 300s for receipt/readback.
        # No background thread may keep a hung child authorized indefinitely.
        m.heartbeat(*owned, ttl=900)
        backup = run_backup_step(*owned, request_id='scheduled-backup', directory=directory, release=release)
        m.heartbeat(*owned)
        step = m.start_step(*owned, 'verify', 'scheduled-health')
        expected = dict(environment_id=environment_id, binding=binding, operation_id=operation,
            owner=owner, maintenance_epoch=epoch, step_id=step, schema_revision=backup['schema_revision'],
            maintenance_state='FROZEN')
        started = monotonic()
        result = health_check(dict(expected), timeout=health_timeout)
        if monotonic() - started >= health_timeout:
            raise TimeoutError('Maintenance health result arrived too late')
        record = validate_health(result, expected)
        payload = json.dumps(record, sort_keys=True, separators=(',', ':')).encode()
        if len(payload) > 16384:
            raise ValueError('Health evidence exceeds size limit')
        path = directory / ('schedule-' + operation + '-verify.json')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        evidence = 'scheduled-health:' + step + ':sha256:' + hashlib.sha256(payload).hexdigest()
        m.finish_step(*owned, step, evidence)
        m.complete(*owned)
        return dict(status='SUCCEEDED', operation_id=operation, backup=backup, evidence_ref=evidence)
    except Exception:
        try:
            m.mark_reconcile(*owned, 'Scheduled backup incomplete; inspect processes and evidence before recovery')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Scheduled backup requires reconciliation; automatic replay forbidden') from None
