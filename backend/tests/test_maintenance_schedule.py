from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from file_platform import maintenance as m
from file_platform import maintenance_schedule as schedule


@pytest.fixture
def opened():
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'binding')
    yield engine, 'test', 'binding'
    engine.dispose()


def backup(*owned, **kwargs):
    step = m.start_step(*owned, 'backup', kwargs['request_id'])
    m.finish_step(*owned, step, 'verified-backup')
    return {'status': 'SUCCEEDED', 'step_id': step, 'schema_revision': '0007_maintenance'}


def health(expected, *, timeout):
    assert 0 < timeout <= 60
    return dict(expected, ready=True, checks=dict(mysql=True, redis=True, obs=True, schema=True))


def invoke(opened, tmp_path, **kwargs):
    return schedule.run_scheduled_backup(*opened, directory=tmp_path, release='deployed',
        health_check=kwargs.pop('health_check', health), **kwargs)


def test_backup_then_bound_health_reopens(opened, tmp_path):
    with patch.object(schedule, 'run_backup_step', side_effect=backup) as run:
        result = invoke(opened, tmp_path)
        assert result['status'] == 'SUCCEEDED'
        assert run.call_count == 1
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'OPEN'
        assert list(conn.execute(select(m.maintenance_steps.c.kind, m.maintenance_steps.c.status))) == [
            ('backup', 'SUCCEEDED'), ('verify', 'SUCCEEDED')]
    assert len(list(tmp_path.glob('schedule-*-verify.json'))) == 1


@pytest.mark.parametrize('field', ['environment_id', 'binding', 'operation_id', 'owner',
    'maintenance_epoch', 'schema_revision', 'maintenance_state', 'ready', 'checks', 'extra'])
def test_invalid_health_never_reopens_or_replays(opened, tmp_path, field):
    def bad(expected, **kwargs):
        result = health(expected, **kwargs)
        result[field] = 'wrong'
        return result
    with patch.object(schedule, 'run_backup_step', side_effect=backup) as run:
        with pytest.raises(RuntimeError): invoke(opened, tmp_path, health_check=bad)
        with pytest.raises(m.MaintenanceError): invoke(opened, tmp_path)
        assert run.call_count == 1
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert list(conn.scalars(select(m.maintenance_steps.c.status))) == ['SUCCEEDED', 'RUNNING']


def test_active_execution_timeout_never_ignored(opened, tmp_path):
    m.admit(*opened, 'job', 'worker', ttl=1)
    with patch.object(schedule, 'run_backup_step') as run:
        with pytest.raises(RuntimeError):
            invoke(opened, tmp_path, drain_timeout=1, poll_interval=1, sleep=lambda _: None)
        run.assert_not_called()
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_executions.c.status)) == 'ACTIVE'
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'


def test_execution_can_drain(opened, tmp_path):
    execution = m.admit(*opened, 'job', 'worker')
    def sleep(_): m.finish(*opened, execution, 'worker')
    with patch.object(schedule, 'run_backup_step', side_effect=backup):
        assert invoke(opened, tmp_path, sleep=sleep)['status'] == 'SUCCEEDED'


