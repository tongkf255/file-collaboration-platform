"""First-enable evidence checks; no SSH, kubectl, schema writes or retry loop.

The trusted control-node collector must obtain fresh observations from the actual
cluster, all three runtimes, MySQL and OBS. JSON supplied by an operator is not
proof that processes stopped. This module validates and binds those observations.
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from uuid import UUID

from file_platform.jobs import resource_binding


def _timestamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Evidence timestamps must include timezone')
    return result


def _fresh(value, now):
    stamp = _timestamp(value)
    if not 0 <= (now - stamp).total_seconds() <= 60:
        raise ValueError('Isolation evidence is stale or from the future')
    return stamp


def _identity(value):
    if not all(isinstance(value.get(key), str) and value[key] for key in ('uid', 'resource_version')):
        raise ValueError('Observed resource identity is required')


def validate_isolation(snapshot, resource_config, operation_id, *, now=None):
    now = now or datetime.now(timezone.utc)
    binding = resource_binding(resource_config)
    if (snapshot['environment_id'] != resource_config['JOBS_ENVIRONMENT_ID']
            or snapshot['binding'] != binding or snapshot['operation_id'] != operation_id
            or snapshot['namespace'] != resource_config['POD_NAMESPACE']
            or snapshot['cluster_id'] != resource_config['JOBS_CLUSTER_ID']):
        raise ValueError('Isolation evidence targets a different environment')
    _fresh(snapshot['captured_at'], now)
    quiesced = _timestamp(snapshot['quiesced_at'])
    if quiesced > _timestamp(snapshot['captured_at']):
        raise ValueError('Quiescence cannot follow observation')
    if not snapshot['namespace_uid']:
        raise ValueError('Namespace identity is required')
    workloads = snapshot['workloads']
    if set(workloads) != {'file-platform-api', 'file-platform-worker', 'file-platform-dispatcher'}:
        raise ValueError('All old writers must be observed')
    for item in workloads.values():
        _identity(item)
        if (type(item['generation']) is not int or item['generation'] < 1
                or item['observed_generation'] != item['generation']
                or type(item['desired_replicas']) is not int or item['desired_replicas'] != 0
                or type(item['actual_replicas']) is not int or item['actual_replicas'] != 0):
            raise ValueError('Old workload has not stopped')
    cleaner = snapshot['cleaner']
    _identity(cleaner)
    if cleaner['suspended'] is not True or cleaner['active_jobs'] != []:
        raise ValueError('Cleaner is not suspended and drained')
    if set(snapshot['nodes']) != {'control', 'compute01', 'compute02'}:
        raise ValueError('All three node runtimes must be checked')
    for item in snapshot['nodes'].values():
        UUID(item['boot_id'])
        _fresh(item['checked_at'], now)
        if item['old_containers'] != [] or item['old_processes'] != []:
            raise ValueError('Old runtime processes remain')
    for key in ('old_pods', 'writer_database_sessions', 'writer_database_transactions',
                'unresolved_external_requests'):
        if snapshot[key] != []:
            raise ValueError('Old activity requires reconciliation: ' + key)
    if (snapshot['backup_timer_stopped'] is not True
            or snapshot['backup_service_processes'] != []):
        raise ValueError('Backup scheduler must be stopped for first activation')
    return binding


def verify_backup(directory, release, resource_config, snapshot, *, backup_bucket):
    """Read actual local bytes; collector separately downloads/verifies OBS bytes."""
    if not isinstance(backup_bucket, str) or not backup_bucket.strip():
        raise ValueError('An explicit backup bucket is required')
    directory = Path(directory)
    raw = (directory / 'manifest.json').read_bytes()
    record = json.loads(raw)
    if (record['status'] != 'READY' or record['schema_revision'] != '0006_image_jobs'
            or record['release'] != release
            or record['scope'] != resource_config['MYSQL_DATABASE'] + ' database only'
            or record['bucket'] != backup_bucket
            or record['restore_check_required'] is not True
            or _timestamp(record['started_at']) < _timestamp(snapshot['quiesced_at'])
            or _timestamp(record['dump_completed_at']) < _timestamp(record['started_at'])
            or record != json.loads((directory.parent / 'last-success.json').read_bytes())):
        raise ValueError('Fresh pre-activation backup does not match source')
    digest, size = hashlib.sha256(), 0
    with (directory / 'database.sql.gz').open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    if size == 0 or record['bytes'] != size or record['sha256'] != digest.hexdigest():
        raise ValueError('Local backup checksum mismatch')
    remote = snapshot['remote_backup']
    _fresh(remote['verified_at'], _timestamp(snapshot['captured_at']))
    for key in ('bucket', 'object_prefix', 'schema_revision', 'release', 'sha256', 'bytes'):
        if remote[key] != record[key]:
            raise ValueError('OBS readback does not match local backup')
    if not isinstance(record['object_prefix'], str) or not record['object_prefix'].startswith('mysql/'):
        raise ValueError('Unexpected backup object prefix')
    return hashlib.sha256(raw).hexdigest()


def activation_verifier(collector, resource_config, operation_id, release, backup_directory, *, backup_bucket):
    """Build the live verifier required by initial activation.

    collector() must itself perform the reads, including OBS download/checksum.
    It must not reload a historical report and simply refresh its timestamps.
    Changed boot/resource identities between calls require reconciliation.
    """
    previous = None
    def verify():
        nonlocal previous
        snapshot = collector()
        binding = validate_isolation(snapshot, resource_config, operation_id)
        backup_hash = verify_backup(backup_directory, release, resource_config, snapshot,
                                    backup_bucket=backup_bucket)
        identity = dict(namespace_uid=snapshot['namespace_uid'],
            workloads={name: value['uid'] for name, value in snapshot['workloads'].items()},
            cleaner_uid=snapshot['cleaner']['uid'],
            boot_ids={name: value['boot_id'] for name, value in snapshot['nodes'].items()},
            quiesced_at=snapshot['quiesced_at'], backup_sha256=backup_hash)
        if previous is not None and previous != identity:
            raise ValueError('Isolation identity changed during activation')
        previous = identity
        data = json.dumps(snapshot, sort_keys=True, separators=(',', ':')).encode()
        return dict(environment_id=resource_config['JOBS_ENVIRONMENT_ID'], binding=binding,
                    operation_id=operation_id, evidence_sha256=hashlib.sha256(data).hexdigest(),
                    backup_manifest_sha256=backup_hash)
    return verify
