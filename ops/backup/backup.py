"""Linux control-node backup for identity and M1 spaces; never logs SQL."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
import re
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import time
import uuid

LOCK = 'file-platform-schema-bootstrap'
KUBECTL = ['kubectl', '--request-timeout=60s', '-n', 'file-platform']
MYSQL_POD = 'mysql-0'
DATABASE = 'file_platform'
AUTH = 'export MYSQL_PWD="$(cat /run/mysql-auth/root-password)"; '
IDENTITY_TABLES = frozenset({'alembic_version', 'users', 'sessions', 'teams', 'memberships',
                           'authorization_scopes', 'roles', 'permissions', 'role_permissions', 'role_bindings'})
REQUIRED_TABLES = {'0001_identity': IDENTITY_TABLES,
                   '0002_spaces': IDENTITY_TABLES | {'spaces', 'audit_events'},
                   '0003_directory_admin': IDENTITY_TABLES | {'spaces', 'audit_events'},
                   '0004_files': IDENTITY_TABLES | {'spaces', 'audit_events', 'space_quotas', 'files',
                       'upload_sessions', 'quota_reservations', 'object_records', 'file_versions',
                       'download_leases', 'cleanup_events', 'cleanup_cursors'}}

REQUIRED_TABLES['0005_file_deletion'] = REQUIRED_TABLES['0004_files']
REQUIRED_TABLES['0006_image_jobs'] = REQUIRED_TABLES['0005_file_deletion'] | {
    'job_environments', 'image_jobs', 'job_attempts', 'job_outbox', 'worker_heartbeats'}

REQUIRED_TABLES['0007_maintenance'] = REQUIRED_TABLES['0006_image_jobs'] | {
    'environment_controls', 'maintenance_runs', 'environment_executions', 'maintenance_steps'}

REQUIRED_TABLES['0008_file_actions'] = REQUIRED_TABLES['0007_maintenance']

def validate_restore(record, restored, source):
    """Validate read-only observations; caller must keep the source stable since backup."""
    revision = record.get('schema_revision')
    if record.get('status') != 'READY' or revision not in REQUIRED_TABLES:
        raise RuntimeError('Backup is not READY or has an unreviewed schema')
    for snapshot in (restored, source):
        tables = set(snapshot['tables'])
        if snapshot['revision'] != revision or not REQUIRED_TABLES[revision].issubset(tables):
            raise RuntimeError('Backup, restored and source schemas must match required tables')
        if revision in ('0002_spaces', '0003_directory_admin', '0004_files', '0005_file_deletion', '0006_image_jobs', '0007_maintenance', '0008_file_actions') and 'must_change_password' not in snapshot['user_columns']:
            raise RuntimeError('M1 password-change column missing')
        if revision in ('0003_directory_admin', '0004_files', '0005_file_deletion', '0006_image_jobs', '0007_maintenance', '0008_file_actions') and ('deleted_at' not in snapshot['user_columns'] or 'deleted_at' not in snapshot.get('team_columns', set())):
            raise RuntimeError('Directory deletion columns missing')
        if set(snapshot['counts']) != tables or set(snapshot['checksums']) != tables:
            raise RuntimeError('Incomplete table validation')
        if any(not str(value).isascii() or not str(value).isdigit() for value in snapshot['checksums'].values()):
            raise RuntimeError('Missing or unsupported table checksum')
    for key in ('tables', 'counts', 'checksums', 'active_users'):
        if restored[key] != source[key]:
            raise RuntimeError('Source changed since backup or restore mismatch; keep source stable and investigate')


def recent_success(path, now):
    try:
        state = json.loads(path.read_text())
        age = now - float(state['completed_epoch'])
        return state['status'] == 'READY' and 0 <= age < 86400
    except (OSError, ValueError, KeyError, TypeError):
        return False


def atomic_json(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n')
    temporary.replace(path)


def publish(client, bucket, prefix, payload, metadata, *, check_authority=lambda: None):
    digest = hashlib.sha256(payload).hexdigest()

    def transfer(name, content):
        check_authority()
        key = prefix + '/' + name
        if client.putContent(bucket, key, content=content).status != 200:
            raise RuntimeError('OBS upload failed')
        response = client.getObject(bucket, key)
        if response.status != 200:
            raise RuntimeError('OBS download failed')
        stream = response.body.response
        try:
            downloaded = stream.read()
        finally:
            stream.close()
        if hashlib.sha256(downloaded).digest() != hashlib.sha256(content).digest():
            raise RuntimeError('OBS downloaded checksum mismatch')
        check_authority()

    transfer('database.sql.gz', payload)
    transfer('database.sql.gz.sha256', (digest + '  database.sql.gz\n').encode())
    result = dict(metadata, status='READY', sha256=digest, bytes=len(payload),
                  bucket=bucket, object_prefix=prefix, restore_check_required=True)
    transfer('manifest.json', json.dumps(result, indent=2).encode())
    return result


class MysqlSession:
    def __init__(self):
        self.process = subprocess.Popen(KUBECTL + ['exec', '-i', MYSQL_POD, '--', 'sh', '-ec',
            AUTH + 'exec mysql -u root --batch --skip-column-names --unbuffered ' + DATABASE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def query(self, sql):
        self.process.stdin.write((sql + ';\n').encode())
        self.process.stdin.flush()
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            if not selector.select(65):
                raise RuntimeError('MySQL maintenance session timed out')
            line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('MySQL maintenance session disconnected')
        return line.decode().strip()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


@contextmanager
def maintenance_lock():
    session = MysqlSession()
    try:
        if session.query(f"SELECT GET_LOCK('{LOCK}', 0)") != '1':
            raise RuntimeError('Migration/bootstrap/backup maintenance lock busy')
        yield session
        if session.query(f"SELECT IS_USED_LOCK('{LOCK}') = CONNECTION_ID()") != '1':
            raise RuntimeError('Maintenance lock lost during dump')
    finally:
        # Closing the owning session releases the advisory lock even on failure.
        session.close()


def validate_backup_authority(session, revision, receipt):
    """Read-only receipt check; process isolation is still required for takeover.

    Hex SQL literals avoid quoting/sql_mode ambiguity in the mysql CLI protocol.
    No row lock is held over dump or OBS network calls.
    """
    if revision not in ('0007_maintenance', '0008_file_actions'):
        if receipt is not None:
            raise RuntimeError('Maintenance receipt requires schema 0007 or 0008')
        return
    limits = dict(environment_id=64, binding=64, operation_id=64, owner=128, step_id=64)
    if not isinstance(receipt, dict) or set(receipt) != set(limits) | {'maintenance_epoch'}:
        raise RuntimeError('Maintenance schema backup requires a complete maintenance receipt')
    for key, limit in limits.items():
        value = receipt[key]
        if not isinstance(value, str) or not value or len(value) > limit:
            raise RuntimeError('Invalid maintenance receipt')
    epoch = receipt['maintenance_epoch']
    if type(epoch) is not int or not 0 < epoch <= 2147483647:
        raise RuntimeError('Invalid maintenance epoch')
    literal = {key: "CONVERT(X'" + receipt[key].encode('utf-8').hex() +
               "' USING utf8mb4) COLLATE utf8mb4_0900_as_cs"
               for key in limits}
    sql = f"""SELECT COUNT(*) FROM environment_controls c
        JOIN maintenance_runs r ON r.operation_id=c.operation_id AND r.environment_id=c.environment_id
        JOIN maintenance_steps s ON s.operation_id=c.operation_id AND s.environment_id=c.environment_id
        WHERE c.environment_id={literal['environment_id']} AND c.binding={literal['binding']}
        AND c.operation_id={literal['operation_id']} AND c.owner={literal['owner']}
        AND c.maintenance_epoch={epoch} AND c.state='FROZEN'
        AND c.owner_deadline > UTC_TIMESTAMP()
        AND r.owner=c.owner AND r.maintenance_epoch=c.maintenance_epoch AND r.status='FROZEN'
        AND s.step_id={literal['step_id']} AND s.maintenance_epoch=c.maintenance_epoch
        AND s.kind='backup' AND s.status='RUNNING'"""
    if session.query(' '.join(sql.split())) != '1':
        raise RuntimeError('Backup maintenance authority is missing or stale')


def verify_source_server(session, expected_server_uuid):
    if expected_server_uuid is not None and session.query('SELECT @@server_uuid') != expected_server_uuid:
        raise RuntimeError('Backup source database server mismatch')


def export_database(directory, receipt=None, *, expected_server_uuid=None):
    with maintenance_lock() as session:
        verify_source_server(session, expected_server_uuid)
        revision = session.query('SELECT version_num FROM alembic_version')
        if revision not in REQUIRED_TABLES:
            raise RuntimeError('Unexpected schema; review backup scope before continuing')
        validate_backup_authority(session, revision, receipt)
        if session.query(f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{DATABASE}' AND table_type='BASE TABLE' AND engine <> 'InnoDB'") != '0':
            raise RuntimeError('Nontransactional tables require a different backup procedure')
        partial = directory / 'database.sql.gz.partial'
        source_guard = ''
        if expected_server_uuid is not None:
            if not re.fullmatch(r'[a-f0-9-]{36}', expected_server_uuid):
                raise ValueError('Invalid expected database server UUID')
            source_guard = ('actual=$(mysql -u root -N -B -e "SELECT @@server_uuid"); '
                            'test "$actual" = "' + expected_server_uuid + '"; ')
        command = KUBECTL + ['exec', MYSQL_POD, '--', 'sh', '-ec', AUTH + source_guard +
            'exec mysqldump -u root --single-transaction --quick --routines --triggers --events '
            '--set-gtid-purged=OFF --no-tablespaces --hex-blob --databases ' + DATABASE]
        with partial.open('wb') as raw, gzip.GzipFile(fileobj=raw, mode='wb', mtime=0) as compressed:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                while chunk := process.stdout.read(1024 * 1024):
                    compressed.write(chunk)
                if process.wait() != 0:
                    raise RuntimeError('mysqldump failed; partial output retained')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
        validate_backup_authority(session, revision, receipt)
        verify_source_server(session, expected_server_uuid)
    # Do not publish output until the lock ownership check above passes.
    with gzip.open(partial, 'rb') as check:
        total = 0
        while chunk := check.read(1024 * 1024):
            total += len(chunk)
        if not total:
            raise RuntimeError('Empty database dump')
    target = directory / 'database.sql.gz'
    partial.replace(target)
    return revision, target


def read_credentials(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError('OBS credentials must be a root-owned regular file with mode 0600')
        return json.load(source)


def target_directory(isolated_namespace, directory):
    production = Path('/root/backups/mysql/identity').resolve()
    if isolated_namespace is not None:
        if not re.fullmatch(r'auth-check-[a-f0-9]{8}', isolated_namespace):
            raise ValueError('Expected disposable auth-check namespace')
        target = (directory or Path('/root/backups/mysql/isolated') / isolated_namespace).resolve()
        if target == production or production in target.parents:
            raise ValueError('Isolated backup cannot use the production backup directory')
        return target
    return (directory or production).resolve()


def main():
    global KUBECTL, MYSQL_POD, DATABASE, AUTH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--credentials', default='/etc/file-platform-backup/obs.json')
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--release', required=True, help='Deployed API image/release identifier')
    parser.add_argument('--bucket', default='example-file-platform-backup')
    parser.add_argument('--force', action='store_true', help='Create a fresh backup even after recent success')
    parser.add_argument('--maintenance-receipt', help='Root-owned 0600 JSON receipt for a running backup step')
    parser.add_argument('--isolated-namespace', help='Explicit auth-check namespace; uses mysql-test/test_auth only')
    parser.add_argument('--context', help='Explicit Kubernetes context for bound activation backups')
    parser.add_argument('--expected-server-uuid', help='Expected source MySQL server identity')
    args = parser.parse_args()
    if (args.expected_server_uuid is not None and
            (not re.fullmatch(r'[a-f0-9-]{36}', args.expected_server_uuid) or not args.context)):
        parser.error('A valid expected server UUID requires an explicit context')
    try:
        args.directory = target_directory(args.isolated_namespace, args.directory)
    except ValueError as exc:
        parser.error(str(exc))
    if args.isolated_namespace is not None:
        KUBECTL = ['kubectl', '--request-timeout=60s', '-n', args.isolated_namespace]
        MYSQL_POD, DATABASE = 'mysql-test', 'test_auth'
        AUTH = 'export MYSQL_PWD="$(cat /run/auth/password)"; '
    if args.context:
        KUBECTL = KUBECTL[:1] + ['--context', args.context] + KUBECTL[1:]
    import fcntl
    from obs import ObsClient
    os.umask(0o077)
    args.directory.mkdir(parents=True, exist_ok=True)
    with (args.directory / '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('BACKUP_BUSY')
            return 1
        success = args.directory / 'last-success.json'
        if not args.force and not args.maintenance_receipt and recent_success(success, time.time()):
            print('BACKUP_SKIPPED_RECENT_SUCCESS')
            return 0
        now = datetime.now(timezone.utc)
        run_id = now.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex
        directory = args.directory / run_id
        directory.mkdir()
        metadata = dict(scope=DATABASE + ' database only', release=args.release,
                        started_at=now.isoformat(), status='IN_PROGRESS', restore_check_required=True)
        if args.expected_server_uuid is not None:
            metadata['source_server_uuid'] = args.expected_server_uuid
        if args.isolated_namespace:
            metadata['isolated_namespace'] = args.isolated_namespace
        atomic_json(directory / 'manifest.json', metadata)
        client = None
        try:
            receipt = read_credentials(args.maintenance_receipt) if args.maintenance_receipt else None
            revision, path = export_database(directory, receipt, expected_server_uuid=args.expected_server_uuid)
            payload = path.read_bytes()  # Current small DB; review before adding file workloads.
            digest = hashlib.sha256(payload).hexdigest()
            (directory / 'database.sql.gz.sha256').write_text(digest + '  database.sql.gz\n')
            metadata.update(schema_revision=revision, dump_completed_at=datetime.now(timezone.utc).isoformat())
            if receipt is not None:
                metadata['maintenance_receipt'] = receipt
            credentials = read_credentials(args.credentials)
            client = ObsClient(access_key_id=credentials['ak'], secret_access_key=credentials['sk'],
                server='https://obs.cn-north-4.myhuaweicloud.com', ssl_verify='/etc/ssl/certs/ca-certificates.crt',
                timeout=30, max_retry_count=1)
            client.context.check_hostname = True
            del credentials
            prefix = now.strftime('mysql/%Y/%m/%d/') + run_id
            with maintenance_lock() as session:
                def check_authority():
                    verify_source_server(session, args.expected_server_uuid)
                    if session.query('SELECT version_num FROM alembic_version') != revision:
                        raise RuntimeError('Schema changed after dump')
                    validate_backup_authority(session, revision, receipt)
                check_authority()
                result = publish(client, args.bucket, prefix, payload, metadata,
                                 check_authority=check_authority)
            # A lost advisory lock must not advance local last-success.
            result['completed_epoch'] = time.time()
            atomic_json(directory / 'manifest.json', result)
            atomic_json(success, result)
            print('BACKUP_READY ' + run_id + ' restore_check_required=true')
            return 0
        except Exception:
            metadata['status'] = 'FAILED'
            atomic_json(directory / 'manifest.json', metadata)
            # Do not emit subprocess/SDK exception strings, credentials or SQL contents.
            print('BACKUP_FAILED ' + run_id + '; inspect connectivity, permissions and retained artifacts', file=sys.stderr)
            return 1
        finally:
            if client is not None:
                client.close()


if __name__ == '__main__':
    sys.exit(main())
