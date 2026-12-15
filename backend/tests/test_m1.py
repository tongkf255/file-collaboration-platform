"""M1 HTTP isolation contracts; runs unchanged against disposable migrated MySQL."""
import uuid
import pytest
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers, login, PASSWORD
from file_platform.models import User, Role, Permission, RolePermission, RoleBinding, AuthorizationScope, Team, Membership, SessionRecord

@pytest.fixture
def admin(client, account, auth_engine):
    with Session(auth_engine) as db, db.begin():
        initial_users = set(db.scalars(select(User.id)))
        initial_teams = set(db.scalars(select(Team.id)))
        for key in ('iam.manage', 'audit.read', 'team.manage_members', 'file.read_meta'):
            if not db.get(Permission, key): db.add(Permission(key=key))
        roles = {'platform_admin': ('PLATFORM', ['iam.manage', 'audit.read']),
                 'team_owner': ('TEAM', ['team.manage_members', 'file.read_meta']),
                 'team_collaborator': ('TEAM', ['file.read_meta']), 'team_reader': ('TEAM', ['file.read_meta'])}
        for key, (kind, perms) in roles.items():
            if not db.get(Role, key):
                db.add(Role(id=key, scope_type=kind, name=key)); db.flush()
                for perm in perms: db.add(RolePermission(role_id=key, permission_key=perm))
        scope = db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform'))
        if scope is None:
            scope = AuthorizationScope(scope_type='PLATFORM', platform_key='platform'); db.add(scope); db.flush()
        db.add(RoleBinding(user_id=account.id, role_id='platform_admin', scope_id=scope.id, scope_type='PLATFORM', granted_by=account.id))
    assert login(client, account).status_code == 200
    yield client
    from file_platform.models import Space, AuditEvent
    with Session(auth_engine) as db, db.begin():
        users = set(db.scalars(select(User.id))) - initial_users | {account.id}
        teams = set(db.scalars(select(Team.id))) - initial_teams
        db.execute(delete(AuditEvent).where(AuditEvent.actor_id.in_(users)))
        db.execute(delete(RoleBinding).where(RoleBinding.user_id.in_(users) | RoleBinding.granted_by.in_(users)))
        db.execute(delete(Membership).where(Membership.team_id.in_(teams)))
        db.execute(delete(Space).where(Space.owner_user_id.in_(users) | Space.team_id.in_(teams)))
        db.execute(delete(AuthorizationScope).where(AuthorizationScope.team_id.in_(teams)))
        db.execute(delete(Team).where(Team.id.in_(teams)))
        db.execute(delete(SessionRecord).where(SessionRecord.user_id.in_(users)))
        db.execute(delete(User).where(User.id.in_(users - {account.id})))


def write(c, method, path, data=None):
    return getattr(c, method)('/api/v1' + path, headers=csrf_headers(c), json=data) if data is not None else getattr(c, method)('/api/v1' + path, headers=csrf_headers(c))


def make_user(c, suffix='user'):
    name = suffix + uuid.uuid4().hex[:12]
    r = write(c, 'post', '/users', {'username': name, 'display_name': name, 'password': PASSWORD})
    assert r.status_code == 201, r.text
    return r.json()


def make_team(c, owner, name='Team'):
    r = write(c, 'post', '/teams', {'name': name, 'owner_username': owner['username']})
    assert r.status_code == 201, r.text
    return r.json()


def test_creator_is_not_a_member_unless_explicit_owner(admin, account):
    other = make_user(admin)
    team = make_team(admin, other)
    members = admin.get('/api/v1/teams/'+team['id']+'/members').json()['items']
    assert [m['user_id'] for m in members] == [other['id']]
    mine = make_team(admin, {'username': account.username})
    assert [m['user_id'] for m in admin.get('/api/v1/teams/'+mine['id']+'/members').json()['items']] == [account.id]


