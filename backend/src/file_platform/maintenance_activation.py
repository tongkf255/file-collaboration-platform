"""Explicit first 0006 -> 0007 activation, never invoked by application startup.

Caller first isolates all legacy writers and supplies a trusted live verifier
from ops.deploy.activation. A local durable intent is required because the
maintenance tables do not yet exist. Any existing intent or schema change blocks
replay; this module never repairs partial DDL or opens business access.
"""
import hashlib
import json
import os
from pathlib import Path
import re
from datetime import timedelta

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, func, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError

from . import maintenance as m
from .models import UploadSession, ObjectRecord, DownloadLease, ImageJob, JobAttempt, JobEnvironment
from .operations import maintenance_connection, assert_schema_lock
from .maintenance_migration import _verify_schema


def classify_schema(revision, table_names):
    """Read-only restart classification; only pristine 0006 is runnable."""
    present = set(table_names)
    coordination = {table.name for table in m.tables}
    baseline = set(m.metadata.tables) - coordination | {'alembic_version'}
    if revision == '0006_image_jobs' and present == baseline:
        return 'READY_0006'
    if revision == '0007_maintenance' and present == baseline | coordination:
        return 'ALREADY_0007_RECONCILE'
    if present & coordination:
        return 'PARTIAL_OR_CHANGED_SCHEMA'
    return 'UNEXPECTED_SCHEMA'


def _preflight(connection, environment_id, binding):
    context = MigrationContext.configure(connection, opts={
        'compare_type': True, 'compare_server_default': True})
    revisions = context.get_current_heads()
    state = classify_schema(revisions[0] if len(revisions) == 1 else None,
                            inspect(connection).get_table_names())
    if state != 'READY_0006':
        raise ValueError('Initial activation refused: ' + state)
    baseline = MetaData()
    for table in m.metadata.sorted_tables:
        if table not in m.tables:
            table.to_metadata(baseline)
    if compare_metadata(context, baseline):
        raise ValueError('Actual 0006 schema differs from the expected baseline')
    job = connection.execute(select(JobEnvironment.__table__).where(
        JobEnvironment.id == environment_id)).mappings().one_or_none()
    if job is None or job['binding'] != binding or job['recovery_mode']:
        raise ValueError('Existing job environment binding does not match')
    checks = (
        select(func.count()).select_from(UploadSession).where(
            UploadSession.state.in_(['UPLOADING', 'VERIFYING'])),
        select(func.count()).select_from(ObjectRecord).where(
            ObjectRecord.state.in_(['WRITING', 'STAGED', 'DELETING'])),
        select(func.count()).select_from(ImageJob).where(ImageJob.state == 'RUNNING'),
        select(func.count()).select_from(JobAttempt).where(JobAttempt.state == 'RUNNING'),
        select(func.count()).select_from(DownloadLease).where(DownloadLease.expires_at > m._now(connection)),
    )
    if any(connection.scalar(query) for query in checks):
        raise ValueError('Legacy in-flight state requires reconciliation, even if its lease expired')
    connection.commit()


