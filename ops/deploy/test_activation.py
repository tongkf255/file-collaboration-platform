from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

import pytest

from file_platform.jobs import RESOURCE_FIELDS, resource_binding
from ops.deploy.activation import activation_verifier, validate_isolation, verify_backup


@pytest.fixture
def evidence(tmp_path):
    now = datetime.now(timezone.utc)
    config = {key: 'test-value' for key in RESOURCE_FIELDS}
    config.update(JOBS_ENVIRONMENT_ID='test-env', MYSQL_DATABASE='test_db', POD_NAMESPACE='auth-check-12345678')
    snapshot = dict(environment_id='test-env', binding=resource_binding(config), operation_id='op',
        namespace=config['POD_NAMESPACE'], namespace_uid=uuid4().hex, cluster_id=config['JOBS_CLUSTER_ID'],
        captured_at=now.isoformat(), quiesced_at=(now - timedelta(minutes=2)).isoformat(),
        workloads={name: dict(uid=uuid4().hex, resource_version='1', generation=2,
            observed_generation=2, desired_replicas=0, actual_replicas=0)
            for name in ('file-platform-api', 'file-platform-worker', 'file-platform-dispatcher')},
        cleaner=dict(uid=uuid4().hex, resource_version='2', suspended=True, active_jobs=[]),
        nodes={name: dict(boot_id=str(uuid4()), checked_at=now.isoformat(), old_containers=[], old_processes=[])
            for name in ('control', 'compute01', 'compute02')}, old_pods=[],
        writer_database_sessions=[], writer_database_transactions=[], unresolved_external_requests=[],
        backup_timer_stopped=True, backup_service_processes=[])
    folder = tmp_path / 'backup'
    folder.mkdir()
    payload = b'actual local backup bytes'
    record = dict(status='READY', schema_revision='0006_image_jobs', release='old-release',
        scope='test_db database only', bucket='separate-backup-bucket', restore_check_required=True,
        started_at=(now - timedelta(minutes=1)).isoformat(), dump_completed_at=now.isoformat(),
        bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(), object_prefix='mysql/test/run')
    (folder / 'manifest.json').write_text(json.dumps(record))
    (tmp_path / 'last-success.json').write_text(json.dumps(record))
    (folder / 'database.sql.gz').write_bytes(payload)
    snapshot['remote_backup'] = dict(record, verified_at=now.isoformat())
    return config, snapshot, folder


def test_isolation_and_actual_backup_bytes_bound_to_same_source(evidence):
    config, snapshot, folder = evidence
    proof = activation_verifier(lambda: deepcopy(snapshot), config, 'op', 'old-release', folder,
                                backup_bucket='separate-backup-bucket')()
    assert proof['binding'] == resource_binding(config)
    assert len(proof['backup_manifest_sha256']) == 64


@pytest.mark.parametrize('field', ['old_pods', 'writer_database_sessions',
    'writer_database_transactions', 'unresolved_external_requests', 'backup_service_processes'])
def test_unresolved_external_activity_is_never_assumed_finished(evidence, field):
    config, snapshot, _ = evidence
    snapshot[field] = ['unknown']
    with pytest.raises(ValueError):
        validate_isolation(snapshot, config, 'op')


@pytest.mark.parametrize('failure', ['node-missing', 'old-container', 'stale', 'namespace',
    'old-process', 'cleaner-job', 'cron-running', 'replica', 'generation', 'timer-running'])
def test_incomplete_or_cross_environment_isolation_rejected(evidence, failure):
    config, snapshot, _ = evidence
    if failure == 'node-missing': del snapshot['nodes']['compute02']
    if failure == 'old-container': snapshot['nodes']['compute01']['old_containers'] = ['old']
    if failure == 'old-process': snapshot['nodes']['compute01']['old_processes'] = [1]
    if failure == 'stale': snapshot['captured_at'] = '2000-01-01T00:00:00+00:00'
    if failure == 'namespace': snapshot['namespace'] = 'file-platform'
    if failure == 'cleaner-job': snapshot['cleaner']['active_jobs'] = ['old']
    if failure == 'cron-running': snapshot['cleaner']['suspended'] = False
    if failure == 'replica': snapshot['workloads']['file-platform-api']['actual_replicas'] = 1
    if failure == 'generation': snapshot['workloads']['file-platform-api']['observed_generation'] = 1
    if failure == 'timer-running': snapshot['backup_timer_stopped'] = False
    with pytest.raises(ValueError):
        validate_isolation(snapshot, config, 'op')


@pytest.mark.parametrize('failure', ['local-corrupt', 'remote-corrupt', 'old-backup', 'wrong-release'])
def test_backup_evidence_is_checked_not_just_named(evidence, failure):
    config, snapshot, folder = evidence
    release = 'old-release'
    if failure == 'local-corrupt': (folder / 'database.sql.gz').write_bytes(b'bad')
    if failure == 'remote-corrupt': snapshot['remote_backup']['sha256'] = '0' * 64
    if failure == 'old-backup': snapshot['quiesced_at'] = snapshot['captured_at']
    if failure == 'wrong-release': release = 'candidate-release'
    with pytest.raises(ValueError):
        verify_backup(folder, release, config, snapshot, backup_bucket='separate-backup-bucket')


def test_reboot_between_live_observations_requires_reconciliation(evidence):
    config, snapshot, folder = evidence
    verifier = activation_verifier(lambda: deepcopy(snapshot), config, 'op', 'old-release', folder,
                                backup_bucket='separate-backup-bucket')
    verifier()
    snapshot['nodes']['compute01']['boot_id'] = str(uuid4())
    with pytest.raises(ValueError, match='identity changed'):
        verifier()


@pytest.mark.parametrize('backup_bucket', ['wrong-bucket', 'test-value', '', None])
def test_backup_bucket_must_match_explicit_backup_destination(evidence, backup_bucket):
    config, snapshot, folder = evidence
    assert config['OBS_BUCKET'] != snapshot['remote_backup']['bucket']
    with pytest.raises(ValueError):
        activation_verifier(lambda: deepcopy(snapshot), config, 'op', 'old-release', folder,
                            backup_bucket=backup_bucket)()
