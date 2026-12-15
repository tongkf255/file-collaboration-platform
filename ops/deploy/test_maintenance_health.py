import hashlib
import io
import json
import stat
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy import maintenance_health as h


@pytest.fixture
def setup(tmp_path):
    config = dict(JOBS_ENVIRONMENT_ID='test', MYSQL_HOST='db', MYSQL_PORT='3306', MYSQL_DATABASE='test',
        JOBS_REDIS_HOST='queue', OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com',
        OBS_BUCKET='business', JOBS_CLUSTER_ID='cluster-id', POD_NAMESPACE='auth-check-aabbccdd')
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    binding = resource_binding(config)
    m.register(engine, 'test', binding)
    epoch = m.begin(engine, 'test', binding, 'op', 'owner')
    owned = engine, 'test', binding, 'op', 'owner', epoch
    m.freeze(*owned)
    backup = m.start_step(*owned, 'backup', 'backup')
    run_id = '20261018T000000Z-' + 'a'*32
    folder = tmp_path / run_id
    folder.mkdir()
    payload = b'dump'
    manifest = dict(status='READY', schema_revision='0007_maintenance', release='image', bucket='backup-bucket',
        maintenance_receipt=dict(environment_id='test', binding=binding, operation_id='op', owner='owner',
                                maintenance_epoch=epoch, step_id=backup),
        object_prefix='mysql/2026/10/18/' + run_id, bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
        restore_check_required=True, completed_epoch=123)
    raw = json.dumps(manifest).encode()
    (folder / 'manifest.json').write_bytes(raw)
    (tmp_path / 'last-success.json').write_bytes(raw)
    m.finish_step(*owned, backup, 'backup:' + run_id + ':sha256:' + hashlib.sha256(raw).hexdigest())
    step = m.start_step(*owned, 'verify', 'health')
    expected = dict(environment_id='test', binding=binding, operation_id='op', owner='owner', maintenance_epoch=epoch,
        step_id=step, schema_revision='0007_maintenance', maintenance_state='FROZEN')
    collector = h.MaintenanceHealthCollector(engine, config, tmp_path, 'image', 'backup-bucket', tmp_path / 'obs.json')
    yield collector, expected, owned, folder
    engine.dispose()


def reply(command, **kwargs):
    request = json.loads(kwargs['input'])
    assert kwargs['shell'] is False and 0 < kwargs['timeout'] <= 60
    if command[0] == 'kubectl':
        assert command[-1] == h.API_PROBE and 'exec' in command
        result = dict(request, ready=True)
    else:
        assert command[-1] == h.OBS_PROBE
        result = {k: request[k] for k in ('sha256', 'bytes', 'manifest_sha256')}
    return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr='')


def test_bound_actual_probe_sequence_and_safe_audit(setup, tmp_path):
    collector, expected, _, _ = setup
    with patch.object(h.subprocess, 'run', side_effect=reply) as run:
        assert collector(expected, timeout=60)['ready'] is True
        assert run.call_count == 2
    evidence = json.loads(next(tmp_path.glob('health-*.json')).read_bytes())
    assert 'credentials' not in json.dumps(evidence)
    assert evidence['backup_step_id'] and evidence['obs']['sha256']


def test_timeout_never_exceeds_budget_after_float_rounding(setup):
    collector, expected, _, _ = setup
    with patch.object(h.time, 'monotonic', return_value=4.001), \
            patch.object(h.subprocess, 'run', side_effect=reply):
        assert collector(expected, timeout=60)['ready'] is True


@pytest.mark.parametrize('failure', ['binding', 'namespace', 'manifest', 'owner', 'api', 'obs', 'timeout', 'late'])
def test_mismatch_never_returns_healthy(setup, failure):
    collector, expected, owned, folder = setup
    if failure == 'binding': expected['binding'] = 'bad'
    if failure == 'namespace': collector.resources['JOBS_ENVIRONMENT_ID'] = 'other'
    if failure == 'manifest': (folder / 'manifest.json').write_text('{}')
    if failure == 'owner': m.mark_reconcile(*owned, 'uncertain')
    def action(command, **kwargs):
        if failure == 'timeout': raise TimeoutError()
        response = reply(command, **kwargs)
        if failure == 'api' and command[0] == 'kubectl': response.stdout = '{}'
        if failure == 'obs' and command[0] != 'kubectl': response.stdout = '{}'
        if failure == 'late' and command[0] != 'kubectl':
            m.mark_reconcile(*owned, 'isolated')
            m.takeover(*owned, 'new-owner', 'verified isolation')
        return response
    with patch.object(h.subprocess, 'run', side_effect=action) as run:
        with pytest.raises((ValueError, RuntimeError, TimeoutError)): collector(expected, timeout=60)
        if failure in ('binding', 'namespace', 'manifest', 'owner'): run.assert_not_called()