def _save(path, record):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(json.dumps(record, sort_keys=True).encode())
        stream.flush()
        os.fsync(stream.fileno())
    if os.name == 'posix':
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def activate_initial(engine, environment_id, binding, operation_id, owner, *,
                     config_path, journal_directory, verify_external, bind_migration_connection=None,
                     expected_server_uuid=None):
    """Run exact 0007 once, then atomically establish FROZEN epoch 1.

    verify_external is a trusted live collector adapter, not an evidence string
    or a user confirmation. Callers must retain isolation through permission
    installation, guarded application publication and independent verification.
    """
    if (not re.fullmatch(r'[a-z0-9-]{1,64}', environment_id)
            or not re.fullmatch(r'[a-f0-9]{64}', binding)
            or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', operation_id)
            or not isinstance(owner, str) or not owner.strip() or len(owner) > 128
            or not callable(verify_external)
            or (bind_migration_connection is not None and not callable(bind_migration_connection))):
        raise ValueError('Bound activation identity and live verifier are required')
    directory = Path(journal_directory).resolve()
    if not directory.is_dir():
        raise ValueError('Private durable journal directory is required')
    # One environment intent, not one per operation: a new request ID cannot replay.
    journal = directory / ('initial-activation-' + environment_id + '.json')
    if journal.exists():
        raise ValueError('Prior activation intent requires inspection; do not replay')
    config = Config(str(config_path))
    scripts = ScriptDirectory.from_config(config)
    if (scripts.get_revision('0007_maintenance').revision != '0007_maintenance'
            or scripts.get_revision('0007_maintenance').down_revision != '0006_image_jobs'):
        raise ValueError('Only the reviewed exact 0006 to 0007 artifact is allowed')
    def verify():
        evidence = verify_external()
        if (not isinstance(evidence, dict) or evidence.get('environment_id') != environment_id
                or evidence.get('binding') != binding or evidence.get('operation_id') != operation_id
                or any(not re.fullmatch(r'[a-f0-9]{64}', evidence.get(key, ''))
                       for key in ('evidence_sha256', 'backup_manifest_sha256'))):
            raise ValueError('Live isolation and backup evidence are not bound to this activation')
        return evidence
    evidence = verify()
    record = dict(environment_id=environment_id, binding=binding, operation_id=operation_id,
                  owner=owner, target_revision='0007_maintenance', status='INTENT', evidence=evidence)
    registered = False
    intent_saved = False
    try:
        with maintenance_connection(engine, coordinated=True) as conn:
            if expected_server_uuid is not None and conn.scalar(text('SELECT @@server_uuid')) != expected_server_uuid:
                raise ValueError('Locked DDL connection targets a different database server')
            if bind_migration_connection is not None:
                bind_migration_connection(conn.scalar(text('SELECT CONNECTION_ID()')))
            _preflight(conn, environment_id, binding)
            _save(journal, record)
            intent_saved = True
            verify()
            _preflight(conn, environment_id, binding)
            assert_schema_lock(conn)
            config.attributes['connection'] = conn
            command.upgrade(config, '0007_maintenance')
            conn.commit()
            assert_schema_lock(conn)
            _verify_schema(conn, '0007_maintenance')
            evidence = verify()
            with conn.begin():
                # All four new tables must remain empty; never adopt another run.
                if any(conn.scalar(select(func.count()).select_from(table)) for table in m.tables):
                    raise ValueError('Coordination records already exist; inspect instead of adopting')
                conn.execute(m.environment_controls.insert().values(
                    environment_id=environment_id, binding=binding, state='FROZEN',
                    maintenance_epoch=1, admission_epoch=0, operation_id=operation_id, owner=owner,
                    owner_deadline=m._now(conn)+timedelta(seconds=300)))
                conn.execute(m.maintenance_runs.insert().values(operation_id=operation_id,
                    environment_id=environment_id, owner=owner, maintenance_epoch=1, status='FROZEN',
                    evidence_ref='activation:sha256:' + evidence['evidence_sha256']))
            registered = True
            assert_schema_lock(conn)
        _save(directory / ('initial-activation-' + environment_id + '-result.json'),
              dict(record, status='FROZEN', maintenance_epoch=1, evidence=evidence))
    except Exception:
        # The DDL connection has exited before reconciliation uses a fresh one.
        # This also covers uncertain lock release and durable-result failures.
        if registered:
            try:
                m.mark_reconcile(engine, environment_id, binding, operation_id, owner, 1,
                                 'Initial activation interrupted; keep old writers isolated')
            except (m.MaintenanceError, SQLAlchemyError):
                pass
        if not intent_saved:
            raise
        # No rollback of DDL, journal deletion, retry, or reopening.
        raise RuntimeError('Activation requires reconciliation; inspect schema and retained intent') from None
    return dict(status='FROZEN', maintenance_epoch=1, operation_id=operation_id,
                environment_id=environment_id, journal=str(journal))
