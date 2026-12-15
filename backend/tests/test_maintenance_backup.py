import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select, text

from file_platform import maintenance as m
from file_platform.maintenance_backup import run_backup_step


@pytest.fixture
def frozen():
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32))'))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0007_maintenance')"))
    m.register(engine, 'test', 'binding')
    epoch = m.begin(engine, 'test', 'binding', 'op', 'owner')
    m.freeze(engine, 'test', 'binding', 'op', 'owner', epoch)
    yield engine, 'test', 'binding', 'op', 'owner', epoch
    engine.dispose()


def fake_backup(command, *, capture_output, text, timeout, check):
    from pathlib import Path
    receipt = json.loads(Path(command[command.index('--maintenance-receipt') + 1]).read_text())
    directory = Path(command[command.index('--directory') + 1])
    run_id = '20261017T120000Z-' + 'a' * 32
    folder = directory / run_id
    folder.mkdir()
    payload = b'compressed test dump'
    (folder / 'database.sql.gz').write_bytes(payload)
    record = dict(status='READY', schema_revision='0007_maintenance', release='deployed-release',
                  maintenance_receipt=receipt, sha256=hashlib.sha256(payload).hexdigest(),
                  bytes=len(payload), object_prefix='mysql/2026/10/17/' + run_id,
                  restore_check_required=True)
    (folder / 'manifest.json').write_text(json.dumps(record))
    (directory / 'last-success.json').write_text(json.dumps(record))
    return SimpleNamespace(returncode=0, stdout='BACKUP_READY ' + run_id + ' restore_check_required=true\n')


def test_backup_step_records_verified_result_and_never_replays(frozen, tmp_path):
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=fake_backup) as run:
        result = run_backup_step(*frozen, request_id='backup-1', directory=tmp_path, release='deployed-release')
        assert result['status'] == 'SUCCEEDED'
        with frozen[0].connect() as conn:
            assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
            assert conn.scalar(select(m.maintenance_steps.c.status)) == 'SUCCEEDED'
        with pytest.raises(m.MaintenanceError):
            run_backup_step(*frozen, request_id='backup-1', directory=tmp_path, release='deployed-release')
        assert run.call_count == 1


@pytest.mark.parametrize('postcheck_failure',[False,True])
def test_bound_target_passed_and_verified_before_finish(frozen,tmp_path,postcheck_failure):
    target=dict(context='trusted',server_uuid='a'*8+'-'+'b'*4+'-'+'c'*4+'-'+'d'*4+'-'+'e'*12,
        namespace='file-platform',bucket='backup-bucket',program='/opt/file-platform-backup/backup.py')
    calls=[]
    def check():
        calls.append('check')
        if postcheck_failure and len(calls)>1:raise ValueError('Source changed after backup')
    def backup(command,**kwargs):
        assert command[command.index('--context')+1]=='trusted'
        assert command[command.index('--expected-server-uuid')+1]==target['server_uuid']
        result=fake_backup(command,**kwargs)
        folder=next(p for p in tmp_path.iterdir() if p.is_dir())
        record=json.loads((folder/'manifest.json').read_text())
        record.update(source_server_uuid=target['server_uuid'],scope='file_platform database only',bucket=target['bucket'])
        for p in (folder/'manifest.json',tmp_path/'last-success.json'):p.write_text(json.dumps(record))
        calls.append('backup');return result
    with patch('file_platform.maintenance_backup.subprocess.run',side_effect=backup):
        if postcheck_failure:
            with pytest.raises(RuntimeError):run_backup_step(*frozen,request_id='bound',directory=tmp_path,release='deployed-release',target=target,check_target=check)
            with frozen[0].connect() as conn:
                assert conn.scalar(select(m.environment_controls.c.state))=='RECOVERY'
                assert conn.scalar(select(m.maintenance_steps.c.status))=='RUNNING'
        else:assert run_backup_step(*frozen,request_id='bound',directory=tmp_path,release='deployed-release',target=target,check_target=check)['status']=='SUCCEEDED'
    assert calls==['check','backup','check']


def test_bound_manifest_cannot_claim_other_database(frozen,tmp_path):
    target=dict(context='trusted',server_uuid='a'*8+'-'+'b'*4+'-'+'c'*4+'-'+'d'*4+'-'+'e'*12,
        namespace='file-platform',bucket='backup-bucket',program='/opt/file-platform-backup/backup.py')
    with patch('file_platform.maintenance_backup.subprocess.run',side_effect=fake_backup):
        with pytest.raises(RuntimeError):run_backup_step(*frozen,request_id='bound',directory=tmp_path,release='deployed-release',target=target,check_target=lambda:None)