def test_delete_team_revokes_space_and_preserves_audit(admin, account, auth_engine):
    from file_platform.models import Space, AuditEvent
    owner = make_user(admin)
    team = make_team(admin, owner)
    with Session(auth_engine) as db:
        space_id = db.scalar(select(Space.id).where(Space.team_id == team['id']))
    activate(admin, owner)
    assert write(admin, 'delete', '/teams/'+team['id']).status_code == 403
    switch(admin, account.username)
    assert admin.delete('/api/v1/teams/'+team['id']).status_code == 403
    assert write(admin, 'delete', '/teams/'+team['id']).status_code == 204
    assert team['id'] not in [x['id'] for x in admin.get('/api/v1/teams').json()['items']]
    assert admin.get('/api/v1/teams/'+team['id']).status_code == 404
    assert write(admin, 'post', '/teams/'+team['id']+'/members', {'username': owner['username'], 'role_id': 'team_reader'}).status_code == 404
    switch(admin, owner['username'], PASSWORD+'changed')
    assert admin.get('/api/v1/spaces/'+space_id).status_code == 403
    with Session(auth_engine) as db:
        assert db.scalar(select(AuditEvent).where(AuditEvent.action == 'team.delete', AuditEvent.target_id == team['id']))


def test_delete_user_is_not_disable_and_keeps_actor_account(admin, account):
    user = make_user(admin)
    activate(admin, user)
    old_cookie = admin.cookies.get('__Host-fp-session')
    switch(admin, account.username)
    assert write(admin, 'delete', '/users/'+account.id).status_code == 409
    assert write(admin, 'delete', '/users/'+user['id']).status_code == 204
    assert user['id'] not in [x['id'] for x in admin.get('/api/v1/users').json()['items']]
    assert write(admin, 'patch', '/users/'+user['id'], {'status': 'ACTIVE'}).status_code == 404
    assert write(admin, 'post', '/teams', {'name': 'Gone', 'owner_username': user['username']}).status_code == 404
    audit_rows = admin.get('/api/v1/audit-events').json()['items']
    assert next(x for x in audit_rows if x['actor_id'] == user['id'])['actor_username'] == user['username']
    assert write(admin, 'post', '/users', {'username': user['username'], 'display_name': 'Reuse', 'password': PASSWORD}).status_code == 409
    admin.cookies.clear(); admin.cookies.set('__Host-fp-session', old_cookie)
    assert admin.get('/api/v1/auth/me').status_code == 401


def test_delete_last_owner_requires_transfer_or_team_deletion(admin):
    owner = make_user(admin); team = make_team(admin, owner)
    assert write(admin, 'delete', '/users/'+owner['id']).status_code == 409
    assert write(admin, 'delete', '/teams/'+team['id']).status_code == 204
    assert write(admin, 'delete', '/users/'+owner['id']).status_code == 204


def test_owner_search_filters_disabled_and_deleted_users(admin):
    one, two = make_user(admin, 'search'), make_user(admin, 'search')
    assert write(admin, 'patch', '/users/'+two['id'], {'status':'DISABLED'}).status_code == 200
    rows=admin.get('/api/v1/users',params={'search':one['username'],'active_only':'true'}).json()['items']
    assert [x['id'] for x in rows] == [one['id']]
    assert admin.get('/api/v1/users',params={'search':two['username'],'active_only':'true'}).json()['items'] == []


def switch(c, username, password=PASSWORD):
    r = write(c, 'post', '/auth/login', {'username': username, 'password': password})
    assert r.status_code == 200, r.text
    return r.json()


def activate(c, user):
    switch(c, user['username'])
    assert write(c, 'post', '/auth/password', {'current_password': PASSWORD, 'new_password': PASSWORD+'changed'}).status_code == 204
    switch(c, user['username'], PASSWORD+'changed')


