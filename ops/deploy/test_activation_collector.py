from unittest.mock import patch
from unittest.mock import Mock
from types import SimpleNamespace
from datetime import datetime, timezone
import hashlib
import json
from copy import deepcopy

import pytest

from ops.deploy import activation_collector as c


@pytest.fixture
def collector(tmp_path):
    resources = dict(JOBS_ENVIRONMENT_ID='test', MYSQL_HOST='db', MYSQL_PORT='3306',
        MYSQL_DATABASE='test', JOBS_REDIS_HOST='redis', OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com',
        OBS_BUCKET='business', JOBS_CLUSTER_ID='cluster', POD_NAMESPACE='auth-check-aabbccdd')
    return c.ActivationCollector(resources, 'op', context='test-context', namespace_uid='ns-uid',
        inventory={'control': 'a', 'compute01': 'b', 'compute02': 'c'},
        known_hosts=tmp_path / 'known_hosts')


def test_cannot_be_used_as_activation_evidence(collector):
    with patch.object(collector, 'collect') as collect:
        with pytest.raises(RuntimeError, match='external request'):
            collector()
        collect.assert_not_called()


@pytest.mark.parametrize('runtimes',[0,1,2])
def test_only_exact_registered_job_runtime_can_be_exempted(isolated,runtimes):
    collector,report=isolated
    collector.quiesced_at=report['captured_at']
    collector._migration_job=Mock()
    collector._migration_job.validate.return_value=('migration-job','migration-pod','migration-runtime')
    report['migration_source']={}
    report['cluster']['jobs']['items']=[dict(metadata=dict(uid='migration-job'),status=dict(active=1))]
    report['cluster']['pods']['items']=[dict(metadata=dict(uid='migration-pod'),status=dict(phase='Running'))]
    runtime=dict(id='migration-runtime',labels={'io.kubernetes.pod.namespace':collector.namespace,
        'io.kubernetes.pod.uid':'migration-pod','io.kubernetes.container.name':'migration'})
    for role in list(report['nodes'])[:runtimes]:
        report['nodes'][role]['containers']['containers']=[runtime]
    if runtimes==1:
        assert collector._isolation(report)['old_pods']==[]
    else:
        with pytest.raises(ValueError,match='runtime missing or duplicated'):collector._isolation(report)


def test_similar_unbound_runtime_not_exempted(isolated):
    collector,report=isolated
    collector.quiesced_at=report['captured_at']
    collector._migration_job=Mock()
    collector._migration_job.validate.return_value=('job','pod','runtime')
    report['migration_source']={}
    report['nodes']['control']['containers']['containers']=[dict(id='runtime',labels={
        'io.kubernetes.pod.namespace':collector.namespace,'io.kubernetes.pod.uid':'other',
        'io.kubernetes.container.name':'migration'})]
    with pytest.raises(ValueError):collector._isolation(report)


def test_subprocess_failure_does_not_retry(collector):
    with patch.object(c.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='private')) as run:
        with pytest.raises(RuntimeError, match='Read-only probe failed'):
            collector.collect()
        assert run.call_count == 1


def test_namespace_identity_mismatch_stops_before_ssh(collector):
    with patch.object(collector, '_run', side_effect=['test-context', {'metadata': {'uid': 'cluster'}},
            {'metadata': {'uid': 'wrong'}}]), patch.object(collector, '_node') as node:
        with pytest.raises(ValueError, match='namespace identity'):
            collector.collect()
        node.assert_not_called()


def test_expired_deadline_never_runs(collector):
    collector.deadline = 0
    with patch.object(c.subprocess, 'run') as run:
        with pytest.raises(TimeoutError):
            collector._run(['kubectl'])
        run.assert_not_called()


def test_invalid_inventory_rejected(collector):
    with pytest.raises(ValueError, match='three distinct'):
        c.ActivationCollector(collector.resources, 'op', context='test', namespace_uid='uid',
            inventory={'control': 'a', 'compute01': 'a', 'compute02': 'c'}, known_hosts='unused')


def test_successful_audit_is_explicitly_incomplete_and_does_not_write(collector):
    namespace = {'metadata': {'uid': 'ns-uid'}}
    with patch.object(collector, '_run', side_effect=['test-context', {'metadata': {'uid': 'cluster'}},
            namespace, {'items': []}, {'items': []}, {'items': []}, {'items': []},
            {'schema_revision': '0006_image_jobs'}, 'ActiveState=inactive', namespace]), \
            patch.object(collector, '_node', return_value={'observed': True}) as node:
        result = collector.collect()
    assert result['activation_ready'] is False
    assert result['blockers']
    assert result['binding'] == collector.binding
    assert set(result['nodes']) == {'control', 'compute01', 'compute02'}
    assert node.call_count == 3
    assert list(collector.known_hosts.parent.iterdir()) == []


