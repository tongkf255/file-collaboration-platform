import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session
from test_file_deletion import team_files, publish, remove
from test_files import files_client, create, put, complete
from test_auth import auth_engine, password_hash, account, cache, client
from file_platform.models import RolePermission

@pytest.mark.parametrize('method', ['get', 'head'])
def test_download_revocation_blocks_content_but_not_metadata(team_files, auth_engine, method):
    c, sid, role = team_files
    fid = publish(c, sid)
    version = c.get(f'/api/v1/files/{fid}/versions').json()['items'][0]['id']
    path = f'/api/v1/files/{fid}/versions/{version}/content'
    assert getattr(c, method)(path).status_code == 200
    with Session(auth_engine) as db, db.begin():
        db.execute(delete(RolePermission).where(RolePermission.role_id == role, RolePermission.permission_key == 'file.download'))
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['can_download'] is False
    assert c.get(f'/api/v1/files/{fid}/versions').status_code == 200
    assert getattr(c, method)(path).status_code == 403


def test_upload_does_not_grant_delete(team_files, auth_engine):
    c, sid, role = team_files
    fid = publish(c, sid)
    with Session(auth_engine) as db, db.begin():
        db.execute(delete(RolePermission).where(RolePermission.role_id == role, RolePermission.permission_key == 'file.delete'))
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['can_delete'] is False
    assert remove(c, fid).status_code == 403


def test_update_revoked_after_upload_creation(team_files, auth_engine):
    c, sid, role = team_files
    fid = publish(c, sid)
    uid = create(c, sid, file_id=fid, base_revision=1).json()['id']
    assert put(c, uid).status_code == 200
    with Session(auth_engine) as db, db.begin():
        db.execute(delete(RolePermission).where(RolePermission.role_id == role, RolePermission.permission_key == 'file.update'))
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['can_update'] is False
    assert complete(c, uid).status_code == 403


def test_role_migration_is_idempotent_and_preserves_custom_grants():
    import importlib.util
    from pathlib import Path
    from unittest.mock import patch
    import sqlalchemy as sa
    path = Path(__file__).parents[1] / 'migrations/versions/0008_file_actions.py'
    spec = importlib.util.spec_from_file_location('file_actions_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    metadata = sa.MetaData()
    links = sa.Table('role_permissions', metadata,
        sa.Column('role_id', sa.String, primary_key=True),
        sa.Column('permission_key', sa.String, primary_key=True))
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(links.insert(), [
            dict(role_id='team_collaborator', permission_key='file.delete'),
            dict(role_id='team_reader', permission_key='file.download'),
            dict(role_id='custom', permission_key='file.download')])
        with patch.object(migration.op, 'get_bind', return_value=conn):
            migration.upgrade()
            migration.upgrade()
        actual = set(conn.execute(sa.select(links)).tuples())
        assert actual == {('custom','file.download'), ('team_collaborator','file.download'),
                          ('team_owner','file.download'), ('team_owner','file.delete')}
    engine.dispose()


def test_image_input_rechecks_download_permission(team_files, auth_engine, account):
    from types import SimpleNamespace
    from file_platform.jobs import permitted
    c, sid, role = team_files
    fid = publish(c, sid)
    version = c.get(f'/api/v1/files/{fid}/versions').json()['items'][0]['id']
    job = SimpleNamespace(created_by=account.id, input_version_id=version, space_id=sid)
    with Session(auth_engine) as db, db.begin():
        assert permitted(db, job)
        db.execute(delete(RolePermission).where(RolePermission.role_id == role, RolePermission.permission_key == 'file.download'))
        assert not permitted(db, job)


@pytest.mark.parametrize('change,expected', [('download',403), ('membership',404), ('binding',404), ('disabled',401)])
@pytest.mark.parametrize('method', ['get','head'])
def test_current_and_historical_content_use_current_authority(team_files, auth_engine, account, change, expected, method):
    from sqlalchemy import update
    from file_platform.models import Membership, RoleBinding, User
    c, sid, role = team_files
    fid = publish(c, sid)
    publish(c, sid, file_id=fid, base_revision=1)
    versions = c.get(f'/api/v1/files/{fid}/versions').json()['items']
    with Session(auth_engine) as db, db.begin():
        if change == 'download':
            db.execute(delete(RolePermission).where(RolePermission.role_id==role, RolePermission.permission_key=='file.download'))
        elif change == 'membership':
            db.execute(update(Membership).where(Membership.user_id==account.id).values(status='REMOVED'))
        elif change == 'binding':
            db.execute(delete(RoleBinding).where(RoleBinding.role_id==role))
        else:
            db.get(User,account.id).status='DISABLED'
    for version in versions:
        response = getattr(c,method)(f"/api/v1/files/{fid}/versions/{version['id']}/content")
        assert response.status_code==expected
        assert response.headers.get('etag') is None
        assert response.headers.get('content-disposition') is None
    if method=='get':
        assert c.get(f'/api/v1/files/{fid}/content',follow_redirects=False).status_code==expected



def test_other_team_binding_cannot_authorize_guessed_file_urls(team_files, auth_engine, account):
    from file_platform.models import Team, Membership, AuthorizationScope, RoleBinding
    c,sid,role=team_files
    fid=publish(c,sid)
    vid=c.get(f'/api/v1/files/{fid}/versions').json()['items'][0]['id']
    with Session(auth_engine) as db,db.begin():
        other=Team(name='Other authorization scope');db.add(other);db.flush();tid=other.id
        scope=AuthorizationScope(scope_type='TEAM',team_id=tid);db.add(scope);db.flush();scopeid=scope.id
        db.add(Membership(team_id=tid,user_id=account.id))
        db.execute(delete(RoleBinding).where(RoleBinding.role_id==role))
        db.add(RoleBinding(user_id=account.id,role_id=role,scope_type='TEAM',scope_id=scopeid,granted_by=account.id))
    try:
        for suffix in ('content','versions',f'versions/{vid}/content'):
            response=c.get(f'/api/v1/files/{fid}/{suffix}',follow_redirects=False)
            assert response.status_code==404
            assert response.headers.get('location') is None
            assert response.headers.get('etag') is None
    finally:
        with Session(auth_engine) as db,db.begin():
            db.execute(delete(RoleBinding).where(RoleBinding.scope_id==scopeid))
            db.execute(delete(Membership).where(Membership.team_id==tid))
            db.execute(delete(AuthorizationScope).where(AuthorizationScope.id==scopeid))
            db.execute(delete(Team).where(Team.id==tid))
