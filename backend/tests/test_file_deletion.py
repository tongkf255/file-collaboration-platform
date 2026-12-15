from datetime import timedelta
import uuid
import pytest
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session
from test_files import files_client, create, put, complete
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers
from file_platform.models import (File, Space, Team, Membership, AuthorizationScope, Role,
    RolePermission, RoleBinding, Permission, User, DownloadLease, ObjectRecord, utc_now)
from file_platform.cleanup import run_cleanup
from file_platform.config import FileSettings


def publish(c,sid,**kw):
    uid=create(c,sid,**kw).json()['id']; assert put(c,uid).status_code==200
    result=complete(c,uid); assert result.status_code==200,result.text
    return result.json()['file_id']


def remove(c,fid): return c.delete('/api/v1/files/'+fid,headers=csrf_headers(c))
def restore(c,fid): return c.post('/api/v1/files/'+fid+'/restore',headers=csrf_headers(c))
def clean(c,engine): return run_cleanup(engine,c.app.state.object_store,FileSettings())


@pytest.fixture
def team_files(files_client,auth_engine,account,password_hash):
    c,sid=files_client; suffix=uuid.uuid4().hex[:10]; rid='test_delete_'+suffix
    with Session(auth_engine) as db,db.begin():
        team=Team(name='Deletion team');db.add(team);db.flush();tid=team.id
        scope=AuthorizationScope(scope_type='TEAM',team_id=tid);db.add(scope);db.flush();scopeid=scope.id
        db.add(Membership(team_id=tid,user_id=account.id,status='ACTIVE'))
        db.add(Role(id=rid,name=rid,scope_type='TEAM'));db.flush()
        for key in ('file.upload','file.update','file.download','file.delete','file.read_meta','team.manage_members'):
            if db.get(Permission,key) is None: db.add(Permission(key=key));db.flush()
            db.add(RolePermission(role_id=rid,permission_key=key))
        db.add(RoleBinding(user_id=account.id,role_id=rid,scope_id=scopeid,scope_type='TEAM',granted_by=account.id))
        space=db.get(Space,sid);space.kind='TEAM';space.owner_user_id=None;space.team_id=tid
    yield c,sid,rid
    with Session(auth_engine) as db,db.begin():
        space=db.get(Space,sid);space.kind='PERSONAL';space.owner_user_id=account.id;space.team_id=None
        db.execute(delete(RoleBinding).where(RoleBinding.scope_id==scopeid))
        db.execute(delete(Membership).where(Membership.team_id==tid))
        db.execute(delete(AuthorizationScope).where(AuthorizationScope.id==scopeid))
        db.execute(delete(Team).where(Team.id==tid))
        db.execute(delete(RolePermission).where(RolePermission.role_id==rid))
        db.execute(delete(Role).where(Role.id==rid))


def test_personal_deletion_all_versions_irreversible_and_quota_released_once(files_client,auth_engine):
    c,sid=files_client;fid=publish(c,sid)
    publish(c,sid,file_id=fid,base_revision=1)
    assert remove(c,fid).json()['recoverable'] is False
    assert remove(c,fid).status_code==200
    assert restore(c,fid).status_code==404
    assert c.get('/api/v1/files/'+fid+'/versions').status_code==404
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['total']==0
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['used_bytes']==10
    assert clean(c,auth_engine)['deleted']==2
    assert not c.app.state.object_store.objects
    assert clean(c,auth_engine)['deleted']==0
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['used_bytes']==0
    assert create(c,sid).status_code==201  # Name reusable after irreversible delete.


def test_team_seven_day_protection_restore_all_versions_and_name_reservation(team_files,auth_engine):
    c,sid,_=team_files;fid=publish(c,sid);publish(c,sid,file_id=fid,base_revision=1)
    assert remove(c,fid).json()['recoverable'] is True
    assert clean(c,auth_engine)['deleted']==0
    row=c.get('/api/v1/deleted-files').json()['items'][0]
    assert 604790<=row['remaining_seconds']<=604800
    assert row['deleted_by'] and row['can_restore']
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['total']==0
    assert create(c,sid).status_code==409
    assert restore(c,fid).status_code==200
    assert restore(c,fid).status_code==200
    assert c.get('/api/v1/files/'+fid+'/versions').json()['total']==2
    assert not c.get('/api/v1/deleted-files').json()['items']
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['used_bytes']==10


def test_expired_team_cannot_download_or_restore_before_cleaner_runs(team_files,auth_engine):
    c,sid,_=team_files;fid=publish(c,sid);remove(c,fid)
    with Session(auth_engine) as db,db.begin(): db.get(File,fid).purge_after=utc_now()-timedelta(seconds=1)
    assert restore(c,fid).status_code==409
    assert c.get('/api/v1/files/'+fid+'/content',follow_redirects=False).status_code==404
    assert clean(c,auth_engine)['deleted']==1
    assert restore(c,fid).status_code==409


def test_personal_delete_respects_existing_download_lease(files_client,auth_engine,account):
    c,sid=files_client;fid=publish(c,sid)
    with Session(auth_engine) as db,db.begin():
        db.add(DownloadLease(user_id=account.id,expires_at=utc_now()+timedelta(seconds=30)))
    remove(c,fid)
    assert clean(c,auth_engine)['deleted']==0
    assert c.get('/api/v1/files/'+fid+'/content',follow_redirects=False).status_code==404


