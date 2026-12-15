import copy
import io
import json
import stat
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.pool import NullPool
from file_platform.jobs import resource_binding
from ops.deploy import scheduled_backup as s


@pytest.fixture
def config(tmp_path):
    resources = dict(JOBS_ENVIRONMENT_ID='production', MYSQL_HOST='mysql', MYSQL_PORT='3306',
        MYSQL_DATABASE='file_platform', JOBS_REDIS_HOST='queue',
        OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com', OBS_BUCKET='business',
        JOBS_CLUSTER_ID='cluster-id', POD_NAMESPACE='file-platform')
    return dict(resource_config=resources, binding=resource_binding(resources),
        mysql=dict(host='forwarded-mysql', port=3306, database='file_platform',
                   user='filemaintenance', password_file=str(tmp_path / 'password')),
        release='registry/api@sha256:' + 'a' * 64, backup_bucket=s.BACKUP_BUCKET,
        directory=str(tmp_path), obs_read_credentials=str(tmp_path / 'read.json'))


def test_valid_fixed_target(config):
    s.validate_config(config)


@pytest.mark.parametrize('field,value', [('POD_NAMESPACE', 'auth-check-12345678'),
    ('MYSQL_DATABASE', 'test_auth'), ('MYSQL_HOST', 'other-db'), ('MYSQL_PORT', '3307'),
    ('OBS_ENDPOINT', 'https://other.example'), ('OBS_BUCKET', s.BACKUP_BUCKET)])
def test_unsupported_target_rejected_even_with_matching_digest(config, field, value):
    config['resource_config'][field] = value
    config['binding'] = resource_binding(config['resource_config'])
    with pytest.raises(ValueError): s.validate_config(config)


@pytest.mark.parametrize('change', ['bucket', 'binding', 'user', 'database', 'port', 'path', 'extra'])
def test_config_rejects_unsafe_inputs(config, change):
    if change == 'bucket': config['backup_bucket'] = 'other-backup'
    if change == 'binding': config['binding'] = 'wrong'
    if change == 'user': config['mysql']['user'] = 'root'
    if change == 'database': config['mysql']['database'] = 'other'
    if change == 'port': config['mysql']['port'] = True
    if change == 'path': config['mysql']['password_file'] = 'relative'
    if change == 'extra': config['command'] = 'arbitrary'
    with pytest.raises(ValueError): s.validate_config(config)


def info(mode, uid=0):
    return SimpleNamespace(st_mode=mode, st_uid=uid)


class PrivateStream(io.BytesIO):
    def fileno(self):
        return 10


@pytest.mark.parametrize('failure', [None, 'symlink', 'owner', 'permissions', 'large', 'parent'])
def test_private_file_no_follow_and_permissions(tmp_path, failure):
    path = tmp_path / 'config.json'
    file_info = info(stat.S_IFREG | 0o600)
    if failure == 'symlink': file_info = info(stat.S_IFLNK | 0o600)
    if failure == 'owner': file_info.st_uid = 1000
    if failure == 'permissions': file_info.st_mode = stat.S_IFREG | 0o644
    parent_info = info((stat.S_IFLNK if failure == 'parent' else stat.S_IFDIR) | 0o755)
    payload = b'x' * (17 if failure == 'large' else 2)
    with patch.object(s.os, 'O_NOFOLLOW', 0x20000, create=True), \
            patch.object(Path, 'lstat', return_value=parent_info), \
            patch.object(s.os, 'open', return_value=10) as opened, \
            patch.object(s.os, 'fdopen', return_value=PrivateStream(payload)), \
            patch.object(s.os, 'fstat', return_value=file_info):
        if failure:
            with pytest.raises(ValueError): s.private_file(str(path), limit=16)
        else:
            assert s.private_file(str(path), limit=16) == payload
            assert opened.call_args.args[1] & s.os.O_NOFOLLOW
        if failure == 'parent': opened.assert_not_called()


