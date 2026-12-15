"""Run only against an explicitly authorized disposable MySQL test database."""
import os
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import select, text, func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.models import (User, Team, Membership, AuthorizationScope, RoleBinding,
                                  SessionRecord, RolePermission, Role)
from file_platform.identity import active_session_user, has_scoped_permission, token_digest

pytestmark = pytest.mark.mysql
NOW = datetime(2026, 10, 11, 0, 0, tzinfo=timezone.utc)
NAIVE = NOW.replace(tzinfo=None)


@pytest.fixture(scope="module")
def engine():
    if os.environ.get("RUN_MYSQL_INTEGRATION") != "1":
        pytest.skip("Disposable MySQL integration database not enabled")
    settings = DatabaseSettings.from_env()
    if not settings.database.startswith("test_"):
        pytest.fail("Refusing to test against a non-test database")
    engine = create_database(settings)
    assert engine.dialect.name == "mysql"
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session
        session.rollback()


@pytest.fixture
def sample(db):
    user = User(username="Alice", display_name="Alice", password_hash="test-hash-not-a-password")
    other = User(username="Bob", display_name="Bob", password_hash="test-hash-not-a-password")
    a, b = Team(name="Team A"), Team(name="Team B")
    db.add_all([user, other, a, b]); db.flush()
    sa = AuthorizationScope(scope_type="TEAM", team_id=a.id)
    sb = AuthorizationScope(scope_type="TEAM", team_id=b.id)
    env = AuthorizationScope(scope_type="ENVIRONMENT", environment_key="test-environment")
    db.add_all([sa, sb, env, Membership(team_id=a.id, user_id=user.id)])
    db.flush()
    return user, other, a, b, sa, sb, env


def bind(db, user, scope, role="team_reader", scope_type=None):
    row = RoleBinding(user_id=user.id, role_id=role, scope_id=scope.id,
                      scope_type=scope_type or scope.scope_type, granted_by=user.id)
    db.add(row); db.flush()
    return row


def test_case_insensitive_login_identity(db, sample):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(User(username="ALICE", display_name="Duplicate", password_hash="test")); db.flush()


def test_duplicate_member_rejected(db, sample):
    user, _, a, *_ = sample
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Membership(team_id=a.id, user_id=user.id)); db.flush()


def test_unknown_member_user_rejected(db, sample):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Membership(team_id=sample[2].id, user_id="missing-user")); db.flush()


@pytest.mark.parametrize("scope_type", ["PLATFORM", "TEAM", "ENVIRONMENT", "UNKNOWN"])
def test_scope_without_required_target_rejected(db, scope_type):
    with pytest.raises(OperationalError) as failure, db.begin_nested():
        db.add(AuthorizationScope(scope_type=scope_type)); db.flush()
    assert failure.value.orig.args[0] == 3819


def test_mixed_scope_targets_rejected(db, sample):
    with pytest.raises(OperationalError) as failure, db.begin_nested():
        db.add(AuthorizationScope(scope_type="TEAM", team_id=sample[3].id,
                                  environment_key="wrong")); db.flush()
    assert failure.value.orig.args[0] == 3819


def test_role_scope_type_mismatch_rejected(db, sample):
    user, _, _, _, sa, _, _ = sample
    with pytest.raises(IntegrityError), db.begin_nested():
        bind(db, user, sa, "ops_operator")


def test_scope_type_cannot_be_forged(db, sample):
    user, _, _, _, sa, _, _ = sample
    with pytest.raises(IntegrityError), db.begin_nested():
        bind(db, user, sa, "ops_operator", "ENVIRONMENT")


def test_duplicate_binding_rejected(db, sample):
    user, _, _, _, sa, _, _ = sample
    bind(db, user, sa)
    with pytest.raises(IntegrityError), db.begin_nested():
        bind(db, user, sa)


def test_exact_team_scope_and_download_not_implied(db, sample):
    user, _, _, _, sa, sb, _ = sample
    bind(db, user, sa)
    assert has_scoped_permission(db, user.id, "file.read_meta", sa.id)
    assert not has_scoped_permission(db, user.id, "file.download", sa.id)
    assert not has_scoped_permission(db, user.id, "file.read_meta", sb.id)
    assert not has_scoped_permission(db, user.id, "unknown.permission", sa.id)


def test_team_membership_required_even_with_binding(db, sample):
    user, _, _, _, _, sb, _ = sample
    bind(db, user, sb)
    assert not has_scoped_permission(db, user.id, "file.read_meta", sb.id)


