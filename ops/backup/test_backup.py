import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('backup', Path(__file__).with_name('backup.py'))
backup = importlib.util.module_from_spec(spec)
if spec.loader and Path(spec.origin).exists():
    spec.loader.exec_module(backup)


class FakeOBS:
    def __init__(self, corrupt=False, fail=False):
        self.objects = {}
        self.corrupt, self.fail = corrupt, fail

    def putContent(self, bucket, key, content):
        self.objects[key] = content
        return SimpleNamespace(status=403 if self.fail else 200)

    def getObject(self, bucket, key):
        data = b'corrupt' if self.corrupt else self.objects[key]
        return SimpleNamespace(status=200, body=SimpleNamespace(response=io.BytesIO(data)))


class BackupTests(unittest.TestCase):
    def test_wrong_source_uuid_blocks_before_dump(self):
        expected = '11111111-2222-3333-4444-555555555555'
        with tempfile.TemporaryDirectory() as temp, patch.object(backup, 'maintenance_lock') as lock, \
                patch.object(backup.subprocess, 'Popen') as popen:
            lock.return_value.__enter__.return_value.query.return_value = 'different-server'
            with self.assertRaisesRegex(RuntimeError, 'server mismatch'):
                backup.export_database(Path(temp), expected_server_uuid=expected)
            popen.assert_not_called()

    def test_dump_command_checks_source_and_rejects_late_identity_change(self):
        expected = '11111111-2222-3333-4444-555555555555'
        for final_uuid in (expected, 'different-server'):
            with self.subTest(final_uuid=final_uuid), tempfile.TemporaryDirectory() as temp, \
                    patch.object(backup, 'maintenance_lock') as lock, \
                    patch.object(backup, 'KUBECTL', ['kubectl','--context','verified-context','-n','file-platform']), \
                    patch.object(backup.subprocess, 'Popen') as popen:
                lock.return_value.__enter__.return_value.query.side_effect = [expected,'0006_image_jobs','0',final_uuid]
                process = popen.return_value
                process.stdout = io.BytesIO(b'-- test SQL payload\n')
                process.wait.return_value = 0
                process.poll.return_value = 0
                if final_uuid == expected:
                    revision, path = backup.export_database(Path(temp), expected_server_uuid=expected)
                    self.assertEqual(revision, '0006_image_jobs')
                    self.assertTrue(path.is_file())
                else:
                    with self.assertRaisesRegex(RuntimeError,'server mismatch'):
                        backup.export_database(Path(temp), expected_server_uuid=expected)
                    self.assertFalse((Path(temp)/'database.sql.gz').exists())
                command = popen.call_args.args[0]
                self.assertEqual(command[:5], ['kubectl','--context','verified-context','-n','file-platform'])
                shell = command[-1]
                self.assertIn('SELECT @@server_uuid', shell)
                self.assertIn('test "$actual" = "'+expected+'"',shell)
                self.assertLess(shell.index('test "$actual"'),shell.index('exec mysqldump'))

    def test_expected_uuid_requires_explicit_context_before_any_io(self):
        with patch.object(backup.sys,'argv',['backup','--release','test','--expected-server-uuid',
                '11111111-2222-3333-4444-555555555555']), \
                patch.object(backup.subprocess,'Popen') as popen, \
                patch.object(backup.sys,'stderr',io.StringIO()):
            with self.assertRaises(SystemExit) as error: backup.main()
            self.assertEqual(error.exception.code,2)
            popen.assert_not_called()

    def test_isolated_target_rejects_non_test_namespace_before_any_io(self):
        for namespace in ('', 'file-platform', 'kube-system', 'auth-check-../../x', 'auth-check-'):
            with self.subTest(namespace=namespace), patch.object(backup.sys, 'argv',
                    ['backup', '--release', 'test', '--isolated-namespace', namespace]), \
                    patch.object(backup.subprocess, 'Popen') as popen, \
                    patch.object(backup.sys, 'stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    backup.main()
                self.assertEqual(raised.exception.code, 2)
                popen.assert_not_called()

    def test_isolated_target_never_uses_production_success_directory(self):
        production = Path('/root/backups/mysql/identity').resolve()
        self.assertEqual(backup.target_directory(None, None), production)
        isolated = backup.target_directory('auth-check-1234abcd', None)
        self.assertNotEqual(isolated, production)
        self.assertNotIn(production, isolated.parents)
        for target in (production, production / 'child'):
            with self.assertRaises(ValueError):
                backup.target_directory('auth-check-1234abcd', target)

    @staticmethod
    def receipt():
        return dict(environment_id='test', binding='a' * 64, operation_id='operation',
                    owner='owner', step_id='step', maintenance_epoch=2)

    def test_backup_receipt_required_before_dump_for_0007(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(backup, 'maintenance_lock') as lock, \
                patch.object(backup.subprocess, 'Popen') as popen:
            lock.return_value.__enter__.return_value.query.return_value = '0007_maintenance'
            with self.assertRaises(RuntimeError):
                backup.export_database(Path(temp))
            popen.assert_not_called()

    def test_receipt_rejects_invalid_or_stale_authority(self):
        from unittest.mock import Mock
        session = Mock()
        invalid = [None, {}, dict(self.receipt(), maintenance_epoch=True),
                   dict(self.receipt(), maintenance_epoch=0), dict(self.receipt(), owner=''),
                   dict(self.receipt(), extra='unexpected')]
        for receipt in invalid:
            with self.subTest(receipt=receipt), self.assertRaises(RuntimeError):
                backup.validate_backup_authority(session, '0007_maintenance', receipt)
        session.query.assert_not_called()
        for answer in ('0', '2', ''):
            session.query.return_value = answer
            with self.assertRaises(RuntimeError):
                backup.validate_backup_authority(session, '0007_maintenance', self.receipt())
        session.query.return_value = '1'
        receipt = dict(self.receipt(), owner="owner'; DROP TABLE users; --\\")
        backup.validate_backup_authority(session, '0007_maintenance', receipt)
        sql = session.query.call_args.args[0]
        self.assertNotIn(receipt['owner'], sql)
        self.assertIn(receipt['owner'].encode().hex(), sql)
        with self.assertRaises(RuntimeError):
            backup.validate_backup_authority(session, '0006_image_jobs', receipt)

    def test_revoked_backup_cannot_publish_manifest(self):
        from unittest.mock import Mock
        for fail_at in range(1, 6):
            client = FakeOBS()
            check = Mock(side_effect=[None] * (fail_at - 1) + [RuntimeError('revoked')])
            with self.subTest(fail_at=fail_at), self.assertRaises(RuntimeError):
                backup.publish(client, 'bucket', 'run', b'dump', {}, check_authority=check)
            self.assertNotIn('run/manifest.json', client.objects)
        # An already-sent manifest cannot be recalled by a later DB check.
        # The caller must not treat such an unknown result as a completed step.
        check = Mock(side_effect=[None] * 5 + [RuntimeError('revoked')])
        with self.assertRaises(RuntimeError):
            backup.publish(FakeOBS(), 'bucket', 'run', b'dump', {}, check_authority=check)

    def test_revoked_dump_keeps_partial_output(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(backup, 'maintenance_lock') as lock, \
                patch.object(backup.subprocess, 'Popen') as popen:
            lock.return_value.__enter__.return_value.query.side_effect = ['0007_maintenance', '1', '0', '0']
            process = popen.return_value
            process.stdout = io.BytesIO(b'-- database dump\n')
            process.wait.return_value = process.poll.return_value = 0
            with self.assertRaises(RuntimeError):
                backup.export_database(Path(temp), self.receipt())
            self.assertFalse((Path(temp) / 'database.sql.gz').exists())
            self.assertTrue((Path(temp) / 'database.sql.gz.partial').exists())

    def test_restore_publishes_only_after_cleanup_and_lock_check(self):
        # Execute only the real restore orchestration, without importing its
        # credential/download startup or invoking Kubernetes.
        import ast
        from contextlib import redirect_stdout
        from datetime import datetime, timezone
        import gzip
        script = Path(__file__).with_name('verify_restore.py').read_text()
        tree = ast.parse(script)
        start = next(i for i, node in enumerate(tree.body) if isinstance(node, ast.With))
        code = compile(ast.Module(body=tree.body[start:], type_ignores=[]), 'restore-orchestration', 'exec')
        for failure in (None, 'lock', 'cleanup'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / 'restore-verification.json'
                output.write_text('{"previous": true}')
                observations = []

                def kube(*args, **kwargs):
                    if args[0] == 'delete':
                        observations.append(output.read_text())
                        if failure == 'cleanup':
                            raise RuntimeError('cleanup failed')
                    if args[:2] == ('get', 'secret/mysql-auth'):
                        return b'{"data":{"root-password":"test"}}'
                    return b'{"spec":{"containers":[{"image":"test"}]}}'

                scope = {'maintenance_lock': backup.maintenance_lock,
                         'atomic_json': backup.atomic_json, 'validate_restore': backup.validate_restore,
                         'kube': kube, 'apply': lambda obj: None, 'snapshot': lambda *args: self.snapshot(),
                         'namespace': 'test-only', 'json': json, 'gzip': gzip,
                         'payload': gzip.compress(b'test'), 'datetime': datetime, 'timezone': timezone,
                         'state_path': Path(temp) / 'last-success.json',
                         'record': {'status': 'READY', 'schema_revision': '0002_spaces',
                                    'object_prefix': 'test', 'sha256': 'test'}}
                captured = io.StringIO()
                with patch.object(backup, 'MysqlSession') as session, redirect_stdout(captured):
                    session.return_value.query.side_effect = ['1', '0' if failure == 'lock' else '1']
                    if failure:
                        with self.assertRaises(RuntimeError):
                            exec(code, scope)
                    else:
                        exec(code, scope)
                self.assertEqual(observations, ['{"previous": true}'])
                if failure:
                    self.assertEqual(json.loads(output.read_text()), {'previous': True})
                    self.assertEqual(captured.getvalue(), '')
                else:
                    self.assertEqual(json.loads(output.read_text())['status'], 'RESTORE_VERIFIED')
                    self.assertIn('RESTORE_VERIFIED', captured.getvalue())
                session.return_value.close.assert_called_once()

    def test_export_accepts_only_reviewed_revisions(self):
        for revision in ['0001_identity', '0002_spaces', '0003_directory_admin', '0004_files', '0003_files', '', '0001_identity\n0002_spaces']:
            with self.subTest(revision=revision), tempfile.TemporaryDirectory() as temp:
                with patch.object(backup, 'maintenance_lock') as lock, patch.object(backup.subprocess, 'Popen') as popen:
                    lock.return_value.__enter__.return_value.query.side_effect = [revision, '0']
                    process = popen.return_value
                    process.stdout = io.BytesIO(b'-- database dump\n')
                    process.wait.return_value = 0
                    process.poll.return_value = 0
                    if revision in ['0001_identity', '0002_spaces', '0003_directory_admin', '0004_files']:
                        actual, target = backup.export_database(Path(temp))
                        self.assertEqual(actual, revision)
                        self.assertTrue(target.exists())
                    else:
                        with self.assertRaises(RuntimeError):
                            backup.export_database(Path(temp))
                        popen.assert_not_called()

    @staticmethod
    def snapshot(revision='0002_spaces'):
        tables = {'alembic_version', 'users', 'sessions', 'teams', 'memberships',
                  'authorization_scopes', 'roles', 'permissions', 'role_permissions', 'role_bindings'}
        if revision in ('0002_spaces', '0003_directory_admin', '0004_files'):
            tables |= {'spaces', 'audit_events'}
        if revision == '0004_files':
            tables |= {'space_quotas', 'files', 'upload_sessions', 'quota_reservations', 'object_records', 'file_versions', 'download_leases', 'cleanup_events', 'cleanup_cursors'}
        return {'revision': revision, 'tables': tables,
                'user_columns': {'id', 'must_change_password', 'deleted_at'}, 'team_columns': {'id', 'deleted_at'},
                'counts': {table: 3 for table in tables}, 'active_users': 2,
                'checksums': {table: '1234' for table in tables}}

    def test_restore_validation_supports_multiuser_m1_and_old_revision(self):
        for revision in ['0001_identity', '0002_spaces', '0003_directory_admin', '0004_files']:
            snapshot = self.snapshot(revision)
            backup.validate_restore({'status': 'READY', 'schema_revision': revision}, snapshot, snapshot)

    def test_restore_rejects_bad_schema_tables_counts_and_checksums(self):
        import copy
        baseline = self.snapshot()
        record = {'status': 'READY', 'schema_revision': '0002_spaces'}
        cases = [('revision', '0001_identity'), ('tables', baseline['tables'] - {'spaces'}),
                 ('user_columns', {'id'}), ('active_users', 1),
                 ('counts', dict(baseline['counts'], users=1)),
                 ('checksums', dict(baseline['checksums'], users='9999')),
                 ('checksums', dict(baseline['checksums'], users='NULL')),
                 ('checksums', {}), ('counts', {})]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                restored = copy.deepcopy(baseline)
                restored[key] = value
                with self.assertRaises(RuntimeError):
                    backup.validate_restore(record, restored, baseline)
        for invalid in [{'status': 'FAILED', 'schema_revision': '0002_spaces'},
                        {'status': 'READY', 'schema_revision': '0003_files'}]:
            with self.assertRaises(RuntimeError):
                backup.validate_restore(invalid, baseline, baseline)
        baseline['checksums']['users'] = 'NULL'
        with self.assertRaises(RuntimeError):
            backup.validate_restore(record, baseline, baseline)

    def test_lock_busy_rejects_and_closes_session(self):
        with patch.object(backup, 'MysqlSession') as session:
            session.return_value.query.return_value = '0'
            with self.assertRaises(RuntimeError):
                with backup.maintenance_lock():
                    self.fail('must not start dump')
            session.return_value.close.assert_called_once()

    def test_lock_loss_rejects_dump_and_closes_session(self):
        with patch.object(backup, 'MysqlSession') as session:
            session.return_value.query.side_effect = ['1', '0']
            with self.assertRaises(RuntimeError):
                with backup.maintenance_lock():
                    pass
            session.return_value.close.assert_called_once()

    def test_upload_download_integrity_and_manifest_last(self):
        client = FakeOBS()
        result = backup.publish(client, 'bucket', 'run', b'dump', {'schema_revision': '0001_identity'})
        self.assertEqual(result['status'], 'READY')
        self.assertEqual(list(client.objects)[-1], 'run/manifest.json')
        self.assertEqual(result['sha256'], hashlib.sha256(b'dump').hexdigest())
        self.assertTrue(result['restore_check_required'])

    def test_bad_download_never_publishes_ready_manifest(self):
        client = FakeOBS(corrupt=True)
        with self.assertRaises(RuntimeError):
            backup.publish(client, 'bucket', 'run', b'dump', {})
        self.assertNotIn('run/manifest.json', client.objects)

    def test_denied_upload_never_publishes_ready_manifest(self):
        client = FakeOBS(fail=True)
        with self.assertRaises(RuntimeError):
            backup.publish(client, 'bucket', 'run', b'dump', {})
        self.assertNotIn('run/manifest.json', client.objects)

    def test_skip_only_recent_verified_success_not_future_or_failed(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / 'success.json'
            self.assertFalse(backup.recent_success(state, 100000))
            for status, timestamp, expected in [('READY', 99999, True), ('FAILED', 99999, False), ('READY', 1, False), ('READY', 100001, False)]:
                state.write_text(json.dumps({'status': status, 'completed_epoch': timestamp}))
                self.assertEqual(backup.recent_success(state, 100000), expected)


if __name__ == '__main__':
    unittest.main()


def test_m4_restore_requires_coordination_tables_and_legacy_columns():
    import copy
    import pytest
    names = set(backup.REQUIRED_TABLES['0007_maintenance'])
    snapshot = dict(revision='0007_maintenance', tables=names,
        counts={name: 0 for name in names}, checksums={name: '0' for name in names},
        user_columns={'id', 'must_change_password', 'deleted_at'},
        team_columns={'id', 'deleted_at'}, active_users=0)
    record = dict(status='READY', schema_revision='0007_maintenance')
    backup.validate_restore(record, snapshot, snapshot)
    for name in ('environment_controls', 'maintenance_runs', 'environment_executions', 'maintenance_steps'):
        invalid = copy.deepcopy(snapshot)
        invalid['tables'].remove(name)
        with pytest.raises(RuntimeError): backup.validate_restore(record, invalid, snapshot)
    for key, value in (('user_columns', {'id'}), ('team_columns', {'id'})):
        invalid = copy.deepcopy(snapshot)
        invalid[key] = value
        with pytest.raises(RuntimeError): backup.validate_restore(record, invalid, snapshot)


def test_0008_backup_requires_maintenance_receipt():
    import pytest
    with pytest.raises(RuntimeError):
        backup.validate_backup_authority(None, '0008_file_actions', None)
    assert backup.REQUIRED_TABLES['0008_file_actions'] == backup.REQUIRED_TABLES['0007_maintenance']