def test_long_drain_and_backup_renew_without_background_heartbeat(opened, tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    now = [datetime(2026, 10, 23)]
    elapsed = [0]
    monkeypatch.setattr(m, '_now', lambda conn: now[0])
    execution = m.admit(*opened, 'job', 'worker', ttl=600)
    def sleep(seconds):
        now[0] += timedelta(seconds=seconds)
        elapsed[0] += seconds
        if elapsed[0] == 400: m.finish(*opened, execution, 'worker')
    def long_backup(*owned, **kwargs):
        now[0] += timedelta(seconds=600)
        elapsed[0] += 600
        return backup(*owned, **kwargs)
    with patch.object(schedule, 'run_backup_step', side_effect=long_backup):
        assert invoke(opened, tmp_path, drain_timeout=600, poll_interval=10,
                      sleep=sleep, monotonic=lambda: elapsed[0])['status'] == 'SUCCEEDED'


def test_failed_renewal_never_starts_backup_or_reopens(opened, tmp_path):
    with patch.object(m, 'heartbeat', side_effect=m.MaintenanceError('lost owner')):
        with patch.object(schedule, 'run_backup_step') as run:
            with pytest.raises(RuntimeError): invoke(opened, tmp_path)
            run.assert_not_called()
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'


def test_backup_timeout_no_verify(opened, tmp_path):
    def failed(*owned, **kwargs):
        m.start_step(*owned, 'backup', kwargs['request_id'])
        raise TimeoutError()
    with patch.object(schedule, 'run_backup_step', side_effect=failed) as run:
        with pytest.raises(RuntimeError): invoke(opened, tmp_path)
        assert run.call_count == 1
    with opened[0].connect() as conn:
        assert list(conn.scalars(select(m.maintenance_steps.c.kind))) == ['backup']


def test_late_health_after_takeover_rejected(opened, tmp_path):
    def late(expected, **kwargs):
        owned = (*opened, expected['operation_id'], expected['owner'], expected['maintenance_epoch'])
        m.mark_reconcile(*owned, 'old process isolated')
        m.takeover(*owned, 'replacement', 'verified isolation')
        return health(expected, **kwargs)
    with patch.object(schedule, 'run_backup_step', side_effect=backup):
        with pytest.raises(RuntimeError): invoke(opened, tmp_path, health_check=late)
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.owner)) == 'replacement'
        assert conn.scalar(select(m.environment_controls.c.state)) == 'DRAINING'


def test_health_exceeding_budget_rejected(opened, tmp_path):
    now = [0]
    def slow(expected, **kwargs):
        now[0] += 61
        return health(expected, **kwargs)
    with patch.object(schedule, 'run_backup_step', side_effect=backup):
        with pytest.raises(RuntimeError):
            invoke(opened, tmp_path, health_check=slow, monotonic=lambda: now[0])


@pytest.mark.parametrize('state', ['DRAINING', 'FROZEN', 'RECOVERY'])
def test_existing_maintenance_rejected_without_new_operation(opened, tmp_path, state):
    epoch = m.begin(*opened, 'existing', 'existing-owner')
    if state == 'FROZEN': m.freeze(*opened, 'existing', 'existing-owner', epoch)
    if state == 'RECOVERY': m.mark_reconcile(*opened, 'existing', 'existing-owner', epoch, 'inspect')
    with patch.object(schedule, 'run_backup_step') as run:
        with pytest.raises(m.MaintenanceError): invoke(opened, tmp_path)
        run.assert_not_called()
    with opened[0].connect() as conn:
        assert list(conn.scalars(select(m.maintenance_runs.c.operation_id))) == ['existing']


def test_health_audit_failure_blocks_reopen(opened, tmp_path):
    with patch.object(schedule, 'run_backup_step', side_effect=backup):
        with patch.object(schedule.os, 'open', side_effect=OSError('disk full')):
            with pytest.raises(RuntimeError): invoke(opened, tmp_path)
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'RECOVERY'
        assert list(conn.scalars(select(m.maintenance_steps.c.status))) == ['SUCCEEDED', 'RUNNING']


def test_database_loss_does_not_clear_frozen_state(opened, tmp_path):
    from sqlalchemy.exc import OperationalError
    def lost(*args, **kwargs): raise OperationalError('disconnected', None, Exception())
    with patch.object(schedule, 'run_backup_step', side_effect=backup):
        with patch.object(m, 'finish_step', side_effect=m.finish_step) as finish:
            original = m.finish_step.side_effect
            def finish_or_fail(*args):
                if args[-1] == 'verified-backup': return original(*args)
                return lost()
            finish.side_effect = finish_or_fail
            with patch.object(m, 'mark_reconcile', side_effect=lost):
                with pytest.raises(RuntimeError): invoke(opened, tmp_path)
    with opened[0].connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) == 'FROZEN'
        assert list(conn.scalars(select(m.maintenance_steps.c.status))) == ['SUCCEEDED', 'RUNNING']


def test_schedule_binds_health_to_verified_0008_backup(opened, tmp_path):
    def upgraded_backup(*args, **kwargs):
        return dict(backup(*args, **kwargs), schema_revision='0008_file_actions')
    def upgraded_health(expected, **kwargs):
        assert expected['schema_revision'] == '0008_file_actions'
        return health(expected, **kwargs)
    with patch.object(schedule, 'run_backup_step', side_effect=upgraded_backup):
        assert invoke(opened, tmp_path, health_check=upgraded_health)['status'] == 'SUCCEEDED'