@pytest.mark.parametrize('namespace,pod,password,unit', [
    ('file-platform','mysql-0','/run/mysql-auth/root-password','file-platform-backup'),
    ('auth-check-aabbccdd','mysql-test','/run/auth/password','file-platform-backup-auth-check-aabbccdd'),
])
def test_collector_reads_fixed_database_and_schedule_targets(collector, namespace, pod, password, unit):
    collector.namespace = namespace
    ns = {'metadata': {'uid': 'ns-uid'}}
    with patch.object(collector, '_run', side_effect=['test-context', {'metadata': {'uid': 'cluster'}},
            ns, {'items': []}, {'items': []}, {'items': []}, {'items': []}, {}, '', ns]) as run, \
            patch.object(collector, '_node', return_value={}):
        collector.collect()
    sql = run.call_args_list[7].args[0]
    assert sql[sql.index('exec')+1] == pod
    assert password in sql[-1]
    units = run.call_args_list[8].args[0]
    assert units[2:4] == [unit+'.timer', unit+'.service']


def test_isolated_schedule_absence_is_accepted_but_active_unit_is_rejected(isolated):
    collector, report = isolated
    collector.quiesced_at = report['captured_at']
    unit = 'file-platform-backup-'+collector.namespace
    report['backup_units'] = '\n\n'.join('Id='+unit+suffix+'\nLoadState=not-found\nActiveState=inactive\nMainPID=0'
        for suffix in ('.timer','.service'))
    assert collector._isolation(report)['backup_timer_stopped'] is True
    report['backup_units'] = report['backup_units'].replace('ActiveState=inactive', 'ActiveState=active')
    with pytest.raises(ValueError, match='Backup timer'): collector._isolation(report)


@pytest.mark.parametrize('namespace,cgroup,expected', [
    ('file-platform', '0::/kubepods.slice/cri-containerd-'+ 'a'*64+'.scope\n', []),
    ('auth-check-aabbccdd', '0::/kubepods.slice/cri-containerd-'+ 'a'*64+'.scope\n', [42]),
    ('other', '0::/kubepods.slice/cri-containerd-'+ 'a'*64+'.scope\n', [42]),
    ('file-platform', '0::/system.slice/unknown.service\n', [42]),
    ('file-platform', '0::/kubepods.slice/cri-containerd-'+ 'a'*63+'.scope\n', [42]),
])
def test_isolated_process_filter_only_exempts_exact_formal_runtime(namespace, cgroup, expected):
    node = dict(processes=[dict(pid=42,cgroup=cgroup)], containers={'containers':[
        dict(id='a'*64, labels={'io.kubernetes.pod.namespace':namespace})]})
    assert [x['pid'] for x in c.writer_processes(node, 'auth-check-aabbccdd')] == expected
    assert c.writer_processes(node, 'file-platform') == node['processes']


def test_namespace_recreated_during_collection_rejected(collector):
    with patch.object(collector, '_run', side_effect=['test-context', {'metadata': {'uid': 'cluster'}},
            {'metadata': {'uid': 'ns-uid'}}, {}, {}, {}, {}, {}, '',
            {'metadata': {'uid': 'replacement'}}]), patch.object(collector, '_node', return_value={}):
        with pytest.raises(ValueError, match='Changed namespace identity'):
            collector.collect()


@pytest.fixture
def isolated(collector, tmp_path):
    collector.cluster_uid = 'cluster'
    collector.backup_directory = tmp_path / 'run'
    collector.backup_directory.mkdir()
    collector.release, collector.backup_bucket = 'old-release', 'backup'
    collector.business_credentials, collector.backup_credentials = 'business.json', 'backup.json'
    stamp = datetime.now(timezone.utc).isoformat()
    report = dict(cluster_namespace_uid='cluster', captured_at=stamp,
        database=dict(server_uuid='test-server', schema_revision='0006_image_jobs', migration_connection_valid=1, sessions=0, transactions=0, uploads=0, objects=0,
            running_jobs=0, uncertain_attempts=0, downloads=0, cleanup_history=0, live_objects=[],
            environments=[dict(id='test', binding=collector.binding, recovery_mode=0)]),
        nodes={role: dict(boot_id='00000000-0000-0000-0000-000000000001',
            containers={'containers':[]}, processes=[]) for role in collector.inventory},
        cluster=dict(deployments={'items':[dict(metadata=dict(name=name,uid=name,resourceVersion='1',generation=2),
            spec={'replicas':0}, status={'replicas':0,'observedGeneration':2})
            for name in ('file-platform-api','file-platform-worker','file-platform-dispatcher')]},
            cronjobs={'items':[dict(metadata=dict(name='file-platform-cleaner',uid='cleaner',resourceVersion='1'),spec={'suspend':True})]},
            jobs={'items':[]}, pods={'items':[]}),
        backup_units='Id=file-platform-backup-auth-check-aabbccdd.timer\nLoadState=not-found\nActiveState=inactive\nMainPID=0\n\n'
            'Id=file-platform-backup-auth-check-aabbccdd.service\nLoadState=not-found\nActiveState=inactive\nMainPID=0')
    collector.deadline = c.time.monotonic() + 60
    return collector, report


