"""M1 identity administration and exact-scope space access."""
import json
from typing import Literal
from fastapi import APIRouter, Depends, Request, Response, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import select, delete, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .auth import (AuthError, SESSION_COOKIE, PREAUTH_COOKIE, cookie_token, check_csrf,
                   locked_session, clear_cookie, user_payload, now_utc)
from .identity import has_scoped_permission
from .models import (User, Team, Membership, AuthorizationScope, RoleBinding, Space,
                     AuditEvent, SessionRecord, normalize_username)
from .passwords import hash_password, verify_password

router = APIRouter(prefix='/api/v1', tags=['identity'])
RoleName = Literal['team_reader', 'team_collaborator', 'team_owner']


def denied():
    raise AuthError(403, 'forbidden', '没有操作权限')


def conflict():
    raise AuthError(409, 'conflict', '操作冲突：账号已存在、成员已存在或必须保留有效负责人')


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class CreateUser(Body):
    username: str
    display_name: str = Field(min_length=1, max_length=128)
    password: SecretStr

    @field_validator('username')
    @classmethod
    def username_valid(cls, value):
        normalize_username(value)
        return value

    @field_validator('display_name')
    @classmethod
    def nonblank(cls, value):
        if not value.strip(): raise ValueError('Empty name')
        return value.strip()

    @field_validator('password')
    @classmethod
    def password_valid(cls, value):
        if not 12 <= len(value.get_secret_value()) <= 128: raise ValueError('Invalid password')
        return value


class StatusBody(Body):
    status: Literal['ACTIVE', 'DISABLED']


class CreateTeam(Body):
    name: str = Field(min_length=1, max_length=128)
    owner_username: str

    @field_validator('name')
    @classmethod
    def nonblank(cls, value):
        if not value.strip(): raise ValueError('Empty name')
        return value.strip()


class AddMember(Body):
    username: str
    role_id: RoleName


class ChangeMember(Body):
    role_id: RoleName


class PasswordBody(Body):
    current_password: SecretStr
    new_password: SecretStr

    @field_validator('current_password')
    @classmethod
    def current_valid(cls, value):
        if not 1 <= len(value.get_secret_value()) <= 128: raise ValueError('Invalid password')
        return value

    @field_validator('new_password')
    @classmethod
    def new_valid(cls, value):
        if not 12 <= len(value.get_secret_value()) <= 128: raise ValueError('Invalid password')
        return value


def parse_body(model):
    async def dependency(request: Request):
        check_csrf(request, cookie_token(request, SESSION_COOKIE))
        if request.headers.get('content-type', '').split(';', 1)[0].strip() != 'application/json':
            raise AuthError(415, 'json_required', '请使用 JSON 请求')
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096: raise AuthError(413, 'request_too_large', '请求内容过大')
        try:
            return model.model_validate(json.loads(raw))
        except ValueError:
            raise AuthError(422, 'invalid_request', '请求格式不正确') from None
    return dependency


def transaction(request: Request):
    token = cookie_token(request, SESSION_COOKIE)
    if request.method != 'GET': check_csrf(request, token)
    try:
        with Session(request.app.state.database) as db, db.begin():
            # A stable shared lock precedes ALL M1 user/session locks. This small
            # project's IAM mutations are serialized, including user disable vs
            # owner changes. The first nonlocking read occurs after this lock.
            db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform').with_for_update())
            session, user, instant = locked_session(db, token, request.app.state.auth)
            if user.must_change_password and request.url.path != '/api/v1/auth/password':
                raise AuthError(403, 'password_change_required', '请先修改临时密码')
            session.last_seen_at = instant
            yield db, user
    except IntegrityError:
        conflict()


def platform(db, user, permission='iam.manage'):
    scope = db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform'))
    return scope is not None and has_scoped_permission(db, user.id, permission, scope.id)


def require_admin(db, user, permission='iam.manage'):
    if not platform(db, user, permission): denied()


def team_scope(db, team_id):
    return db.scalar(select(AuthorizationScope).where(AuthorizationScope.team_id == team_id))