def test_engine_uses_explicit_pymysql_deadlines(config):
    with patch.object(s, 'private_file', return_value=b'synthetic-secret\n'), \
            patch.object(s, 'create_engine') as create:
        s.make_engine(config)
    url = create.call_args.args[0]
    assert url.drivername == 'mysql+pymysql'
    assert url.password == 'synthetic-secret' and url.username == 'filemaintenance'
    assert create.call_args.kwargs == dict(poolclass=NullPool, hide_parameters=True,
        connect_args=dict(connect_timeout=3, read_timeout=3, write_timeout=3,
                          init_command="SET time_zone = '+00:00'"))


@pytest.fixture
def probes(config):
    manifest = dict(status='READY', bucket=s.BACKUP_BUCKET,
        object_prefix='mysql/2026/10/18/20261018T000000Z-' + 'a' * 32,
        bytes=4, sha256='b' * 64, completed_epoch=123,
        scope='file_platform database only', maintenance_receipt=dict(environment_id='production', binding=config['binding']))
    conn = Mock()
    conn.scalar.side_effect = ['file_platform', 'filemaintenance@%', 'server-id']
    deployment = dict(kind='Deployment', metadata=dict(namespace='file-platform', name='file-platform-api'),
        spec=dict(template=dict(spec=dict(containers=[dict(name='api', image=config['release'])],
            initContainers=[dict(name='check-schema', image=config['release'])]))))
    calls = []
    def run(command, request=None):
        calls.append((command, request))
        if 'get' in command: return copy.deepcopy(deployment)
        if 'exec' in command:
            return dict(request, schema_revision='0007_maintenance', maintenance_state='OPEN', ready=True)
        return {k: request[k] for k in ('sha256', 'bytes', 'manifest_sha256')}
    with patch.object(Path, 'lstat', return_value=info(stat.S_IFDIR | 0o700)), \
            patch.object(Path, 'stat', return_value=info(stat.S_IFREG | 0o755)), \
            patch.object(s.os, 'access', return_value=True), \
            patch.object(s, 'private_file', side_effect=lambda p: json.dumps(dict(ak=str(p), sk='synthetic')).encode()), \
            patch.object(s.m, '_transaction', return_value=nullcontext(conn)), \
            patch.object(s.m, '_control', return_value=dict(state='OPEN')) as control, \
            patch.object(s, '_read_json', return_value=(b'', manifest)), \
            patch.object(s, '_run', side_effect=run) as runner:
        yield SimpleNamespace(conn=conn, manifest=manifest, deployment=deployment,
            control=control, runner=runner, calls=calls, run=run)


def test_preflight_real_bound_probe_sequence(config, probes):
    s.preflight(Mock(), config)
    assert len(probes.calls) == 3
    assert probes.calls[1][1]['server_uuid'] == 'server-id'
    assert probes.calls[2][1]['bucket'] == s.BACKUP_BUCKET
    assert probes.calls[2][1]['credentials'] == config['obs_read_credentials']
    assert 'completed_epoch' not in probes.calls[2][1]


@pytest.mark.parametrize('failure', ['database', 'identity', 'state', 'image', 'api', 'obs', 'manifest', 'same_key'])
def test_preflight_rejects_actual_probe_failure(config, probes, failure):
    if failure == 'database': probes.conn.scalar.side_effect = ['other']
    if failure == 'identity': probes.conn.scalar.side_effect = ['file_platform', 'root@%']
    if failure == 'state': probes.control.return_value = dict(state='RECOVERY')
    if failure == 'image': probes.deployment['spec']['template']['spec']['containers'][0]['image'] = 'other'
    if failure == 'manifest': probes.manifest['bucket'] = 'business'
    if failure in ('api', 'obs'):
        def run(command, request=None):
            if (failure == 'api' and 'exec' in command) or (failure == 'obs' and command[0] == s.OBS_PYTHON):
                return {}
            return probes.run(command, request)
        probes.runner.side_effect = run
    if failure == 'same_key': s.private_file.side_effect = lambda p: b'{"ak":"same","sk":"synthetic"}'
    with pytest.raises((ValueError, RuntimeError)): s.preflight(Mock(), config)


