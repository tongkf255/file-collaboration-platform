"""Installed control-node entry point. No automatic installation or recovery."""
import json
import math
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from file_platform import maintenance as m
from file_platform.config import DatabaseSettings
from file_platform.jobs import RESOURCE_FIELDS, resource_binding
from file_platform.maintenance_schedule import run_scheduled_backup
from ops.deploy.maintenance_health import MaintenanceHealthCollector, OBS_PROBE, _json_bytes, _read_json
import hashlib

CONFIG_PATH = '/etc/file-platform-backup/schedule.json'
OBS_PYTHON = '/opt/file-platform/obs-tools/bin/python'
BACKUP_SCRIPT = '/opt/file-platform-backup/backup.py'
BACKUP_CREDENTIALS = '/etc/file-platform-backup/obs.json'
BACKUP_BUCKET = 'example-file-platform-backup'

OPEN_PROBE = r'''
import json, os, sys, urllib.request
from sqlalchemy import select, text
from file_platform import maintenance as m
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.jobs import environment_binding
expected = json.load(sys.stdin)
if (os.environ.get('MAINTENANCE_ENABLED') != '1'
    or os.environ.get('JOBS_ENVIRONMENT_ID') != expected['environment_id']
    or os.environ.get('JOBS_ENVIRONMENT_BINDING') != expected['binding']
    or os.environ.get('POD_NAMESPACE') != 'file-platform'
    or environment_binding() != expected['binding']): raise RuntimeError('API binding mismatch')
engine = create_database(DatabaseSettings.from_env())
try:
    with engine.connect().execution_options(fp_readiness_probe=True) as conn:
        if conn.scalar(text('SELECT @@server_uuid')) != expected['server_uuid']:
            raise RuntimeError('Database server mismatch')
        revision = conn.scalar(text('SELECT version_num FROM alembic_version'))
        if revision not in ('0007_maintenance', '0008_file_actions'):
            raise RuntimeError('Schema not ready')
        row = conn.execute(select(m.environment_controls).where(
            m.environment_controls.c.environment_id == expected['environment_id'])).mappings().one()
        if row['binding'] != expected['binding'] or row['state'] != 'OPEN':
            raise RuntimeError('Environment not open')
    with urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=5) as response:
        if response.status != 200 or json.loads(response.read(4096)) != {'status': 'ready'}:
            raise RuntimeError('Dependencies not ready')
    print(json.dumps(dict(expected, schema_revision=revision, maintenance_state='OPEN', ready=True)))
finally:
    engine.dispose()
'''


def trusted_parents(path):
    # Reject redirected parent paths too. These directories must remain root
    # owned and non-writable by other identities throughout service execution.
    for parent in Path(path).parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError('Trusted private file parent required')


def private_file(path, *, limit=16384):
    if not Path(path).is_absolute(): raise ValueError('Absolute private file path required')
    trusted_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Private root-owned regular file required')
        data = source.read(limit + 1)
    if len(data) > limit: raise ValueError('Private file exceeds size limit')
    return data


def load_config():
    config = json.loads(private_file(CONFIG_PATH))
    validate_config(config)
    return config


def validate_config(config):
    if not isinstance(config, dict) or set(config) != {'resource_config', 'binding', 'mysql', 'release',
            'backup_bucket', 'directory', 'obs_read_credentials'}:
        raise ValueError('Invalid scheduled backup configuration')
    resources, database = config['resource_config'], config['mysql']
    if (not isinstance(resources, dict) or set(resources) != set(RESOURCE_FIELDS)
            or resource_binding(resources) != config['binding']
            or resources['POD_NAMESPACE'] != 'file-platform' or resources['MYSQL_DATABASE'] != 'file_platform'
            or resources['MYSQL_HOST'] != 'mysql' or resources['MYSQL_PORT'] != '3306'
            or resources['OBS_ENDPOINT'] != 'https://obs.cn-north-4.myhuaweicloud.com'
            or resources['OBS_BUCKET'] == config['backup_bucket']
            or config['backup_bucket'] != BACKUP_BUCKET):
        raise ValueError('Unsupported backup target or resource binding')
    if (not isinstance(database, dict) or set(database) != {'host', 'port', 'database', 'user', 'password_file'}
            or database['database'] != resources['MYSQL_DATABASE'] or database['user'] != 'filemaintenance'
            or not isinstance(database['host'], str) or not database['host']
            or type(database['port']) is not int or not 1 <= database['port'] <= 65535):
        raise ValueError('Explicit maintenance database connection required')
    if not isinstance(config['release'], str) or not 1 <= len(config['release']) <= 255:
        raise ValueError('Explicit deployed release required')
    for path in (config['directory'], config['obs_read_credentials'], database['password_file']):
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError('Absolute private paths required')