def team_allowed(db, user, team_id, manage=False):
    team = db.get(Team, team_id)
    if team is None or team.deleted_at is not None: raise AuthError(404, 'not_found', '团队不存在')
    scope = team_scope(db, team_id)
    if team.status != 'ACTIVE': denied()
    if platform(db, user): return team
    member = db.get(Membership, (team_id, user.id))
    if member is None or member.status != 'ACTIVE': denied()
    if manage and (scope is None or not has_scoped_permission(db, user.id, 'team.manage_members', scope.id)): denied()
    return team


def audit(db, request, user, action, kind, target):
    db.add(AuditEvent(actor_id=user.id, action=action, target_type=kind,
                      target_id=target, request_id=request.state.request_id))


def user_view(user):
    return dict(user_payload(user), status=user.status)


def team_view(db, user, team):
    scope = team_scope(db, team.id)
    manage = team.status == 'ACTIVE' and (platform(db, user) or (scope is not None and has_scoped_permission(db, user.id, 'team.manage_members', scope.id)))
    return dict(id=team.id, name=team.name, status=team.status, can_manage_members=bool(manage))


def pagination(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    return limit, offset


def page(items, bounds):
    limit, offset = bounds
    return {'items': items[offset:offset+limit], 'total': len(items)}


def lookup_user(db, username):
    try: key = normalize_username(username)
    except ValueError: raise AuthError(422, 'invalid_request', '账号格式不正确') from None
    user = db.scalar(select(User).where(User.username_key == key))
    if user is None or user.deleted_at is not None or user.status != 'ACTIVE': raise AuthError(404, 'not_found', '有效账号不存在')
    return user


@router.get('/iam/context')
def context(tx=Depends(transaction, scope="function")):
    db, user = tx
    manage = platform(db, user)
    return dict(can_manage_users=manage, can_manage_teams=manage, can_read_audit=platform(db, user, 'audit.read'))


@router.get('/users')
def users(tx=Depends(transaction, scope="function"), bounds=Depends(pagination),
          search: str = Query('', max_length=64), active_only: bool = False):
    db, user = tx; require_admin(db, user)
    limit, offset = bounds
    filters = [User.deleted_at.is_(None)]
    if active_only: filters.append(User.status == 'ACTIVE')
    if search.strip(): filters.append(User.username_key.contains(search.strip().lower(), autoescape=True))
    return {"items": [user_view(x) for x in db.scalars(select(User).where(*filters).order_by(User.username_key).offset(offset).limit(limit))],
            "total": db.scalar(select(func.count()).select_from(User).where(*filters))}


@router.post('/users', status_code=201)
def create_user(request: Request, body=Depends(parse_body(CreateUser)), tx=Depends(transaction, scope="function")):
    db, actor = tx; require_admin(db, actor)
    user = User(username=body.username, display_name=body.display_name,
                password_hash=hash_password(body.password.get_secret_value()), must_change_password=True)
    db.add(user); db.flush()
    db.add(Space(name=user.display_name, kind='PERSONAL', owner_user_id=user.id))
    audit(db, request, actor, 'user.create', 'USER', user.id)
    return user_view(user)


def owner_ids(db, scope):
    return set(db.scalars(select(User.id).join(Membership, Membership.user_id == User.id)
        .join(RoleBinding, RoleBinding.user_id == User.id)
        .where(Membership.team_id == scope.team_id, Membership.status == 'ACTIVE', User.status == 'ACTIVE',
               RoleBinding.scope_id == scope.id, RoleBinding.role_id == 'team_owner')))


@router.patch('/users/{user_id}')
def set_status(user_id: str, request: Request, body=Depends(parse_body(StatusBody)), tx=Depends(transaction, scope="function")):
    db, actor = tx; require_admin(db, actor)
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None or user.deleted_at is not None: raise AuthError(404, 'not_found', '账号不存在')
    if body.status == 'DISABLED':
        if actor.id == user.id: conflict()
        for scope in db.scalars(select(AuthorizationScope).join(Team, AuthorizationScope.team_id == Team.id).where(Team.status == 'ACTIVE')):
            if owner_ids(db, scope) == {user.id}: conflict()
    if user.status != body.status:
        user.status = body.status; user.auth_version += 1
        audit(db, request, actor, 'user.status_change', 'USER', user.id)
    return user_view(user)


def ensure_no_retained_files(db, space_ids, user_id=None):
    from .models import File, FileVersion, ObjectRecord, UploadSession, ImageJob, JobAttempt
    retained = db.scalar(select(File.id).join(FileVersion,FileVersion.file_id==File.id).join(ObjectRecord,FileVersion.object_id==ObjectRecord.id).where(File.space_id.in_(space_ids),ObjectRecord.state!='DELETED').limit(1))
    pending = UploadSession.space_id.in_(space_ids)
    if user_id is not None: pending = pending | (UploadSession.user_id == user_id)
    pending = db.scalar(select(UploadSession.id).where(pending, UploadSession.state.in_(['CREATED','UPLOADING','VERIFYING'])).limit(1))
    job_scope = ImageJob.space_id.in_(space_ids)
    if user_id is not None: job_scope = job_scope | (ImageJob.created_by == user_id)
    active_job = db.scalar(select(ImageJob.id).where(job_scope, ImageJob.state.in_(['QUEUED','RUNNING'])).limit(1))
    retained_attempt = db.scalar(select(JobAttempt.id).join(ImageJob,JobAttempt.job_id==ImageJob.id)
        .join(ObjectRecord,JobAttempt.object_id==ObjectRecord.id).where(job_scope,ObjectRecord.state!='DELETED').limit(1))
    if retained or pending or active_job or retained_attempt:
        raise AuthError(409, 'files_retained', '仍有文件、未结束的上传或图片任务结果，请处理并等待清理完成后再删除')


@router.delete('/users/{user_id}', status_code=204)
def delete_user(user_id: str, request: Request, tx=Depends(transaction, scope="function")):
    db, actor = tx; require_admin(db, actor)
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None or user.deleted_at is not None: raise AuthError(404, 'not_found', '账号不存在')
    if user.id == actor.id: raise AuthError(409, 'self_delete', '不能删除当前登录账号')
    personal = list(db.scalars(select(Space.id).where(Space.owner_user_id == user.id)))
    ensure_no_retained_files(db, personal, user.id)
    for scope in db.scalars(select(AuthorizationScope).join(Team, AuthorizationScope.team_id == Team.id).where(Team.status == 'ACTIVE')):
        if owner_ids(db, scope) == {user.id}:
            raise AuthError(409, 'last_owner', '请先移交该账号负责的团队，或删除对应团队')
    team_ids = list(db.scalars(select(Membership.team_id).where(Membership.user_id == user.id, Membership.status == 'ACTIVE')))
    for space in db.scalars(select(Space).where((Space.owner_user_id == user.id) | Space.team_id.in_(team_ids)).order_by(Space.id).with_for_update()):
        space.revision += 1
    user.deleted_at = now_utc(); user.status = 'DISABLED'; user.auth_version += 1
    db.execute(update(SessionRecord).where(SessionRecord.user_id == user.id, SessionRecord.revoked_at.is_(None)).values(revoked_at=user.deleted_at))
    db.execute(update(Membership).where(Membership.user_id == user.id).values(status='REMOVED'))
    db.execute(delete(RoleBinding).where(RoleBinding.user_id == user.id))
    audit(db, request, actor, 'user.delete', 'USER', user.id)


@router.get('/teams')
def teams(tx=Depends(transaction, scope="function"), bounds=Depends(pagination)):
    db, user = tx
    query = select(Team).where(Team.deleted_at.is_(None)).order_by(Team.name, Team.id)
    if not platform(db, user):
        query = query.join(Membership).where(Membership.user_id == user.id, Membership.status == 'ACTIVE', Team.status == 'ACTIVE')
    return page([team_view(db, user, x) for x in db.scalars(query)], bounds)


@router.post('/teams', status_code=201)
def create_team(request: Request, body=Depends(parse_body(CreateTeam)), tx=Depends(transaction, scope="function")):
    db, actor = tx; require_admin(db, actor)
    owner = lookup_user(db, body.owner_username)
    team = Team(name=body.name); db.add(team); db.flush()
    scope = AuthorizationScope(scope_type='TEAM', team_id=team.id); db.add(scope); db.flush()
    db.add(Membership(team_id=team.id, user_id=owner.id))
    db.add(RoleBinding(user_id=owner.id, role_id='team_owner', scope_id=scope.id, scope_type='TEAM', granted_by=actor.id))
    db.add(Space(name=team.name, kind='TEAM', team_id=team.id))
    audit(db, request, actor, 'team.create', 'TEAM', team.id)
    return team_view(db, actor, team)


@router.delete('/teams/{team_id}', status_code=204)
def delete_team(team_id: str, request: Request, tx=Depends(transaction, scope="function")):
    db, actor = tx; require_admin(db, actor)
    team = team_allowed(db, actor, team_id)
    space = db.scalar(select(Space).where(Space.team_id == team_id).with_for_update())
    if space is None: raise AuthError(409, 'space_missing', '团队空间尚未就绪')
    ensure_no_retained_files(db, [space.id])
    scope = team_scope(db, team_id)
    team.deleted_at = now_utc(); team.status = 'ARCHIVED'; space.revision += 1
    db.execute(update(Membership).where(Membership.team_id == team_id).values(status='REMOVED'))
    db.execute(delete(RoleBinding).where(RoleBinding.scope_id == scope.id))
    audit(db, request, actor, 'team.delete', 'TEAM', team_id)


@router.get('/teams/{team_id}')
def get_team(team_id: str, tx=Depends(transaction, scope="function")):
    db, user = tx
    return team_view(db, user, team_allowed(db, user, team_id))


@router.get('/teams/{team_id}/members')
def members(team_id: str, tx=Depends(transaction, scope="function"), bounds=Depends(pagination)):
    db, user = tx; team_allowed(db, user, team_id)
    scope = team_scope(db, team_id)
    rows = db.execute(select(User, RoleBinding.role_id).join(Membership, Membership.user_id == User.id)
        .join(RoleBinding, RoleBinding.user_id == User.id).where(Membership.team_id == team_id,
         Membership.status == 'ACTIVE', RoleBinding.scope_id == scope.id).order_by(User.username_key))
    return page([dict(user_id=u.id, username=u.username, display_name=u.display_name, status=u.status, role_id=r) for u,r in rows], bounds)


def member_change(db, actor, team_id):
    space = db.scalar(select(Space).where(Space.team_id == team_id).with_for_update())
    team_allowed(db, actor, team_id, manage=True)
    if space is None: raise AuthError(409, 'space_missing', '团队空间尚未就绪')
    return space, team_scope(db, team_id)


@router.post('/teams/{team_id}/members', status_code=201)
def add_member(team_id: str, request: Request, body=Depends(parse_body(AddMember)), tx=Depends(transaction, scope="function")):
    db, actor = tx; space, scope = member_change(db, actor, team_id)
    user = lookup_user(db, body.username)
    member = db.get(Membership, (team_id, user.id))
    if member is not None and member.status == 'ACTIVE': conflict()
    if member is None: db.add(Membership(team_id=team_id, user_id=user.id))
    else: member.status = 'ACTIVE'
    db.execute(delete(RoleBinding).where(RoleBinding.scope_id == scope.id, RoleBinding.user_id == user.id))
    db.add(RoleBinding(user_id=user.id, role_id=body.role_id, scope_id=scope.id, scope_type='TEAM', granted_by=actor.id))
    space.revision += 1
    audit(db, request, actor, 'team.member_add', 'TEAM', team_id)
    return dict(user_id=user.id, username=user.username, display_name=user.display_name, status=user.status, role_id=body.role_id)


def change_member(db, actor, team_id, user_id, role):
    space, scope = member_change(db, actor, team_id)
    member = db.get(Membership, (team_id, user_id))
    if member is None or member.status != 'ACTIVE': raise AuthError(404, 'not_found', '成员不存在')
    if role != 'team_owner' and owner_ids(db, scope) == {user_id}: conflict()
    if role == 'team_owner' and db.get(User, user_id).status != 'ACTIVE': conflict()
    db.execute(delete(RoleBinding).where(RoleBinding.scope_id == scope.id, RoleBinding.user_id == user_id))
    if role is None: member.status = 'REMOVED'
    else: db.add(RoleBinding(user_id=user_id, role_id=role, scope_id=scope.id, scope_type='TEAM', granted_by=actor.id))
    space.revision += 1


@router.patch('/teams/{team_id}/members/{user_id}')
def update_member(team_id: str, user_id: str, request: Request, body=Depends(parse_body(ChangeMember)), tx=Depends(transaction, scope="function")):
    db, actor = tx; change_member(db, actor, team_id, user_id, body.role_id)
    audit(db, request, actor, 'team.member_role', 'TEAM', team_id)
    user = db.get(User, user_id)
    return dict(user_id=user.id, username=user.username, display_name=user.display_name, status=user.status, role_id=body.role_id)


@router.delete('/teams/{team_id}/members/{user_id}', status_code=204)
def remove_member(team_id: str, user_id: str, request: Request, tx=Depends(transaction, scope="function")):
    db, actor = tx; change_member(db, actor, team_id, user_id, None)
    audit(db, request, actor, 'team.member_remove', 'TEAM', team_id)


def space_allowed(db, user, space):
    if space.kind == 'PERSONAL': return space.owner_user_id == user.id
    scope = team_scope(db, space.team_id)
    return scope is not None and has_scoped_permission(db, user.id, 'file.read_meta', scope.id)


def space_view(space):
    return {key: getattr(space, key) for key in ('id','name','kind','owner_user_id','team_id','revision')}


@router.get('/spaces')
def spaces(tx=Depends(transaction, scope="function"), bounds=Depends(pagination)):
    db, user = tx
    return page([space_view(x) for x in db.scalars(select(Space).order_by(Space.kind, Space.name, Space.id)) if space_allowed(db, user, x)], bounds)


@router.get('/spaces/{space_id}')
def get_space(space_id: str, tx=Depends(transaction, scope="function")):
    db, user = tx; space = db.get(Space, space_id)
    if space is None: raise AuthError(404, 'not_found', '空间不存在')
    if not space_allowed(db, user, space): denied()
    return space_view(space)


@router.get('/audit-events')
def events(tx=Depends(transaction, scope="function"), bounds=Depends(pagination)):
    db, user = tx; require_admin(db, user, 'audit.read')
    limit, offset = bounds
    rows = db.execute(select(AuditEvent, User.username).join(User, User.id == AuditEvent.actor_id)
                      .order_by(AuditEvent.created_at.desc(), AuditEvent.id).offset(offset).limit(limit))
    return {'items': [dict({key: getattr(x, key) for key in ('id','created_at','actor_id','action','target_type','target_id','outcome','request_id')}, actor_username=username) for x, username in rows],
            'total': db.scalar(select(func.count()).select_from(AuditEvent))}


@router.post('/auth/password', status_code=204)
def password(request: Request, response: Response, body=Depends(parse_body(PasswordBody)), tx=Depends(transaction, scope="function")):
    db, user = tx
    old, new = body.current_password.get_secret_value(), body.new_password.get_secret_value()
    if old == new: raise AuthError(422, 'invalid_request', '新密码不能与当前密码相同')
    valid, _ = verify_password(user.password_hash, old)
    if not valid: raise AuthError(400, 'invalid_password', '当前密码不正确')
    user.password_hash = hash_password(new); user.auth_version += 1; user.must_change_password = False
    from .auth import now_utc
    db.execute(update(SessionRecord).where(SessionRecord.user_id == user.id, SessionRecord.revoked_at.is_(None)).values(revoked_at=now_utc()))
    audit(db, request, user, 'auth.password_change', 'USER', user.id)
    clear_cookie(response, SESSION_COOKIE); clear_cookie(response, PREAUTH_COOKIE)