@pytest.mark.parametrize('failure', [None, 'preflight', 'maintenance', 'config', 'dispose'])
def test_main_preflight_failure_never_begins_and_output_redacted(config, capsys, failure):
    engine = Mock()
    error = RuntimeError('synthetic-secret')
    with patch.object(s.sys, 'argv', ['scheduled_backup']), \
            patch.object(s.os, 'geteuid', return_value=0, create=True), \
            patch.object(s, 'load_config', return_value=config) as load, \
            patch.object(s, 'make_engine', return_value=engine), \
            patch.object(s, 'MaintenanceHealthCollector'), \
            patch('ops.deploy.initial_action_lock.exclusive_action', return_value=nullcontext()), \
            patch.object(s, 'backup_due', return_value=True), \
            patch.object(s, 'preflight') as preflight, \
            patch.object(s, 'run_scheduled_backup', return_value=dict(operation_id='operation')) as schedule:
        if failure == 'config': load.side_effect = error
        if failure == 'preflight': preflight.side_effect = error
        if failure == 'maintenance': schedule.side_effect = error
        if failure == 'dispose': engine.dispose.side_effect = error
        assert s.main() == (1 if failure in ('config', 'preflight', 'maintenance') else 0)
        if failure in ('config', 'preflight'): schedule.assert_not_called()
        else: schedule.assert_called_once()
    output = capsys.readouterr()
    assert 'synthetic-secret' not in output.out + output.err
    record = json.loads(output.out)
    if failure in ('config', 'preflight'): assert record['phase'] == 'PREFLIGHT'
    if failure == 'maintenance': assert record['phase'] == 'MAINTENANCE'
    if failure != 'config': engine.dispose.assert_called_once()


@pytest.mark.parametrize('failure', ['exit', 'size', 'json', 'timeout'])
def test_run_fails_closed(failure):
    response = SimpleNamespace(returncode=int(failure == 'exit'), stdout='{}', stderr='synthetic-secret')
    if failure == 'size': response.stdout = 'x' * 65537
    if failure == 'json': response.stdout = 'invalid'
    with patch.object(s.subprocess, 'run', return_value=response) as run:
        if failure == 'timeout': run.side_effect = TimeoutError()
        with pytest.raises((RuntimeError, ValueError, TimeoutError)): s._run(['probe'])
        assert run.call_args.kwargs['timeout'] == 30
        assert run.call_args.kwargs['shell'] is False


@pytest.mark.parametrize('failure', [None, 'server', 'schema', 'binding', 'state', 'ready'])
def test_open_probe_checks_actual_database_and_readiness(config, monkeypatch, capsys, failure):
    from file_platform import config as database_config, database, jobs
    expected = dict(environment_id='production', binding=config['binding'], server_uuid='server-id')
    conn = Mock()
    conn.scalar.side_effect = ['wrong' if failure == 'server' else 'server-id',
        '0006_image_jobs' if failure == 'schema' else '0007_maintenance']
    conn.execute.return_value.mappings.return_value.one.return_value = dict(
        binding='wrong' if failure == 'binding' else config['binding'],
        state='RECOVERY' if failure == 'state' else 'OPEN')
    engine = Mock()
    engine.connect.return_value.execution_options.return_value = nullcontext(conn)
    response = Mock(status=200)
    response.read.return_value = b'{}' if failure == 'ready' else b'{"status":"ready"}'
    for key, value in dict(MAINTENANCE_ENABLED='1', JOBS_ENVIRONMENT_ID='production',
        JOBS_ENVIRONMENT_BINDING=config['binding'], POD_NAMESPACE='file-platform').items():
        monkeypatch.setenv(key, value)
    with patch.object(s.sys, 'stdin', io.StringIO(json.dumps(expected))), \
            patch.object(database_config.DatabaseSettings, 'from_env'), \
            patch.object(database, 'create_database', return_value=engine), \
            patch.object(jobs, 'environment_binding', return_value=config['binding']), \
            patch('urllib.request.urlopen', return_value=nullcontext(response)) as urlopen:
        if failure:
            with pytest.raises(RuntimeError): exec(s.OPEN_PROBE, {})
        else:
            exec(s.OPEN_PROBE, {})
            assert json.loads(capsys.readouterr().out) == dict(expected,
                schema_revision='0007_maintenance', maintenance_state='OPEN', ready=True)
        if failure in ('server', 'schema', 'binding', 'state'): urlopen.assert_not_called()
    engine.dispose.assert_called_once()