def test_deletion_failure_keeps_quota_and_retry_releases_it(files_client,auth_engine,monkeypatch):
    from file_platform.object_store import StorageError
    c,sid=files_client;fid=publish(c,sid);remove(c,fid)
    original=c.app.state.object_store.delete
    def failed(key): raise StorageError('offline')
    monkeypatch.setattr(c.app.state.object_store,'delete',failed)
    assert clean(c,auth_engine)['errors']==1
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['used_bytes']==5
    with Session(auth_engine) as db,db.begin(): db.execute(update(ObjectRecord).values(lease_until=utc_now()-timedelta(seconds=1)))
    monkeypatch.setattr(c.app.state.object_store,'delete',original)
    assert clean(c,auth_engine)['deleted']==1
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['used_bytes']==0


def test_deleted_file_pending_update_cannot_publish(team_files,auth_engine):
    c,sid,_=team_files;fid=publish(c,sid)
    uid=create(c,sid,file_id=fid,base_revision=1).json()['id'];put(c,uid)
    remove(c,fid)
    assert complete(c,uid).status_code==409
    assert c.get(f'/api/v1/spaces/{sid}/files').json()['quota']['reserved_bytes']==0
    assert restore(c,fid).status_code==200
    assert complete(c,uid).status_code==409


def test_admin_can_review_deleted_content_without_active_file_access(team_files,auth_engine,account):
    c,sid,rid=team_files;fid=publish(c,sid);remove(c,fid)
    adminrole='test_admin_'+uuid.uuid4().hex[:10]
    with Session(auth_engine) as db,db.begin():
        db.execute(delete(RoleBinding).where(RoleBinding.role_id==rid))
        scope=db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform'))
        if db.get(Permission,'iam.manage') is None: db.add(Permission(key='iam.manage'));db.flush()
        db.add(Role(id=adminrole,name=adminrole,scope_type='PLATFORM'));db.flush()
        db.add(RolePermission(role_id=adminrole,permission_key='iam.manage'))
        db.add(RoleBinding(user_id=account.id,role_id=adminrole,scope_id=scope.id,scope_type='PLATFORM',granted_by=account.id))
        db.execute(update(Membership).where(Membership.user_id==account.id).values(status='REMOVED'))
    try:
        assert c.get('/api/v1/deleted-files').json()['total']==1
        assert c.get('/api/v1/files/'+fid+'/content').content==b'hello'
        assert restore(c,fid).status_code==200
        assert c.get('/api/v1/files/'+fid+'/content').status_code==404
    finally:
        with Session(auth_engine) as db,db.begin():
            db.execute(delete(RoleBinding).where(RoleBinding.role_id==adminrole))
            db.execute(delete(RolePermission).where(RolePermission.role_id==adminrole))
            db.execute(delete(Role).where(Role.id==adminrole))


def test_revoked_deleter_loses_recovery_and_readonly_cannot_delete(team_files,auth_engine,account):
    c,sid,rid=team_files;fid=publish(c,sid)
    with Session(auth_engine) as db,db.begin():
        db.execute(delete(RolePermission).where(RolePermission.role_id==rid,RolePermission.permission_key=='file.delete'))
    assert remove(c,fid).status_code==403
    with Session(auth_engine) as db,db.begin(): db.add(RolePermission(role_id=rid,permission_key='file.delete'))
    assert remove(c,fid).status_code==200
    with Session(auth_engine) as db,db.begin(): db.execute(update(Membership).where(Membership.user_id==account.id).values(status='REMOVED'))
    assert c.get('/api/v1/deleted-files').json()['total']==0
    assert restore(c,fid).status_code==404
    assert c.get('/api/v1/files/'+fid+'/content').status_code==404


def test_member_cannot_review_others_deletions_but_team_leader_can(team_files,auth_engine,account,password_hash):
    c,sid,rid=team_files;fid=publish(c,sid);remove(c,fid)
    with Session(auth_engine) as db,db.begin():
        other=User(username='deleter_'+uuid.uuid4().hex[:10],display_name='Other member',password_hash=password_hash)
        db.add(other);db.flush();other_id=other.id
        db.get(File,fid).deleted_by=other_id
        db.execute(delete(RolePermission).where(RolePermission.role_id==rid,RolePermission.permission_key=='team.manage_members'))
    try:
        assert c.get('/api/v1/deleted-files').json()['total']==0
        assert c.get('/api/v1/files/'+fid+'/content').status_code==404
        assert restore(c,fid).status_code==404
        with Session(auth_engine) as db,db.begin(): db.add(RolePermission(role_id=rid,permission_key='team.manage_members'))
        assert c.get('/api/v1/deleted-files').json()['total']==1
        assert c.get('/api/v1/files/'+fid+'/content').content==b'hello'
        assert restore(c,fid).status_code==200
    finally:
        with Session(auth_engine) as db,db.begin():
            db.get(File,fid).deleted_by=account.id;db.flush()
            db.execute(delete(User).where(User.id==other_id))
