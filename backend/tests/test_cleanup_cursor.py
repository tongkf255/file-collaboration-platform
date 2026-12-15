from types import SimpleNamespace
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_auth import auth_engine
from file_platform.models import AuthorizationScope, CleanupCursor, ObjectRecord, CleanupEvent
from file_platform.cleanup import run_cleanup
from file_platform.config import FileSettings


def test_cleanup_advances_persisted_cursor_and_wraps(auth_engine):
    class Store:
        markers=[]
        def list(self, prefix, marker=None, limit=100):
            self.markers.append((prefix,marker))
            suffix='a' if marker is None else 'b'
            key=prefix+'cursor-test-'+suffix
            return {'items':[{'key':key,'size':1}], 'next_marker':key if marker is None else None}
    store=Store()
    with Session(auth_engine) as db, db.begin():
        if not db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform')):
            db.add(AuthorizationScope(scope_type='PLATFORM',platform_key='platform'))
        for name in ('objects','job-objects'):
            cursor=db.get(CleanupCursor,name)
            if cursor: cursor.marker=None
    try:
        run_cleanup(auth_engine,store,FileSettings(),batch=1)
        run_cleanup(auth_engine,store,FileSettings(),batch=1)
        assert store.markers == [('m2/objects/',None),('m3/jobs/',None),
            ('m2/objects/','m2/objects/cursor-test-a'),('m3/jobs/','m3/jobs/cursor-test-a')]
        with Session(auth_engine) as db:
            assert db.get(CleanupCursor,'objects').marker is None
            assert db.get(CleanupCursor,'job-objects').marker is None
            objects=list(db.scalars(select(ObjectRecord).where(ObjectRecord.object_key.like('%/cursor-test-%'))))
            assert len(objects)==4 and all(o.state=='QUARANTINED' for o in objects)
    finally:
        with Session(auth_engine) as db,db.begin():
            for o in db.scalars(select(ObjectRecord).where(ObjectRecord.object_key.like('%/cursor-test-%'))):
                for e in db.scalars(select(CleanupEvent).where(CleanupEvent.object_id==o.id)): db.delete(e)
                db.flush();db.delete(o)
            db.delete(db.get(CleanupCursor,'objects'))
            db.delete(db.get(CleanupCursor,'job-objects'))
