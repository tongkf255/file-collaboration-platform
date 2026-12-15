"""Read-side identity gates; these do not replace file-level ACL checks."""
import hashlib
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from .models import User, SessionRecord, Team, Membership, AuthorizationScope, RoleBinding, RolePermission


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def active_session_user(db: Session, token: str, *, now: datetime, idle_timeout=timedelta(minutes=30)) -> User | None:
    if now.tzinfo is None or idle_timeout <= timedelta(0):
        raise ValueError("Use an aware timestamp and a positive idle timeout")
    instant = now.astimezone(timezone.utc).replace(tzinfo=None)
    if not token or len(token) > 512:
        return None
    row = db.execute(select(SessionRecord, User).join(User, SessionRecord.user_id == User.id)
                     .where(SessionRecord.token_hash == token_digest(token))
                     .execution_options(populate_existing=True)).first()
    if row is None:
        return None
    session, user = row
    if (user.deleted_at is not None or user.status != "ACTIVE" or session.revoked_at is not None
            or session.auth_version != user.auth_version or session.expires_at <= instant
            or session.last_seen_at + idle_timeout <= instant or session.created_at > instant):
        return None
    return user


def has_scoped_permission(db: Session, user_id: str, permission: str, scope_id: str) -> bool:
    """Check role action and exact scope, never grant file content access by itself.

    HTTP callers must first validate a session, and file handlers must additionally
    check resource ACLs and state. No platform-wide fallback or authorization cache.
    """
    user = db.get(User, user_id, populate_existing=True)
    scope = db.get(AuthorizationScope, scope_id, populate_existing=True)
    if user is None or user.deleted_at is not None or user.status != "ACTIVE" or scope is None:
        return False
    if scope.scope_type == "TEAM":
        team = db.get(Team, scope.team_id, populate_existing=True)
        member = db.get(Membership, (scope.team_id, user_id), populate_existing=True)
        if team is None or team.deleted_at is not None or team.status != "ACTIVE" or member is None or member.status != "ACTIVE":
            return False
    return db.execute(select(RoleBinding.user_id).join(RolePermission, RolePermission.role_id == RoleBinding.role_id)
                      .where(RoleBinding.user_id == user_id, RoleBinding.scope_id == scope_id,
                             RoleBinding.scope_type == scope.scope_type,
                             RolePermission.permission_key == permission).limit(1)).first() is not None
