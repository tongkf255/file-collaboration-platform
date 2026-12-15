"""Owner expiry fences database actions; it never proves remote work stopped."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select

from file_platform import maintenance as m


@pytest.fixture
def engine():
    engine = create_engine('sqlite://')
    m.metadata.create_all(engine, tables=m.tables)
    m.register(engine, 'test', 'isolated')
    yield engine
    engine.dispose()


def expire(engine):
    with engine.begin() as conn:
        conn.execute(m.environment_controls.update().values(
            owner_deadline=datetime(2000, 1, 1)))


def test_heartbeat_uses_database_clock_and_does_not_extend_drain(engine, monkeypatch):
    now = datetime(2026, 10, 23, 7)
    monkeypatch.setattr(m, '_now', lambda conn: now)
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    now += timedelta(seconds=10)
    m.heartbeat(engine, 'test', 'isolated', 'op', 'owner', epoch, ttl=60)
    with engine.connect() as conn:
        row = conn.execute(select(m.environment_controls)).mappings().one()
    assert row['owner_deadline'] == now + timedelta(seconds=60)
    assert row['drain_deadline'] == now + timedelta(seconds=290)


@pytest.mark.parametrize('action', ['freeze', 'heartbeat', 'start_step', 'finish_step', 'complete'])
def test_expired_owner_cannot_progress_or_reopen(engine, action):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    owned = engine, 'test', 'isolated', 'op', 'owner', epoch
    if action != 'freeze':
        m.freeze(*owned)
    step = m.start_step(*owned, 'verify', 'check') if action in ('finish_step', 'complete') else None
    if action == 'complete':
        m.finish_step(*owned, step, 'verified')
    expire(engine)
    extra = {'start_step': ('verify', 'new'), 'finish_step': (step, 'late')}.get(action, ())
    with pytest.raises(m.MaintenanceError):
        getattr(m, action)(*owned, *extra)
    with engine.connect() as conn:
        assert conn.scalar(select(m.environment_controls.c.state)) != 'OPEN'


def test_expired_owner_requires_reconciliation_and_fresh_epoch(engine):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    owned = engine, 'test', 'isolated', 'op', 'owner', epoch
    expire(engine)
    with pytest.raises(m.MaintenanceError):
        m.takeover(*owned, 'new', 'isolation')
    m.mark_reconcile(*owned, 'owner lost')
    with pytest.raises(m.MaintenanceError):
        m.heartbeat(*owned)
    newer = m.takeover(*owned, 'new', 'isolation')
    with pytest.raises(m.MaintenanceError):
        m.heartbeat(*owned)
    m.heartbeat(engine, 'test', 'isolated', 'op', 'new', newer)
    m.freeze(engine, 'test', 'isolated', 'op', 'new', newer)


@pytest.mark.parametrize('ttl', [0, -1, True, 1.5, 3601])
def test_heartbeat_rejects_invalid_ttl(engine, ttl):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    with pytest.raises(m.MaintenanceError):
        m.heartbeat(engine, 'test', 'isolated', 'op', 'owner', epoch, ttl=ttl)


@pytest.mark.parametrize('bad', ['binding', 'operation', 'owner', 'epoch'])
def test_heartbeat_rejects_wrong_identity(engine, bad):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    args = [engine, 'test', 'isolated', 'op', 'owner', epoch]
    args[{'binding': 2, 'operation': 3, 'owner': 4, 'epoch': 5}[bad]] = -1 if bad == 'epoch' else 'wrong'
    with pytest.raises(m.MaintenanceError):
        m.heartbeat(*args)


def test_missing_deadline_cannot_be_revived_by_heartbeat(engine):
    epoch = m.begin(engine, 'test', 'isolated', 'op', 'owner')
    with engine.begin() as conn:
        conn.execute(m.environment_controls.update().values(owner_deadline=None))
    with pytest.raises(m.MaintenanceError):
        m.heartbeat(engine, 'test', 'isolated', 'op', 'owner', epoch)