@pytest.mark.parametrize('failure', [None, 'dump', 'manifest', 'credentials'])
def test_obs_script_reads_and_hashes_actual_streams(tmp_path, failure):
    payload = b'test backup bytes'
    remote = {'status': 'READY'}
    credentials = tmp_path / 'obs.json'
    credentials.write_text(json.dumps(dict(ak='synthetic-ak', sk='synthetic-sk')))
    request = dict(credentials=str(credentials), endpoint='https://obs.cn-north-4.myhuaweicloud.com',
        timeout=5, bucket='backup-bucket', prefix='mysql/test', bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(), manifest_sha256=hashlib.sha256(h._json_bytes(remote)).hexdigest())
    calls = []
    class Client:
        def __init__(self, **kwargs):
            assert kwargs['max_retry_count'] == 0
            self.context = SimpleNamespace(check_hostname=False)
        def getObject(self, bucket, key):
            calls.append(key)
            if key.endswith('manifest.json'):
                data = b'{}' if failure == 'manifest' else json.dumps(remote).encode()
            else: data = b'bad' if failure == 'dump' else payload
            return SimpleNamespace(status=200, body=SimpleNamespace(response=io.BytesIO(data)))
        def close(self): pass
    output = io.StringIO()
    mode = stat.S_IFREG | (0o644 if failure == 'credentials' else 0o600)
    with patch.dict(sys.modules, obs=SimpleNamespace(ObsClient=Client)):
        with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), patch.object(sys, 'stdout', output):
            with patch.object(h.os, 'O_NOFOLLOW', 0, create=True), patch.object(h.os, 'fstat', return_value=SimpleNamespace(st_mode=mode, st_uid=0)):
                if failure:
                    with pytest.raises(RuntimeError): exec(h.OBS_PROBE, {})
                else: exec(h.OBS_PROBE, {})
    if failure is None:
        assert json.loads(output.getvalue())['sha256'] == request['sha256']
        assert calls == ['mysql/test/manifest.json', 'mysql/test/database.sql.gz']
    if failure == 'credentials': assert calls == []


@pytest.mark.parametrize('failure', [None, 'epoch', 'schema', 'ready', 'binding'])
def test_api_script_queries_actual_control_and_schema(setup, failure):
    collector, expected, _, _ = setup
    with collector.engine.begin() as conn:
        conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32))'))
        conn.execute(text('INSERT INTO alembic_version VALUES (:version)'),
                     {'version': 'old' if failure == 'schema' else '0007_maintenance'})
    request = dict(expected, namespace=collector.namespace)
    if failure == 'epoch': request['maintenance_epoch'] += 1
    env = dict(collector.resources, MAINTENANCE_ENABLED='1', JOBS_ENVIRONMENT_BINDING=collector.binding)
    if failure == 'binding': env['MYSQL_DATABASE'] = 'other'
    class Response(io.BytesIO):
        status = 200
    output = io.StringIO()
    with patch.dict(h.os.environ, env):
        with patch('file_platform.config.DatabaseSettings.from_env', return_value=None):
            with patch('file_platform.database.create_database', return_value=collector.engine), patch.object(collector.engine, 'dispose'):
                with patch('urllib.request.urlopen', return_value=Response(json.dumps({'status': 'bad' if failure == 'ready' else 'ready'}).encode())):
                    with patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), patch.object(sys, 'stdout', output):
                        if failure:
                            with pytest.raises(RuntimeError): exec(h.API_PROBE, {})
                        else: exec(h.API_PROBE, {})
    if failure is None: assert json.loads(output.getvalue()) == dict(request, ready=True)
