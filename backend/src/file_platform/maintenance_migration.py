"""One migration step after maintenance coordination has already been enabled.

Not the first 0006 -> 0007 activation path. The caller supplies a separate DDL
engine with schema privileges; the coordination identity alone cannot run DDL.
No retries, downgrade, process isolation, backup creation or business reopening.
"""
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from . import maintenance as m, models  # register all application metadata
from .operations import maintenance_connection, assert_schema_lock


def _check_step(connection, owned, step_id):
    # Commit this ownership check before DDL: MySQL DDL commits implicitly.
    with connection.begin():
        row = m._owned(connection, *owned[1:])
        step = connection.execute(select(m.maintenance_steps).where(
            m.maintenance_steps.c.step_id == step_id
        )).mappings().one_or_none()
        if (row['state'] != 'FROZEN' or step is None or step['kind'] != 'migrate'
                or step['environment_id'] != owned[1] or step['operation_id'] != owned[3]
                or step['maintenance_epoch'] != owned[5] or step['status'] != 'RUNNING'):
            raise m.MaintenanceError('Migration ownership or step state mismatch')


def _verify_schema(connection, revision):
    context = MigrationContext.configure(connection, opts={
        'compare_type': True, 'compare_server_default': True})
    if context.get_current_heads() != (revision,):
        raise RuntimeError('Migration revision did not match the target')
    # Compare the installed artifact's full metadata, not only its version stamp.
    # Unexpected tables also require inspection; no destructive repair is attempted.
    if compare_metadata(context, m.metadata):
        raise RuntimeError('Actual schema differs from the installed application metadata')
    connection.commit()


def run_migration_step(engine, environment_id, binding, operation_id, owner, epoch, *,
                       migration_engine, request_id, config_path):
    """Upgrade only to this installed artifact's single head, then inspect schema.

    The caller must already have verified the backup and migration compatibility.
    An unresolved RUNNING step blocks retry even after a process interruption.
    """
    config = Config(str(config_path))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_current_head()
    if revision is None:
        raise ValueError('A single migration head is required')
    owned = engine, environment_id, binding, operation_id, owner, epoch
    # Requires existing coordination tables; missing tables never trigger creation.
    step_id = m.start_step(*owned, 'migrate', request_id)
    try:
        # One bounded authorization window, never an independent renewer. DDL
        # that outlives it may have committed: retain RUNNING for reconciliation.
        m.heartbeat(*owned, ttl=900)
        with maintenance_connection(migration_engine, coordinated=True) as connection:
            _check_step(connection, owned, step_id)
            current = MigrationContext.configure(connection).get_current_heads()
            connection.commit()
            if len(current) != 1 or current[0] not in {
                    item.revision for item in scripts.iterate_revisions(revision, 'base')}:
                raise RuntimeError('Current revision is not an ancestor of the installed head')
            if '0007_maintenance' not in {
                    item.revision for item in scripts.iterate_revisions(current[0], 'base')}:
                raise RuntimeError('First maintenance activation requires a separate procedure')
            # Recheck after preflight, directly before Alembic may issue DDL.
            assert_schema_lock(connection)
            _check_step(connection, owned, step_id)
            config.attributes['connection'] = connection
            command.upgrade(config, revision)
            # Do not assume DDL is transactional. Version DML must be durable
            # before checking and reporting the final installed schema.
            connection.commit()
            assert_schema_lock(connection)
            _check_step(connection, owned, step_id)
            _verify_schema(connection, revision)
            assert_schema_lock(connection)
            _check_step(connection, owned, step_id)
        # A failed/unknown lock release must not produce a successful step.
        evidence = 'migration:' + revision + ':schema-metadata-verified'
        m.finish_step(*owned, step_id, evidence)
        return dict(status='SUCCEEDED', step_id=step_id, revision=revision, evidence_ref=evidence)
    except Exception:
        try:
            m.mark_reconcile(*owned, 'Migration result uncertain; inspect revision and partial DDL before recovery')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Migration step requires reconciliation; do not replay or downgrade') from None