@pytest.mark.parametrize('field', ['sessions','transactions','uploads','objects','running_jobs',
    'uncertain_attempts','downloads','cleanup_history'])
def test_legacy_uncertainty_blocks_before_obs(isolated, field):
    collector, report = isolated
    report['database'][field] = 1
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe') as probe:
        with pytest.raises(ValueError, match='reconciliation'):
            collector.prepare()
        probe.assert_not_called()
    assert collector._prepared is None


def test_actual_object_readback_required_during_prepare(isolated):
    collector, report = isolated
    report['database']['live_objects'] = [dict(key='m2/objects/a/b/c', bytes=1, sha256='a'*64)]
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe', return_value=[]):
        with pytest.raises(ValueError, match='readback'):
            collector.prepare()
    assert collector._prepared is None


def test_missing_database_server_identity_cannot_prepare(isolated):
    collector, report = isolated
    report['database'].pop('server_uuid')
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe', return_value=[]):
        with pytest.raises(ValueError, match='server identity'):
            collector.prepare()
    assert collector._prepared is None


def test_database_replacement_after_prepare_refused_before_backup_read(isolated):
    collector, report = isolated
    with patch.object(collector, 'collect', side_effect=lambda: deepcopy(report)), patch.object(collector, '_probe', return_value=[]):
        collector.prepare()
        report['database']['server_uuid'] = 'replacement-server'
        with pytest.raises(ValueError, match='identity changed'):
            collector()


@pytest.mark.parametrize('source', [None, 'other-database'])
def test_backup_from_unbound_source_is_rejected(isolated, source):
    collector, report = isolated
    with patch.object(collector, 'collect', side_effect=lambda: deepcopy(report)), patch.object(collector, '_probe', return_value=[]):
        collector.prepare()
        (collector.backup_directory/'manifest.json').write_text(json.dumps({'source_server_uuid':source}))
        with pytest.raises(ValueError,match='Backup identity mismatch'):
            collector()


def test_prepare_backup_then_fresh_verifier(isolated):
    collector, report = isolated
    with patch.object(collector, 'collect', side_effect=lambda: deepcopy(report)), \
            patch.object(collector, '_probe', return_value=[]):
        collector.prepare()
    now = datetime.now(timezone.utc).isoformat()
    payload = b'local dump bytes'
    manifest = dict(source_server_uuid='test-server', status='READY', schema_revision='0006_image_jobs', release='old-release',
        scope='test database only', bucket='backup', restore_check_required=True, started_at=now,
        dump_completed_at=now, sha256=hashlib.sha256(payload).hexdigest(), bytes=len(payload),
        object_prefix='mysql/2026/10/18/20261018T000000Z-'+'a'*32)
    raw = json.dumps(manifest).encode()
    (collector.backup_directory / 'manifest.json').write_bytes(raw)
    (collector.backup_directory / 'database.sql.gz').write_bytes(payload)
    (collector.backup_directory.parent / 'last-success.json').write_bytes(raw)
    def obs(source, request):
        if source == c.LIVE_PROBE:
            return request['objects']
        return {k:request[k] for k in ('bytes','sha256','manifest_sha256')}
    with patch.object(collector, 'collect', side_effect=lambda: deepcopy(report)), patch.object(collector, '_probe', side_effect=obs) as probe:
        result = collector()
    assert probe.call_count == 2
    assert result['unresolved_external_requests'] == []
    assert 'network termination is not asserted' in result['semantic_reconciliation']
    assert result['remote_backup']['sha256'] == manifest['sha256']


def test_running_writer_rejected(isolated):
    collector, report = isolated
    report['cluster']['deployments']['items'][0]['status']['replicas'] = 1
    with patch.object(collector, 'collect', return_value=report):
        with pytest.raises(ValueError, match='not stopped'):
            collector.prepare()

