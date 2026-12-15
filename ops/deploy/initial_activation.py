"""First-enable parent sequence after externally established legacy isolation.

No scale/stop/open/retry actions. Failure retains the operation intent. This is
not a standalone production CLI: the caller must keep legacy writers isolated.
Isolated targets use their own MySQL and backup-unit probes. Success remains
FROZEN; grants, component startup and business reopening are separate stages.
"""
import json
from pathlib import Path
import re
import subprocess

from sqlalchemy import text
from sqlalchemy.pool import NullPool
from file_platform.maintenance_activation import _save
from ops.deploy.activation import activation_verifier
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.scheduled_backup import OBS_PYTHON, BACKUP_SCRIPT
from ops.deploy.initial_job import render
from ops.deploy.initial_job_runner import run_job
from ops.deploy.initial_action_lock import serialized


def backup_target(resources, directory):
    """Select fixed source/program pairs; isolated runs cannot use formal paths."""
    namespace = resources['POD_NAMESPACE']
    isolated = namespace != 'file-platform'
    if (not re.fullmatch(r'file-platform|auth-check-[a-f0-9]{8}', namespace)
            or resources['MYSQL_DATABASE'] != ('test_auth' if isolated else 'file_platform')
            or resources['MYSQL_HOST'] != 'mysql' or resources['MYSQL_PORT'] != '3306'):
        raise ValueError('Bound activation backup target required')
    if not isolated:
        return [BACKUP_SCRIPT]
    # Late imports avoid the existing CLI -> activation dependency.
    from ops.deploy.initial_activation_cli import private_directory, private_file
    from ops.deploy.backup_stage import check_isolated_directory
    check_isolated_directory(namespace, directory)
    private_directory(directory)
    program = '/root/'+namespace+'/ops/backup/backup.py'
    private_file(program, limit=1024*1024)
    return [program, '--isolated-namespace', namespace]


@serialized
def run_initial_activation(engine, collector, *, owner, journal_directory, image, node):
    if not isinstance(collector, ActivationCollector):
        raise ValueError('Live activation collector required')
    if not isinstance(engine.pool, NullPool):
        raise ValueError('Initial activation requires NullPool to close audit sessions')
    resources = collector.resources
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 128:
        raise ValueError('Explicit activation owner required')
    if not re.fullmatch(r'[a-z0-9-]{1,64}', resources['JOBS_ENVIRONMENT_ID']):
        raise ValueError('Invalid environment identity')
    journal_directory = Path(journal_directory)
    if list(journal_directory.glob('initial-restore-*')):
        raise ValueError('Prior restoration intent requires reconciliation')
    intent = journal_directory / ('initial-parent-' + resources['JOBS_ENVIRONMENT_ID'] + '.json')
    if intent.exists():
        raise ValueError('Prior parent intent requires reconciliation')
    # The caller provides a proposed child path; backup chooses a fresh run ID.
    backup_root = Path(collector.backup_directory).parent
    if not backup_root.is_absolute() or not backup_root.is_dir():
        raise ValueError('Existing absolute backup root required')
    backup_command = backup_target(resources, backup_root)
    prepared = collector.prepare()
    render(resources,operation_id=collector.operation_id,owner=owner,
        server_uuid=prepared['server_uuid'],image=image,node=node)
    with engine.connect() as connection:
        if (connection.scalar(text('SELECT DATABASE()')) != resources['MYSQL_DATABASE']
                or connection.scalar(text('SELECT @@server_uuid')) != prepared['server_uuid']):
            raise ValueError('DDL connection does not target the observed database')
    record = dict(environment_id=resources['JOBS_ENVIRONMENT_ID'], operation_id=collector.operation_id,
                  owner=owner, binding=collector.binding, status='INTENT', quiesced_at=prepared['quiesced_at'],
                  migration_image=image,migration_node=node)
    _save(intent, record)
    # Process exit and its actual manifest both matter. A timeout never permits
    # retry or migration; an unknown remote object is reconciled on next entry.
    completed = subprocess.run([OBS_PYTHON, *backup_command, '--force', '--release', collector.release,
        '--directory', str(backup_root), '--bucket', collector.backup_bucket,
        '--context', collector.context, '--expected-server-uuid', prepared['server_uuid']],
        capture_output=True, text=True, timeout=600, check=False)
    if completed.returncode:
        raise RuntimeError('Pre-activation backup failed; retain isolation and inspect intent')
    manifest = json.loads((backup_root / 'last-success.json').read_bytes())
    prefix = manifest.get('object_prefix', '')
    if not re.fullmatch(r'mysql/\d{4}/\d{2}/\d{2}/\d{8}T\d{6}Z-[a-f0-9]{32}', prefix):
        raise ValueError('Backup run identity missing')
    collector.backup_directory = backup_root / prefix.rsplit('/', 1)[1]
    verify = activation_verifier(collector, resources, collector.operation_id, collector.release,
        collector.backup_directory, backup_bucket=collector.backup_bucket)
    result = run_job(collector,owner=owner,journal_directory=journal_directory,
        verify=verify,server_uuid=prepared['server_uuid'],image=image,node=node)
    _save(journal_directory / ('initial-parent-' + resources['JOBS_ENVIRONMENT_ID'] + '-result.json'),
          dict(record, status='FROZEN', activation=result))
    return result