def test_users_gate_password_and_audit(admin, account):
    c = admin
    assert c.get('/api/v1/iam/context').json() == {'can_manage_users': True, 'can_manage_teams': True, 'can_read_audit': True}
    user = make_user(c)
    assert user['must_change_password'] is True
    assert write(c, 'post', '/users', {'username': user['username'].upper(), 'display_name': 'Duplicate', 'password': PASSWORD}).status_code == 409
    assert write(c, 'patch', '/users/'+account.id, {'status':'DISABLED'}).status_code == 409
    switch(c, user['username'])
    for path in ('/users', '/teams', '/spaces', '/iam/context', '/audit-events'):
        r = c.get('/api/v1'+path)
        assert r.status_code == 403 and r.json()['code'] == 'password_change_required'
    old = c.cookies.get('__Host-fp-session')
    assert write(c, 'post', '/auth/password', {'current_password':'wrong', 'new_password':PASSWORD+'new'}).status_code == 400
    assert write(c, 'post', '/auth/password', {'current_password':PASSWORD, 'new_password':PASSWORD}).status_code == 422
    assert write(c, 'post', '/auth/password', {'current_password':PASSWORD, 'new_password':PASSWORD+'new'}).status_code == 204
    assert c.get('/api/v1/auth/me').status_code == 401
    c.cookies.set('__Host-fp-session', old)
    assert c.get('/api/v1/auth/me').status_code == 401
    c.cookies.clear()
    switch(c, user['username'], PASSWORD+'new')
    assert c.get('/api/v1/spaces').json()['total'] == 1
    assert c.get('/api/v1/users').status_code == 403
    switch(c, account.username)
    audit = c.get('/api/v1/audit-events').json()['items']
    assert {x['action'] for x in audit} >= {'user.create','auth.password_change'}
    assert PASSWORD not in str(audit)
    assert all(x['request_id'] and x['outcome']=='SUCCESS' for x in audit)


def test_two_team_access_membership_revocation_and_owner_guard(admin, account):
    c = admin
    alice, bob = make_user(c, 'alice'), make_user(c, 'bob')
    one, two = make_team(c, alice), make_team(c, bob)
    assert c.get('/api/v1/spaces').json()['items'] == []  # Fixture admin predates space backfill.
    assert write(c, 'patch', '/users/'+alice['id'], {'status':'DISABLED'}).status_code == 409
    activate(c, alice)
    spaces = c.get('/api/v1/spaces').json()['items']
    teamspace = next(x for x in spaces if x['team_id']==one['id'])
    assert c.get('/api/v1/teams/'+two['id']).status_code == 403
    assert c.get('/api/v1/teams/'+two['id']+'/members').status_code == 403
    assert write(c, 'post', '/teams/'+two['id']+'/members', {'username':alice['username'],'role_id':'team_owner'}).status_code == 403
    path = '/teams/'+one['id']+'/members'
    assert write(c, 'delete', path+'/'+alice['id']).status_code == 409
    assert write(c, 'patch', path+'/'+alice['id'], {'role_id':'team_reader'}).status_code == 409
    assert write(c, 'post', path, {'username':bob['username'],'role_id':'platform_admin'}).status_code == 422
    assert write(c, 'post', path, {'username':bob['username'],'role_id':'team_reader'}).status_code == 201
    assert c.get('/api/v1/spaces/'+teamspace['id']).json()['revision'] == 2
    activate(c, bob)
    assert c.get('/api/v1/spaces/'+teamspace['id']).status_code == 200
    assert write(c, 'patch', path+'/'+alice['id'], {'role_id':'team_reader'}).status_code == 403
    switch(c, alice['username'], PASSWORD+'changed')
    assert write(c, 'delete', path+'/'+bob['id']).status_code == 204
    switch(c, bob['username'], PASSWORD+'changed')
    assert c.get('/api/v1/spaces/'+teamspace['id']).status_code == 403
    assert c.get('/api/v1/teams/'+one['id']+'/members').status_code == 403
    switch(c, account.username)
    assert c.get('/api/v1/spaces/'+teamspace['id']).status_code == 403


def test_csrf_validation_and_pagination(admin):
    c=admin
    assert c.post('/api/v1/users',json={'password':PASSWORD}).status_code == 403
    r=write(c,'post','/users',{'username':'invalid!', 'password':PASSWORD, 'display_name':'X'})
    assert r.status_code==422 and PASSWORD not in r.text and 'invalid!' not in r.text
    assert c.get('/api/v1/users?limit=101').status_code==422
    assert c.get('/api/v1/teams?offset=-1').status_code==422
    assert c.post('/api/v1/users',headers=csrf_headers(c),content='x'*5000).status_code in (413,415)