def make_engine(config):
    database = config['mysql']
    password = private_file(database['password_file']).decode().rstrip('\r\n')
    if not password: raise ValueError('Empty maintenance password')
    settings = DatabaseSettings(database['host'], database['port'], database['database'], database['user'], password)
    return create_engine(settings.url(), poolclass=NullPool, hide_parameters=True,
        connect_args=dict(connect_timeout=3, read_timeout=3, write_timeout=3,
                          init_command="SET time_zone = '+00:00'"))


def _run(command, request=None):
    result = subprocess.run(command, input=json.dumps(request) if request is not None else None,
        capture_output=True, text=True, shell=False, timeout=30, check=False)
    if result.returncode != 0 or len(result.stdout) > 65536:
        raise RuntimeError('Read-only preflight failed')
    return json.loads(result.stdout)


def preflight(engine, config):
    """Real read-only probes; observations do not guarantee later I/O success."""
    directory = Path(config['directory'])
    trusted_parents(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Private root-owned backup directory required')
    keys = []
    for path in (config['obs_read_credentials'], BACKUP_CREDENTIALS):
        credentials = json.loads(private_file(path))
        if set(credentials) != {'ak', 'sk'} or any(not isinstance(v, str) or not v for v in credentials.values()):
            raise ValueError('Invalid OBS credential file')
        keys.append(credentials['ak'])
    if Path(config['obs_read_credentials']).resolve() == Path(BACKUP_CREDENTIALS).resolve():
        raise ValueError('Separate OBS read credential file required')
    if keys[0] == keys[1]:
        raise ValueError('Separate OBS read identity required')
    for path in (OBS_PYTHON, BACKUP_SCRIPT):
        info = Path(path).stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError('Trusted installed backup tools required')
    if not os.access(OBS_PYTHON, os.X_OK): raise ValueError('OBS runtime not executable')
    environment = config['resource_config']['JOBS_ENVIRONMENT_ID']
    with m._transaction(engine) as conn:
        if conn.scalar(text('SELECT DATABASE()')) != config['mysql']['database']:
            raise ValueError('Maintenance database target mismatch')
        if conn.scalar(text('SELECT CURRENT_USER()')).split('@', 1)[0] != 'filemaintenance':
            raise ValueError('Maintenance database identity mismatch')
        if m._control(conn, environment, config['binding'])['state'] != 'OPEN':
            raise m.MaintenanceError('Existing maintenance requires reconciliation')
        server_uuid = conn.scalar(text('SELECT @@server_uuid'))
        if not isinstance(server_uuid, str) or not server_uuid:
            raise ValueError('Database server identity required')
    expected = dict(environment_id=environment, binding=config['binding'], server_uuid=server_uuid)
    prefix = ['kubectl', '--request-timeout=15s', '-n', 'file-platform']
    deployment = _run(prefix + ['get', 'deployment', 'file-platform-api', '-o', 'json'])
    pod = deployment['spec']['template']['spec']
    if (deployment.get('metadata', {}).get('namespace') != 'file-platform'
            or deployment.get('metadata', {}).get('name') != 'file-platform-api'
            or deployment.get('kind') != 'Deployment'
            or [(c['name'], c['image']) for c in pod['containers']] != [('api', config['release'])]
            or [(c['name'], c['image']) for c in pod['initContainers']] != [('check-schema', config['release'])]):
        raise ValueError('Actual API release mismatch')
    result = _run(prefix + ['exec', '-i', 'deployment/file-platform-api', '-c', 'api', '--', 'python', '-c', OPEN_PROBE], expected)
    revision = result.get('schema_revision')
    if revision not in ('0007_maintenance', '0008_file_actions') or result != dict(expected, schema_revision=revision, maintenance_state='OPEN', ready=True):
        raise ValueError('API preflight observation mismatch')
    # Read a previously published object before stopping traffic. This proves
    # current read access, not write permissions, backup freshness or restore.
    _, manifest = _read_json(directory / 'last-success.json')
    if (manifest.get('status') != 'READY' or manifest.get('bucket') != config['backup_bucket']
            or not re.fullmatch(r'mysql/\d{4}/\d{2}/\d{2}/\d{8}T\d{6}Z-[a-f0-9]{32}', manifest.get('object_prefix', ''))
            or type(manifest.get('bytes')) is not int or not 0 < manifest['bytes'] <= 1024**3
            or not re.fullmatch(r'[a-f0-9]{64}', manifest.get('sha256', ''))):
        raise ValueError('Known backup object required for read preflight')
    receipt = manifest.get('maintenance_receipt')
    if (not isinstance(receipt, dict) or receipt.get('environment_id') != environment
            or receipt.get('binding') != config['binding']
            or manifest.get('scope') != 'file_platform database only'
            or manifest.get('isolated_namespace') is not None
            or ('source_server_uuid' in manifest and manifest['source_server_uuid'] != server_uuid)):
        raise ValueError('Backup source environment mismatch')
    remote = dict(manifest)
    remote.pop('completed_epoch', None)
    request = dict(credentials=config['obs_read_credentials'], endpoint=config['resource_config']['OBS_ENDPOINT'],
        timeout=5, bucket=config['backup_bucket'], prefix=manifest['object_prefix'], bytes=manifest['bytes'],
        sha256=manifest['sha256'], manifest_sha256=hashlib.sha256(_json_bytes(remote)).hexdigest())
    observed = _run([OBS_PYTHON, '-c', OBS_PROBE], request)
    if observed != {k: request[k] for k in ('sha256', 'bytes', 'manifest_sha256')}:
        raise ValueError('OBS read preflight mismatch')
    return manifest


def backup_due(manifest, *, now=None):
    """Daily 03:00 Asia/Shanghai; boot/hourly triggers only recheck this cutoff."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('Aware schedule clock required')
    completed = manifest.get('completed_epoch')
    if type(completed) not in (int, float) or not math.isfinite(completed) or completed <= 0:
        raise ValueError('Valid backup completion time required')
    try:
        started = datetime.fromisoformat(manifest['started_at'])
    except (KeyError, TypeError, ValueError):
        raise ValueError('Valid backup start time required') from None
    if started.tzinfo is None or not 0 < started.timestamp() <= completed <= now.timestamp():
        raise ValueError('Backup clock requires reconciliation')
    local = now.astimezone(timezone(timedelta(hours=8)))
    cutoff = local.replace(hour=3, minute=0, second=0, microsecond=0)
    if local < cutoff:
        cutoff -= timedelta(days=1)
    # The remotely verified dump start must also cover this schedule. A local
    # completed_epoch alone cannot make an old authenticated object current.
    return started.timestamp() < cutoff.timestamp()


def main():
    engine = None
    phase = 'PREFLIGHT'
    try:
        if len(sys.argv) != 1 or os.geteuid() != 0:
            raise ValueError('Use the installed root service without arguments')
        config = load_config()
        engine = make_engine(config)
        collector = MaintenanceHealthCollector(engine, config['resource_config'], config['directory'],
            config['release'], config['backup_bucket'], config['obs_read_credentials'], obs_python=OBS_PYTHON)
        # Lazy import avoids the shared lock helper's trusted_parents import cycle.
        from ops.deploy.initial_action_lock import exclusive_action
        with exclusive_action():
            # Reread and verify only after acquiring coordination; a previous
            # winner may have published success while this trigger was pending.
            manifest = preflight(engine, config)
            if not backup_due(manifest):
                print(json.dumps(dict(status='SKIPPED', reason='NOT_DUE')))
                return 0
            phase = 'MAINTENANCE'
            result = run_scheduled_backup(engine, config['resource_config']['JOBS_ENVIRONMENT_ID'], config['binding'],
                directory=config['directory'], release=config['release'], health_check=collector)
            print(json.dumps(dict(status='SUCCEEDED', operation_id=result['operation_id'])))
        return 0
    except Exception:
        print(json.dumps(dict(status='FAILED', phase=phase, automatic_replay=False)))
        return 1
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                pass  # Never expose a driver exception containing credentials.


if __name__ == '__main__':
    raise SystemExit(main())