@pytest.mark.parametrize('value', [True, False, 0, -1, 1.5, '12', None])
def test_binding_requires_positive_integer(isolated, value):
    collector, _ = isolated
    with pytest.raises(ValueError, match='positive integer'):
        collector.bind_migration_connection(value)


def test_binding_requires_prepare_and_cannot_be_replaced(isolated):
    collector, report = isolated
    with pytest.raises(ValueError, match='Prepare'):
        collector.bind_migration_connection(42)
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe', return_value=[]):
        collector.prepare()
    collector.bind_migration_connection(42)
    with pytest.raises(ValueError, match='already bound'):
        collector.bind_migration_connection(43)


def test_0007_rejected_before_prepare_but_allowed_after_binding(isolated):
    collector, report = isolated
    report['database']['schema_revision'] = '0007_maintenance'
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe', return_value=[]):
        with pytest.raises(ValueError, match='requires 0006'):
            collector.prepare()
        report['database']['schema_revision'] = '0006_image_jobs'
        collector.prepare()
    collector.bind_migration_connection(42)
    report['database']['schema_revision'] = '0007_maintenance'
    assert collector._isolation(report)['operation_id'] == 'op'
    report['database']['schema_revision'] = '0008_future'
    with pytest.raises(ValueError, match='requires 0006'):
        collector._isolation(report)


@pytest.mark.parametrize('valid', [0, None, True])
def test_missing_or_lost_lock_blocks_before_obs(isolated, valid):
    collector, report = isolated
    report['database']['migration_connection_valid'] = valid
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe') as probe:
        with pytest.raises(ValueError, match='schema lock lost'):
            collector.prepare()
        probe.assert_not_called()


@pytest.mark.parametrize('user,lock_id,extra,expected', [
    ('root', 42, [], (1, 0, 0)),
    ('root', None, [], (0, 1, 1)),
    ('root', 43, [], (0, 1, 1)),
    ('fileapp', 42, [], (0, 1, 1)),
    ('fileapi', 42, [], (0, 1, 1)),
    ('fileworker', 42, [], (0, 1, 1)),
    ('filecleaner', 42, [], (0, 1, 1)),
    ('filedispatcher', 42, [], (0, 1, 1)),
    ('root', 42, [(43, 'root')], (1, 1, 1)),
    ('root', 42, [(43, 'fileapi')], (1, 1, 1)),
])
def test_actual_sql_exempts_only_bound_nonbusiness_lock_holder(collector, user, lock_id, extra, expected):
    # Exercise the real predicates with SQLite's compatible SELECT/JSON syntax.
    # The MySQL connection/lock functions are controlled inputs, not live proof.
    import sqlite3
    db = sqlite3.connect(':memory:')
    db.execute("ATTACH DATABASE ':memory:' AS information_schema")
    db.executescript('CREATE TABLE information_schema.processlist (ID INTEGER, USER TEXT);'
        'CREATE TABLE information_schema.innodb_trx (trx_mysql_thread_id INTEGER);'
        'CREATE TABLE alembic_version(version_num TEXT);'
        "INSERT INTO alembic_version VALUES ('0006_image_jobs');"
        'CREATE TABLE upload_sessions(state TEXT);'
        'CREATE TABLE object_records(state TEXT, object_key TEXT, size INTEGER, sha256 TEXT);'
        'CREATE TABLE image_jobs(state TEXT); CREATE TABLE job_attempts(state TEXT);'
        'CREATE TABLE download_leases(expires_at TEXT); CREATE TABLE cleanup_events(id INTEGER);'
        'CREATE TABLE job_environments(id TEXT, binding TEXT, recovery_mode INTEGER);')
    class JsonArray:
        def step(self, value):
            pass
        def finalize(self):
            return '[]'
    db.create_aggregate('JSON_ARRAYAGG', 1, JsonArray)
    db.create_function('CONNECTION_ID', 0, lambda: 9)
    db.create_function('IS_USED_LOCK', 1, lambda name: lock_id if name == 'file-platform-schema-bootstrap' else None)
    db.create_function('UTC_TIMESTAMP', 0, lambda: '2026-10-19')
    rows = [(9, 'root'), (42, user)] + extra
    db.executemany('INSERT INTO information_schema.processlist VALUES (?,?)', rows)
    db.executemany('INSERT INTO information_schema.innodb_trx VALUES (?)', [(row[0],) for row in rows])
    collector._prepared = {}
    collector.bind_migration_connection(42)
    # SQLite exercises the session predicate; only the MySQL server variable is substituted.
    result = json.loads(db.execute(collector._database_sql().replace('@@server_uuid', "'test-server'")).fetchone()[0])
    assert tuple(result[key] for key in ('migration_connection_valid', 'sessions', 'transactions')) == expected
    assert type(result['migration_connection_valid']) is int
    # Without explicit binding even the legitimate lock holder is counted.
    collector._migration_connection_id = None
    result = json.loads(db.execute(collector._database_sql().replace('@@server_uuid', "'test-server'")).fetchone()[0])
    assert result['sessions'] == len(rows) - 1
    assert result['transactions'] == len(rows) - 1
    db.close()