def test_transaction_audit_failure_rolls_back_user(admin, auth_engine):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from file_platform.models import AuditEvent, Space
    name = 'rollback' + uuid.uuid4().hex[:10]
    def fail_audit(session, context, instances):
        if any(isinstance(row, AuditEvent) for row in session.new):
            raise OperationalError('audit insert', {}, Exception('unavailable'))
    event.listen(Session, 'before_flush', fail_audit)
    try:
        response = write(admin, 'post', '/users', {'username':name,'display_name':name,'password':PASSWORD})
        assert response.status_code == 503
    finally:
        event.remove(Session, 'before_flush', fail_audit)
    with Session(auth_engine) as db:
        assert db.scalar(select(User).where(User.username_key == name)) is None
        assert db.scalar(select(Space).where(Space.name == name)) is None


def test_personal_space_and_disabled_user_session(admin, account):
    c = admin
    alice, bob = make_user(c), make_user(c)
    activate(c, alice)
    personal = c.get('/api/v1/spaces').json()['items'][0]
    alice_cookie = c.cookies.get('__Host-fp-session')
    c.cookies.clear()  # Keep Alice's independent session active when logging in as admin.
    switch(c, account.username)
    assert c.get('/api/v1/spaces/' + personal['id']).status_code == 403
    assert write(c, 'patch', '/users/' + alice['id'], {'status':'DISABLED'}).status_code == 200
    c.cookies.clear(); c.cookies.set('__Host-fp-session', alice_cookie)
    assert c.get('/api/v1/spaces').status_code == 401
    switch(c, account.username)
    assert write(c, 'patch', '/users/' + alice['id'], {'status':'ACTIVE'}).status_code == 200
    c.cookies.clear(); c.cookies.set('__Host-fp-session', alice_cookie)
    assert c.get('/api/v1/auth/me').status_code == 401


@pytest.mark.mysql
@pytest.mark.parametrize('action', ['remove', 'disable', 'mixed'])
def test_mysql_concurrent_owners_keep_one(admin, account, auth_engine, action):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from fastapi.testclient import TestClient
    from test_auth import ORIGIN
    if os.environ.get('RUN_MYSQL_INTEGRATION') != '1': pytest.skip('Disposable MySQL required for row locks')
    c = admin
    alice, bob = make_user(c), make_user(c)
    team = make_team(c, alice)
    path = '/teams/' + team['id'] + '/members'
    assert write(c, 'post', path, {'username':bob['username'],'role_id':'team_owner'}).status_code == 201
    cookie = c.cookies.get('__Host-fp-session')
    second_admin = make_user(c, 'manager')
    with Session(auth_engine) as db, db.begin():
        db.get(User, second_admin['id']).must_change_password = False
        scope = db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == 'platform'))
        db.add(RoleBinding(user_id=second_admin['id'], role_id='platform_admin', scope_id=scope.id, scope_type='PLATFORM', granted_by=account.id))
    second_login = TestClient(c.app, base_url=ORIGIN)
    try:
        switch(second_login, second_admin['username'])
        second_cookie = second_login.cookies.get('__Host-fp-session')
        assert second_login.get('/api/v1/auth/me').status_code == 200
        assert c.get('/api/v1/auth/me').status_code == 200
    finally:
        second_login.close()
    barrier = Barrier(2)
    def act(item):
        index, user = item
        # Fixture owns app lifespan; re-entering it overwrites the shared engine.
        # Separate clients and identities exercise database locks independently.
        other = TestClient(c.app, base_url=ORIGIN)
        try:
            other.cookies.set('__Host-fp-session', cookie if index == 0 else second_cookie)
            assert other.get('/api/v1/auth/me').status_code == 200
            headers = csrf_headers(other)
            barrier.wait(timeout=10)
            if action == 'remove' or (action == 'mixed' and index == 0): return other.delete('/api/v1'+path+'/'+user['id'], headers=headers).status_code
            return other.patch('/api/v1/users/'+user['id'], headers=headers, json={'status':'DISABLED'}).status_code
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(act, enumerate([alice,bob])))
    if action == 'mixed': assert sorted(codes) in ([200,409], [204,409])
    else: assert sorted(codes) == ([204,409] if action == 'remove' else [200,409])
    with Session(auth_engine) as db:
        from file_platform.m1 import owner_ids, team_scope
        assert len(owner_ids(db, team_scope(db, team['id']))) == 1