@pytest.mark.parametrize("change", ["removed", "disabled", "archived", "binding_deleted"])
def test_revocation_is_seen_on_next_check(db, sample, change):
    user, _, a, _, sa, _, _ = sample
    binding = bind(db, user, sa)
    assert has_scoped_permission(db, user.id, "file.read_meta", sa.id)
    if change == "removed": db.get(Membership, (a.id, user.id)).status = "REMOVED"
    if change == "disabled": user.status = "DISABLED"
    if change == "archived": a.status = "ARCHIVED"
    if change == "binding_deleted": db.delete(binding)
    db.flush()
    assert not has_scoped_permission(db, user.id, "file.read_meta", sa.id)


def test_platform_admin_has_no_implicit_team_access(db, sample):
    user, _, _, _, sa, _, _ = sample
    platform = db.scalar(select(AuthorizationScope).where(AuthorizationScope.scope_type == "PLATFORM"))
    bind(db, user, platform, "platform_admin")
    assert has_scoped_permission(db, user.id, "iam.manage", platform.id)
    assert not has_scoped_permission(db, user.id, "file.read_meta", sa.id)


def test_file_admin_has_no_content_permissions(db):
    actions = set(db.scalars(select(RolePermission.permission_key).where(RolePermission.role_id == "file_admin")))
    assert not actions.intersection({"file.preview", "file.download"})


@pytest.mark.parametrize("reason", ["valid", "absolute_expired", "idle_expired", "revoked", "auth_changed", "disabled", "unknown_token"])
def test_session_validation(db, sample, reason):
    user = sample[0]
    token = "synthetic-session-token-for-integration-test"
    session = SessionRecord(user_id=user.id, token_hash=token_digest(token), auth_version=user.auth_version,
                            created_at=NAIVE-timedelta(hours=1), last_seen_at=NAIVE-timedelta(minutes=5),
                            expires_at=NAIVE+timedelta(hours=7))
    if reason == "absolute_expired": session.expires_at = NAIVE
    if reason == "idle_expired": session.last_seen_at = NAIVE-timedelta(minutes=30)
    if reason == "revoked": session.revoked_at = NAIVE
    if reason == "auth_changed": user.auth_version += 1
    if reason == "disabled": user.status = "DISABLED"
    db.add(session); db.flush()
    found = active_session_user(db, token if reason != "unknown_token" else "wrong-token", now=NOW)
    assert (found is not None) == (reason == "valid")
    assert session.token_hash != token
    assert len(session.token_hash) == 64


def test_session_time_constraint(db, sample):
    with pytest.raises(OperationalError) as failure, db.begin_nested():
        db.add(SessionRecord(user_id=sample[0].id, token_hash=token_digest("bad-times"), auth_version=1,
                             created_at=NAIVE, last_seen_at=NAIVE, expires_at=NAIVE)); db.flush()
    assert failure.value.orig.args[0] == 3819


def test_team_delete_requires_explicit_cleanup(db, sample):
    with pytest.raises(IntegrityError), db.begin_nested():
        db.delete(sample[2]); db.flush()


def test_migration_seed_and_version(db):
    assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0007_maintenance"
    assert db.scalar(select(func.count()).select_from(Role)) == 7
    assert db.scalar(text("SELECT @@session.time_zone")) == "+00:00"

@pytest.mark.parametrize('invalid', ['duplicate_personal', 'duplicate_team', 'both_owners', 'no_owner', 'bad_revision'])
def test_space_owner_shape_and_unique_constraints(db, sample, invalid):
    from file_platform.models import Space
    user, _, team, _, _, _, _ = sample
    db.add_all([Space(name='Personal', kind='PERSONAL', owner_user_id=user.id),
                Space(name='Team', kind='TEAM', team_id=team.id)])
    db.flush()
    values = {
        'duplicate_personal': dict(kind='PERSONAL', owner_user_id=user.id),
        'duplicate_team': dict(kind='TEAM', team_id=team.id),
        'both_owners': dict(kind='TEAM', owner_user_id=sample[1].id, team_id=sample[3].id),
        'no_owner': dict(kind='PERSONAL'),
        'bad_revision': dict(kind='PERSONAL', owner_user_id=sample[1].id, revision=0),
    }[invalid]
    with pytest.raises((IntegrityError, OperationalError)) as failure, db.begin_nested():
        db.add(Space(name='Rejected', **values)); db.flush()
    assert failure.value.orig.args[0] == (1062 if invalid.startswith("duplicate") else 3819)