def test_redis_jobs_runtime_uses_rendered_redis_container(isolated):
    collector, report = isolated
    report['cluster']['pods']['items'] = [dict(metadata=dict(uid='redis-pod', labels={'app':'redis-jobs'}),
        status={'phase':'Running'})]
    report['nodes']['compute02']['containers']['containers'] = [dict(id='redis-container', labels={
        'io.kubernetes.pod.namespace':collector.namespace, 'io.kubernetes.container.name':'redis'})]
    with patch.object(collector, 'collect', return_value=report), patch.object(collector, '_probe', return_value=[]):
        collector.prepare()
    report['nodes']['compute02']['containers']['containers'][0]['labels']['io.kubernetes.container.name'] = 'worker'
    with pytest.raises(ValueError, match='Old runtime'):
        collector._isolation(report)

@pytest.mark.parametrize('identity,expected', [
    ([42, '100', 'boot'], [43, 44, 45, 46]),
    ([42, '99', 'boot'], [42, 43, 44, 45, 46]),
    ([0, '', None], [42, 43, 44, 45, 46]),
])
def test_node_probe_excludes_only_exact_collector_not_other_writers(identity, expected, capsys):
    class ProcPath:
        def __init__(self, path):
            self.path = path
            self.name = path.rsplit('/', 1)[-1]
        def __truediv__(self, suffix):
            return ProcPath(self.path + '/' + suffix)
        def iterdir(self):
            return [ProcPath('/proc/' + str(pid)) for pid in (42, 43, 44, 45, 46, 99)]
        def read_text(self):
            if self.name == 'boot_id':
                return 'boot\n'
            if self.name == 'stat':
                return '42 (python with spaces) ' + ' '.join(['0'] * 19 + ['100'])
            return '0::/system.slice/a.service\n'
        def read_bytes(self):
            if '/44/' in self.path:
                return b'/opt/file-platform/backup/backup.py'
            if '/45/' in self.path:
                return b'/opt/file-platform-backup/backup.py'
            if '/46/' in self.path:
                return b'/root/auth-check-aabbccdd/ops/backup/backup.py'
            return b'python\0-m\0file_platform.operations'
    with patch('pathlib.Path', ProcPath), patch('os.getpid', return_value=99), \
            patch('sys.argv', ['probe', json.dumps(identity)]), \
            patch('subprocess.run', return_value=SimpleNamespace(stdout='{"containers":[]}')):
        exec(c.NODE_PROBE, {})
    result = json.loads(capsys.readouterr().out)
    assert [entry['pid'] for entry in result['processes']] == expected
    assert all(entry['cgroup'] for entry in result['processes'])


def test_node_probe_rejects_control_inventory_boot_mismatch():
    with patch('pathlib.Path.read_text', return_value='other-boot'), \
            patch('sys.argv', ['probe', json.dumps([42, '100', 'boot'])]):
        with pytest.raises(RuntimeError, match='control node'):
            exec(c.NODE_PROBE, {})

@pytest.mark.parametrize('payload,error', [(b'abc', None), (b'abd', 'mismatch'), (b'ab', 'mismatch'),
    (b'abcd', 'oversized')])
def test_live_probe_hashes_actual_stream_bytes(payload, error, capsys):
    from io import BytesIO
    from unittest.mock import Mock
    stream = BytesIO(payload)
    client = Mock()
    client.getObject.return_value = SimpleNamespace(status=200, body=SimpleNamespace(response=stream))
    obj = dict(key='m2/objects/a/b/c', bytes=3, sha256=hashlib.sha256(b'abc').hexdigest())
    scope = dict(client=client, request={'bucket':'business', 'objects':[obj]}, hashlib=hashlib, json=json)
    # Execute the production read/hash loop; credential loading has separate coverage.
    source = c.LIVE_PROBE[c.LIVE_PROBE.index('try:\n    results = []'):]
    if error:
        with pytest.raises(RuntimeError, match=error):
            exec(source, scope)
    else:
        exec(source, scope)
        assert json.loads(capsys.readouterr().out) == [obj]
    client.getObject.assert_called_once_with('business', obj['key'])
    client.close.assert_called_once()
    assert stream.closed