@pytest.mark.parametrize('fault',['context_missing','program','namespace','no_verifier'])
def test_invalid_bound_target_never_starts(frozen,tmp_path,fault):
    target=dict(context='trusted',server_uuid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',namespace='file-platform',bucket='backup-bucket',program='/opt/file-platform-backup/backup.py')
    if fault=='context_missing':target['context']=''
    if fault=='program':target['program']='/tmp/untrusted.py'
    if fault=='namespace':target['namespace']='default'
    with patch('file_platform.maintenance_backup.subprocess.run') as run:
        with pytest.raises(ValueError):run_backup_step(*frozen,request_id='bad',directory=tmp_path,release='deployed-release',target=target,check_target=None if fault=='no_verifier' else lambda:None)
        run.assert_not_called()
    with frozen[0].connect() as conn:assert list(conn.execute(select(m.maintenance_steps)).all())==[]


def test_backup_has_bounded_lease_covering_child_timeout(frozen, tmp_path, monkeypatch):
    from datetime import timedelta
    with frozen[0].connect() as conn:
        now = [m._now(conn)]
    monkeypatch.setattr(m, '_now', lambda conn: now[0])
    def slow(command, **kwargs):
        now[0] += timedelta(seconds=600)
        return fake_backup(command, **kwargs)
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=slow):
        assert run_backup_step(*frozen, request_id='long-backup', directory=tmp_path,
                               release='deployed-release')['status'] == 'SUCCEEDED'


def test_backup_lease_cannot_extend_itself_while_child_hangs(frozen, tmp_path, monkeypatch):
    from datetime import timedelta
    with frozen[0].connect() as conn: now = [m._now(conn)]
    monkeypatch.setattr(m, '_now', lambda conn: now[0])
    def late(command, **kwargs):
        now[0] += timedelta(seconds=901)
        return fake_backup(command, **kwargs)
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=late):
        with pytest.raises(RuntimeError):
            run_backup_step(*frozen, request_id='late', directory=tmp_path, release='deployed-release')
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'


@pytest.mark.parametrize('failure', ['exit', 'timeout', 'output', 'checksum', 'receipt', 'last-success'])
def test_uncertain_backup_keeps_step_and_blocks_environment(frozen, tmp_path, failure):
    import subprocess
    def action(command, **kwargs):
        if failure == 'timeout': raise subprocess.TimeoutExpired('backup', 600)
        result = fake_backup(command, **kwargs)
        if failure == 'exit': result.returncode = 1
        if failure == 'output': result.stdout = 'BACKUP_SKIPPED_RECENT_SUCCESS'
        folder = next(path for path in tmp_path.iterdir() if path.name.startswith('2026'))
        if failure == 'checksum': (folder / 'database.sql.gz').write_bytes(b'corrupt')
        if failure == 'receipt':
            record = json.loads((folder / 'manifest.json').read_text())
            record['maintenance_receipt']['maintenance_epoch'] += 1
            (folder / 'manifest.json').write_text(json.dumps(record))
        if failure == 'last-success': (tmp_path / 'last-success.json').write_text('{}')
        return result
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=action), pytest.raises(RuntimeError):
        run_backup_step(*frozen, request_id='backup-1', directory=tmp_path, release='deployed-release')
    with frozen[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RUNNING'


def test_late_backup_result_cannot_complete_after_takeover(frozen, tmp_path):
    def action(command, **kwargs):
        result = fake_backup(command, **kwargs)
        m.mark_reconcile(*frozen, 'old process isolated')
        m.takeover(*frozen, 'replacement', 'verified isolation')
        return result
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=action), pytest.raises(RuntimeError):
        run_backup_step(*frozen, request_id='backup-1', directory=tmp_path, release='deployed-release')
    with frozen[0].connect() as conn:
        row = conn.execute(select(m.environment_controls)).mappings().one()
        assert row['owner'] == 'replacement'
        assert row['state'] == 'DRAINING'
        assert conn.scalar(select(m.maintenance_steps.c.status)) == 'RECONCILED'


@pytest.mark.parametrize('manifest_revision', ['0008_file_actions', '0007_maintenance'])
def test_0008_backup_requires_matching_actual_revision(frozen, tmp_path, manifest_revision):
    with frozen[0].begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num='0008_file_actions'"))
    def child(*args, **kwargs):
        result = fake_backup(*args, **kwargs)
        for path in [tmp_path / 'last-success.json', *tmp_path.glob('*/manifest.json')]:
            record = json.loads(path.read_text())
            record['schema_revision'] = manifest_revision
            path.write_text(json.dumps(record))
        return result
    with patch('file_platform.maintenance_backup.subprocess.run', side_effect=child):
        if manifest_revision == '0007_maintenance':
            with pytest.raises(RuntimeError):
                run_backup_step(*frozen, request_id='backup-8', directory=tmp_path, release='deployed-release')
        else:
            result = run_backup_step(*frozen, request_id='backup-8', directory=tmp_path, release='deployed-release')
            assert result['schema_revision'] == '0008_file_actions'
