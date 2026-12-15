"""Browser fixture: real FastAPI auth/Argon2/session logic, SQLite and a Redis test double.

Loopback only; this file must never be added to a production image.
"""
import json,sys,time,threading,io,hashlib
from pathlib import Path
root=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(root/'backend'/'src'))
from fastapi import Request,HTTPException
from sqlalchemy import create_engine,event,delete,select
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool
import uvicorn
from file_platform.database import Base
from file_platform.config import Settings,DatabaseSettings,AuthSettings
from file_platform.models import User,SessionRecord,Space,Role,Permission,RolePermission,RoleBinding,AuthorizationScope
from file_platform.passwords import hash_password
from file_platform.jobs import JobSettings
from file_platform.models import JobEnvironment,ImageJob,JobAttempt,JobOutbox,WorkerHeartbeat
from file_platform.job_worker import run_job
import file_platform.main as main

job_settings=JobSettings('browser-test','b'*64)
JobSettings.from_env=classmethod(lambda cls:job_settings)

account=json.loads((root/'frontend'/'.local'/'test-account.json').read_text())
# One in-memory SQLite connection must have only one transaction owner at a
# time. StaticPool lets concurrent browser requests reuse it while checked out,
# so one request can commit/roll back another request's session or quota writes.
engine=create_engine('sqlite://',poolclass=QueuePool,pool_size=1,max_overflow=0,
                     connect_args={'check_same_thread':False})
@event.listens_for(engine,'connect')
def configure(conn,_):
    conn.create_function('CHAR_LENGTH',1,len);conn.execute('PRAGMA foreign_keys=ON')
Base.metadata.create_all(engine)
password_hash=hash_password(account['password'])
def seed(db):
    db.add(JobEnvironment(id=job_settings.environment_id,binding=job_settings.binding,recovery_mode=False))
    user=User(username=account['username'],display_name='前端验收员',password_hash=password_hash)
    db.add(user);db.flush()
    permissions=('iam.manage','audit.read','team.manage_members','file.read_meta','file.upload')
    db.add_all(Permission(key=key) for key in permissions);db.flush()
    roles={'platform_admin':('PLATFORM',permissions[:2]),'team_owner':('TEAM',permissions[2:]),
           'team_reader':('TEAM',('file.read_meta',)),'team_collaborator':('TEAM',permissions[3:])}
    for key,(kind,keys) in roles.items():
        db.add(Role(id=key,scope_type=kind,name=key));db.flush()
        db.add_all(RolePermission(role_id=key,permission_key=p) for p in keys)
    scope=AuthorizationScope(scope_type='PLATFORM',platform_key='platform')
    db.add(scope);db.flush()
    db.add(RoleBinding(user_id=user.id,role_id='platform_admin',scope_id=scope.id,scope_type='PLATFORM',granted_by=user.id))
    db.add(Space(name=user.display_name,kind='PERSONAL',owner_user_id=user.id))
with Session(engine) as db,db.begin():seed(db)

class TestLimiter:
    def __init__(self):self.counts={};self.lock=threading.Lock()
    def eval(self,script,n,a,s,amax,smax,window):
        with self.lock:
            now=time.monotonic()
            self.counts={k:v for k,v in self.counts.items() if v[1]>now}
            for key,limit in [(a,amax),(s,smax)]:
                count,end=self.counts.get(key,(0,now+window))
                if count>=limit:return max(1,int(end-now))
            for key in (a,s):
                count,end=self.counts.get(key,(0,now+window));self.counts[key]=(count+1,end)
            return 0
    def ping(self):return True
    def close(self):pass

cache=TestLimiter()
class MemoryObjectStore:
    def __init__(self,*_): self.objects={}
    def put(self,key,content,size,sha256): self.objects[key]=content.read()
    def stat(self,key):
        data=self.objects.get(key)
        return None if data is None else {'size':len(data),'sha256':hashlib.sha256(data).hexdigest()}
    def open(self,key,start=None,end=None): return io.BytesIO(self.objects[key][start:None if end is None else end+1])
    def delete(self,key): self.objects.pop(key,None)
    def list(self,prefix,marker=None,limit=100):
        keys=sorted(k for k in self.objects if k.startswith(prefix) and (marker is None or k>marker))
        return {'items':[{'key':k,'size':len(self.objects[k])} for k in keys[:limit]],'next_marker':keys[limit-1] if len(keys)>limit else None}
main.create_database=lambda _:engine
main.Redis=lambda **_:cache
main.ObsObjectStore=MemoryObjectStore
settings=Settings(DatabaseSettings('unused',3306,'test_browser','test','test'),'unused',6379,'test',
                  'https://obs.example.test','test','test','test','test',AuthSettings(public_origin='https://127.0.0.1:4173'))
app=main.create_app(settings)

@app.post('/api/__test/control')
async def control(request:Request):
    if request.headers.get('X-Test-Control')!=account['control']:raise HTTPException(403)
    data=await request.json()
    if data['action']=='process_jobs':
        with Session(engine) as db:
            ids=list(db.scalars(select(ImageJob.id).where(ImageJob.state=='QUEUED')))
        for jid in ids:run_job(engine,request.app.state.object_store,job_settings,jid)
        return {'processed':len(ids)}
    with Session(engine) as db,db.begin():
        user=db.scalar(select(User).where(User.username==account['username']))
        if data['action']=='reset':
            from file_platform.models import File
            from sqlalchemy import update
            db.execute(update(ImageJob).values(active_attempt_id=None,result_file_id=None))
            for model in (JobOutbox,JobAttempt,ImageJob,WorkerHeartbeat):db.execute(delete(model))
            db.execute(update(File).values(current_version_id=None))
            for table in reversed(Base.metadata.sorted_tables):db.execute(delete(table))
            seed(db);cache.counts.clear();request.app.state.object_store.objects.clear()
        elif data['action']=='disable':user.status='DISABLED'
        elif data['action']=='readonly_space':
            from file_platform.models import Team,Membership
            team=Team(name='只读图片验收');db.add(team);db.flush()
            scope=AuthorizationScope(scope_type='TEAM',team_id=team.id);db.add(scope);db.flush()
            db.add(Membership(team_id=team.id,user_id=user.id))
            db.add(RoleBinding(user_id=user.id,role_id='team_reader',scope_id=scope.id,scope_type='TEAM',granted_by=user.id))
            space=db.scalar(select(Space).where(Space.owner_user_id==user.id))
            space.kind='TEAM';space.owner_user_id=None;space.team_id=team.id
        elif data['action']=='revoke':db.execute(delete(SessionRecord))
        else:raise HTTPException(400)
    return {'ok':True}

if __name__=='__main__':uvicorn.run(app,host='127.0.0.1',port=18080,access_log=False)
