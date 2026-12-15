"""Run one backup child step for an already frozen maintenance operation.

Control-node integration only: caller establishes the database identity and
environment binding. This does not begin maintenance, isolate processes, verify
restore, or reopen business traffic. Production installation is still pending.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import maintenance as m


def run_backup_step(engine, environment_id, binding, operation_id, owner, epoch, *,
                    request_id, directory, release, target=None, check_target=None):
    directory = Path(directory).resolve()
    if not directory.is_dir() or not isinstance(release, str) or not release.strip():
        raise ValueError('Existing backup directory and deployed release are required')
    command=['/opt/file-platform/obs-tools/bin/python','/opt/file-platform-backup/backup.py']
    if target is not None:
        if (not isinstance(target,dict) or set(target)!={'context','server_uuid','namespace','bucket','program'}
                or not callable(check_target) or any(not isinstance(v,str) or not v for v in target.values())
                or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',target['server_uuid'])
                or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]',target['bucket'])):
            raise ValueError('Explicit bound backup target and verifier required')
        isolated=target['namespace']!='file-platform'
        if isolated and not re.fullmatch(r'auth-check-[a-f0-9]{8}',target['namespace']):
            raise ValueError('Unexpected isolated backup namespace')
        program='/root/'+target['namespace']+'/ops/backup/backup.py' if isolated else command[1]
        if target['program']!=program:raise ValueError('Unreviewed backup program')
        command[1]=program
        command+=['--context',target['context'],'--expected-server-uuid',target['server_uuid'],'--bucket',target['bucket']]
        if isolated:command+=['--isolated-namespace',target['namespace']]
        check_target()
    elif check_target is not None:raise ValueError('Verifier requires a bound target')
    owned = engine, environment_id, binding, operation_id, owner, epoch
    step_id = m.start_step(*owned, 'backup', request_id)
    receipt = dict(environment_id=environment_id, binding=binding, operation_id=operation_id,
                   owner=owner, maintenance_epoch=epoch, step_id=step_id)
    try:
        with engine.connect().execution_options(fp_readiness_probe=True) as conn:
            revision = conn.scalar(text('SELECT version_num FROM alembic_version'))
        if revision not in ('0007_maintenance', '0008_file_actions'):
            raise RuntimeError('Unsupported backup schema')
        # Also covers direct callers. Never renew before replay is rejected by
        # start_step; an expired lease cannot be revived by heartbeat.
        m.heartbeat(*owned, ttl=900)
        # Keep the receipt after success/failure for restart inspection. Unique
        # step IDs and exclusive creation prevent overwriting an old intent.
        receipt_path = directory / ('maintenance-' + step_id + '.json')
        descriptor = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(receipt, stream)
            stream.flush()
            os.fsync(stream.fileno())
        result = subprocess.run(command+[
            '--force', '--release', release, '--directory', str(directory),
            '--maintenance-receipt', str(receipt_path),
        ], capture_output=True, text=True, timeout=600, check=False)
        match = re.fullmatch(r'BACKUP_READY (\d{8}T\d{6}Z-[a-f0-9]{32}) restore_check_required=true\s*',
                             result.stdout)
        if result.returncode != 0 or match is None:
            raise RuntimeError('Backup did not confirm a new verified artifact')
        run_id = match.group(1)
        folder = directory / run_id
        manifest_bytes = (folder / 'manifest.json').read_bytes()
        record = json.loads(manifest_bytes)
        if target is not None and (record.get('source_server_uuid')!=target['server_uuid']
                or record.get('bucket')!=target['bucket']
                or record.get('scope')!=('test_auth' if isolated else 'file_platform')+' database only'
                or record.get('isolated_namespace')!=(target['namespace'] if isolated else None)):
            raise RuntimeError('Backup manifest target mismatch')
        if (record.get('status') != 'READY' or record.get('schema_revision') != revision
                or record.get('release') != release or record.get('maintenance_receipt') != receipt
                or record.get('restore_check_required') is not True
                or record.get('object_prefix') != f'mysql/{run_id[:4]}/{run_id[4:6]}/{run_id[6:8]}/{run_id}'
                or json.loads((directory / 'last-success.json').read_bytes()) != record):
            raise RuntimeError('Backup evidence does not match this maintenance step')
        digest, size = hashlib.sha256(), 0
        with (folder / 'database.sql.gz').open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
        if size == 0 or record.get('bytes') != size or record.get('sha256') != digest.hexdigest():
            raise RuntimeError('Backup artifact checksum mismatch')
        evidence = 'backup:' + run_id + ':sha256:' + hashlib.sha256(manifest_bytes).hexdigest()
        if check_target is not None:check_target()
        m.finish_step(*owned, step_id, evidence)
        return dict(status='SUCCEEDED', step_id=step_id, run_id=run_id, evidence_ref=evidence, schema_revision=revision)
    except Exception:
        # A timeout does not prove grandchildren or external OBS requests ended.
        # Never retry, clear RUNNING, or reopen. If DB is unavailable the durable
        # RUNNING intent still prevents another step, pending explicit recovery.
        try:
            m.mark_reconcile(*owned, 'Backup result uncertain; inspect process and retained artifacts')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Backup step requires reconciliation; do not replay') from None
