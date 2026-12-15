import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from ops.deploy import initial_activation as a


@pytest.fixture
def case(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from ops.deploy import initial_action_lock
    monkeypatch.setattr(initial_action_lock, 'exclusive_action', nullcontext)
    collector = a.ActivationCollector(
        dict(JOBS_ENVIRONMENT_ID='test', MYSQL_HOST='mysql', MYSQL_PORT='3306',
             MYSQL_DATABASE='file_platform', JOBS_REDIS_HOST='redis-jobs',
             OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com', OBS_BUCKET='business',
             JOBS_CLUSTER_ID='cluster', POD_NAMESPACE='file-platform'),
        'op', context='context', namespace_uid='uid',
        inventory={'control':'a','compute01':'b','compute02':'c'}, known_hosts=tmp_path/'hosts',
        backup_directory=tmp_path/'pending', release='m3', backup_bucket='backup')
    collector.prepare = MagicMock(return_value={'server_uuid':'12345678-1234-1234-1234-123456789abc','quiesced_at':'now'})
    engine = MagicMock()
    engine.pool = a.NullPool(lambda: None)
    engine.connect.return_value.__enter__.return_value.scalar.side_effect = ['file_platform','12345678-1234-1234-1234-123456789abc']
    return SimpleNamespace(collector=collector,engine=engine,root=tmp_path)


def invoke(case):
    return a.run_initial_activation(case.engine,case.collector,owner='owner',
        journal_directory=case.root,image='swr.cn-north-4.myhuaweicloud.com/file-platform/api@sha256:'+'a'*64,node='test-node')


def test_wrong_database_server_never_backs_up_or_migrates(case):
    case.engine.connect.return_value.__enter__.return_value.scalar.side_effect = ['file_platform','other']
    with patch.object(a.subprocess,'run') as backup, patch.object(a,'run_job') as activate:
        with pytest.raises(ValueError,match='observed database'): invoke(case)
        backup.assert_not_called(); activate.assert_not_called()
    assert not (case.root/'initial-parent-test.json').exists()


def test_restoration_intent_refuses_activation(case):
    (case.root/'initial-restore-test.json').write_text('{}')
    with pytest.raises(ValueError,match='restoration intent'):
        invoke(case)
    case.collector.prepare.assert_not_called()


def test_pooled_audit_sessions_refused_before_prepare(case):
    case.engine.pool = object()
    with pytest.raises(ValueError,match='NullPool'):
        invoke(case)
    case.collector.prepare.assert_not_called()


def test_backup_failure_retains_intent_and_refuses_replay(case):
    with patch.object(a.subprocess,'run',return_value=SimpleNamespace(returncode=1)) as backup, \
            patch.object(a,'run_job') as activate:
        with pytest.raises(RuntimeError,match='backup failed'): invoke(case)
        assert (case.root/'initial-parent-test.json').exists()
        with pytest.raises(ValueError,match='Prior parent intent'): invoke(case)
        assert backup.call_count == 1; activate.assert_not_called()


def test_sequence_binds_live_migration_connection_and_never_opens(case):
    run_id='20261019T080000Z-'+'a'*32
    def backup(args,**kwargs):
        assert (case.root/'initial-parent-test.json').exists()
        assert args[:2] == [a.OBS_PYTHON,a.BACKUP_SCRIPT]
        assert '--force' in args and kwargs['timeout']==600
        assert args[args.index('--context')+1]=='context'
        assert args[args.index('--expected-server-uuid')+1]=='12345678-1234-1234-1234-123456789abc'
        (case.root/'last-success.json').write_text(json.dumps({'object_prefix':'mysql/2026/10/19/'+run_id}))
        return SimpleNamespace(returncode=0)
    with patch.object(a.subprocess,'run',side_effect=backup), \
            patch.object(a,'activation_verifier',return_value='verifier'), \
            patch.object(a,'run_job',return_value={'status':'FROZEN'}) as activate:
        assert invoke(case)=={'status':'FROZEN'}
        assert activate.call_args.args==(case.collector,)
        assert activate.call_args.kwargs['verify']=='verifier'
        assert activate.call_args.kwargs['server_uuid']=='12345678-1234-1234-1234-123456789abc'
        assert case.collector.backup_directory == case.root/run_id
    assert json.loads((case.root/'initial-parent-test-result.json').read_text())['status']=='FROZEN'


def test_backup_timeout_never_invokes_migration(case):
    with patch.object(a.subprocess,'run',side_effect=a.subprocess.TimeoutExpired('backup',600)), \
            patch.object(a,'run_job') as activate:
        with pytest.raises(a.subprocess.TimeoutExpired): invoke(case)
        activate.assert_not_called()
    assert (case.root/'initial-parent-test.json').exists()


def test_invalid_backup_path_refuses_migration(case):
    (case.root/'last-success.json').write_text(json.dumps({'object_prefix':'../../elsewhere'}))
    with patch.object(a.subprocess,'run',return_value=SimpleNamespace(returncode=0)), \
            patch.object(a,'run_job') as activate:
        with pytest.raises(ValueError,match='Backup run identity'): invoke(case)
        activate.assert_not_called()


def test_isolated_backup_uses_pinned_program_and_namespace(case, monkeypatch):
    from pathlib import Path
    from ops.deploy import initial_activation_cli as cli
    ns = 'auth-check-1234abcd'
    case.collector.resources.update(POD_NAMESPACE=ns, MYSQL_DATABASE='test_auth')
    root = Path('/root/'+ns+'/backups')
    with patch.object(cli, 'private_directory') as directory, patch.object(cli, 'private_file') as program:
        command = a.backup_target(case.collector.resources, root)
    assert command == ['/root/'+ns+'/ops/backup/backup.py', '--isolated-namespace', ns]
    directory.assert_called_once_with(root)
    program.assert_called_once_with(command[0], limit=1024*1024)


@pytest.mark.parametrize('namespace,database,host,port', [
    ('auth-check-1234abcd','file_platform','mysql','3306'),
    ('file-platform','test_auth','mysql','3306'),
    ('other','test_auth','mysql','3306'),
    ('auth-check-1234abcd','test_auth','other','3306'),
    ('auth-check-1234abcd','test_auth','mysql','3307'),
])
def test_backup_target_rejects_cross_environment(case, namespace, database, host, port):
    case.collector.resources.update(POD_NAMESPACE=namespace, MYSQL_DATABASE=database,
                                   MYSQL_HOST=host, MYSQL_PORT=port)
    with pytest.raises(ValueError):
        a.backup_target(case.collector.resources, case.root)


def test_isolated_backup_rejects_directory_escape(case):
    from pathlib import Path
    case.collector.resources.update(POD_NAMESPACE='auth-check-1234abcd', MYSQL_DATABASE='test_auth')
    with pytest.raises(ValueError, match='own private run directory'):
        a.backup_target(case.collector.resources, Path('/root/auth-check-1234abcd/../backups'))


def test_isolated_parent_passes_target_to_backup_before_migration(case):
    ns = 'auth-check-1234abcd'
    case.collector.resources.update(POD_NAMESPACE=ns, MYSQL_DATABASE='test_auth')
    case.engine.connect.return_value.__enter__.return_value.scalar.side_effect = [
        'test_auth','12345678-1234-1234-1234-123456789abc']
    command = ['/root/'+ns+'/ops/backup/backup.py', '--isolated-namespace', ns]
    def backup(args, **kwargs):
        assert args[:4] == [a.OBS_PYTHON, *command]
        assert (case.root/'initial-parent-test.json').exists()
        return SimpleNamespace(returncode=1)
    with patch.object(a, 'backup_target', return_value=command, create=True) as target, \
            patch.object(a.subprocess, 'run', side_effect=backup) as child, \
            patch.object(a, 'run_job') as migration:
        with pytest.raises(RuntimeError, match='backup failed'): invoke(case)
        target.assert_called_once_with(case.collector.resources, case.root)
        child.assert_called_once()
        migration.assert_not_called()