from datetime import datetime, timezone

@pytest.mark.parametrize('now,completed,due', [
    ('2026-11-15T18:59:59+00:00','2026-11-14T19:00:00+00:00',False),
    ('2026-11-15T19:00:00+00:00','2026-11-14T19:00:00+00:00',True),
    ('2026-11-15T19:00:00+00:00','2026-11-15T19:00:00+00:00',False),
    ('2026-11-18T00:00:00+00:00','2026-11-14T19:00:00+00:00',True),
])
def test_daily_due_boundary(now, completed, due):
    stamp = datetime.fromisoformat(completed)
    manifest = dict(completed_epoch=stamp.timestamp(), started_at=stamp.isoformat())
    assert s.backup_due(manifest, now=datetime.fromisoformat(now)) is due

@pytest.mark.parametrize('value', [True, None, 'bad', float('nan'), float('inf'), -1, 999999999999])
def test_due_rejects_untrusted_time(value):
    with pytest.raises(ValueError):
        s.backup_due(dict(completed_epoch=value, started_at='2026-11-15T00:00:00+00:00'),
                     now=datetime(2026,11,15,tzinfo=timezone.utc))

@pytest.mark.parametrize('change', ['environment', 'binding', 'server', 'scope', 'isolated'])
def test_preflight_rejects_foreign_source(config, probes, change):
    if change == 'environment': probes.manifest['maintenance_receipt']['environment_id'] = 'foreign'
    if change == 'binding': probes.manifest['maintenance_receipt']['binding'] = 'foreign'
    if change == 'server': probes.manifest['source_server_uuid'] = 'foreign'
    if change == 'scope': probes.manifest['scope'] = 'other database only'
    if change == 'isolated': probes.manifest['isolated_namespace'] = 'test'
    with pytest.raises(ValueError, match='source environment'): s.preflight(Mock(), config)


def test_not_due_main_skips_without_maintenance(config, capsys):
    with patch.object(s.sys, 'argv', ['scheduled_backup']), \
            patch.object(s.os, 'geteuid', return_value=0, create=True), \
            patch.object(s, 'load_config', return_value=config), \
            patch.object(s, 'make_engine'), \
            patch.object(s, 'MaintenanceHealthCollector'), \
            patch('ops.deploy.initial_action_lock.exclusive_action', return_value=nullcontext()), \
            patch.object(s, 'preflight', return_value={}), \
            patch.object(s, 'backup_due', return_value=False), \
            patch.object(s, 'run_scheduled_backup') as run:
        assert s.main() == 0
        run.assert_not_called()
    assert json.loads(capsys.readouterr().out) == dict(status='SKIPPED', reason='NOT_DUE')


def test_local_completion_cannot_refresh_old_remote_start():
    now = datetime(2026,11,15,20,tzinfo=timezone.utc)
    assert s.backup_due(dict(completed_epoch=now.timestamp(),
        started_at='2026-11-14T19:00:00+00:00'), now=now)
