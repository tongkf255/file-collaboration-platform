"""Bounded standalone cleanup, with durable claims and no Redis dependency.

Only known unreferenced garbage is deleted. Unknown keys are quarantined for
operator investigation. Network calls never run inside a database transaction.
"""
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
import argparse
import json
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from .models import AuthorizationScope, UploadSession, ObjectRecord, FileVersion, CleanupEvent, CleanupCursor, File, DownloadLease, SpaceQuota
from .m2 import db_now, terminate, TERMINAL
from .config import DatabaseSettings, FileSettings, required, secret_file
from .database import create_database
from .object_store import ObsObjectStore, StorageError
from .jobs import input_protected, cancel_input, OUTPUT_PREFIX
from .maintenance_gate import background_execution

PREFIX = 'm2/objects/'

@contextmanager
def transaction(engine):
    with Session(engine) as db, db.begin():
        db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key=='platform').with_for_update())
        yield db

def begin_purge(db, file, now):
    """Make recovery impossible before scheduling any irreversible object I/O."""
    if file.purged_at is not None: return
    cancel_input(db, file.id)
    file.purged_at=now
    file.name_key=None  # Release the unique filename only after recovery ends.
    # Existing downloads keep their full bounded lifetime. New ones are denied.
    downloads=db.scalar(select(func.max(DownloadLease.expires_at)).where(DownloadLease.expires_at>now))
    after=max(now,downloads or now)
    for obj in db.scalars(select(ObjectRecord).join(FileVersion,FileVersion.object_id==ObjectRecord.id).where(FileVersion.file_id==file.id)):
        if obj.state=='LIVE':
            obj.state='GARBAGE';obj.delete_after=after


def protected_reference(db, oid):
    return db.scalar(select(FileVersion.id).join(File,FileVersion.file_id==File.id).where(
        FileVersion.object_id==oid,File.purged_at.is_(None)))


def run_cleanup(engine, store, config, *, batch=100, byte_limit=1024*1024*1024, marker=None):
    with background_execution(engine, 'cleaner'):
        result = _run_cleanup(engine, store, config, batch=batch, byte_limit=byte_limit, marker=marker)
        if result['errors'] and getattr(engine, '_fp_maintenance', None) is not None:
            raise StorageError('Cleanup outcome requires maintenance reconciliation')
        return result


def _run_cleanup(engine, store, config, *, batch=100, byte_limit=1024*1024*1024, marker=None):
    if not 1<=batch<=1000 or byte_limit<=0: raise ValueError('Invalid cleanup limits')
    result={'expired':0,'deleted':0,'quarantined':0,'errors':0,'next_marker':None}
    with transaction(engine) as db:
        now=db_now(db)
        for file in db.scalars(select(File).where(File.deleted_at.is_not(None),File.purged_at.is_(None),File.purge_after<=now).order_by(File.purge_after).limit(batch)):
            begin_purge(db,file,now)
        uploads=db.scalars(select(UploadSession).where(UploadSession.state.not_in(TERMINAL),UploadSession.expires_at<=now).order_by(UploadSession.expires_at).limit(batch))
        for u in uploads:
            terminate(db,u,'EXPIRED',config);result['expired']+=1
    # Claims survive restarts. A failed or interrupted delete may be retried only
    # after its lease expires; publication never accepts DELETING objects.
    consumed=0
    with transaction(engine) as db:
        ids=list(db.scalars(select(ObjectRecord.id).where(ObjectRecord.state.in_(['GARBAGE','DELETING']),ObjectRecord.delete_after<=db_now(db)).order_by(ObjectRecord.delete_after).limit(batch)))
    for oid in ids:
        with transaction(engine) as db:
            o=db.get(ObjectRecord,oid);now=db_now(db)
            if o.state not in {'GARBAGE','DELETING'} or (o.lease_until and o.lease_until>now): continue
            if input_protected(db, oid): continue
            if not o.object_key.startswith((PREFIX, OUTPUT_PREFIX)) or protected_reference(db,oid):
                o.state='QUARANTINED';db.add(CleanupEvent(object_id=oid,action='quarantine_reference',outcome='SUCCESS'));continue
            if consumed+o.size>byte_limit: continue
            consumed+=o.size;o.state='DELETING';o.lease_until=now+timedelta(seconds=config.operation_seconds)
            key=o.object_key;claim=o.lease_until
        try:
            store.delete(key)
            if store.stat(key) is not None: raise StorageError('Deletion not confirmed')
            success=True
        except StorageError:
            success=False
        with transaction(engine) as db:
            o=db.get(ObjectRecord,oid)
            if o.state!='DELETING' or o.lease_until!=claim: continue
            # Defensive recheck, even though publication rejects our claim.
            referenced=protected_reference(db,oid)
            if referenced: o.state='QUARANTINED';success=False
            elif success:
                o.state='DELETED';o.lease_until=None
                version=db.scalar(select(FileVersion).where(FileVersion.object_id==oid))
                if version is not None:
                    file=db.get(File,version.file_id)
                    q=db.get(SpaceQuota,file.space_id)
                    q.used_bytes-=version.size
            db.add(CleanupEvent(object_id=oid,action='delete',outcome='SUCCESS' if success else 'FAILED'))
            result['deleted' if success else 'errors']+=1
    for prefix, cursor_name in ((PREFIX, 'objects'), (OUTPUT_PREFIX, 'job-objects')):
        with transaction(engine) as db:
            cursor=db.get(CleanupCursor,cursor_name)
            if cursor is None:
                cursor=CleanupCursor(name=cursor_name);db.add(cursor)
            start=cursor.marker if marker is None or prefix != PREFIX else marker
        page=store.list(prefix,marker=start,limit=batch)
        with transaction(engine) as db:
            for item in page['items']:
                key=item['key']
                if not key.startswith(prefix): continue
                if db.scalar(select(ObjectRecord.id).where(ObjectRecord.object_key==key)): continue
                o=ObjectRecord(object_key=key,size=item['size'],state='QUARANTINED')
                db.add(o);db.flush();db.add(CleanupEvent(object_id=o.id,action='quarantine_unknown',outcome='SUCCESS'))
                result['quarantined']+=1
            cursor=db.get(CleanupCursor,cursor_name)
            if (marker is None or prefix != PREFIX) and cursor.marker==start:
                cursor.marker=page.get('next_marker')
        result['next_marker' if prefix == PREFIX else 'next_job_marker']=page.get('next_marker')
    return result

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',type=int,default=100)
    parser.add_argument('--byte-limit',type=int,default=1024*1024*1024)
    parser.add_argument('--marker')
    args=parser.parse_args()
    engine=create_database(DatabaseSettings.from_env())
    settings=SimpleNamespace(obs_endpoint=required('OBS_ENDPOINT'),obs_bucket=required('OBS_BUCKET'),
        obs_access_key=secret_file('OBS_ACCESS_KEY_ID_FILE'),obs_secret_key=secret_file('OBS_SECRET_ACCESS_KEY_FILE'))
    try:
        result=run_cleanup(engine,ObsObjectStore(settings),FileSettings.from_env(),batch=args.batch,byte_limit=args.byte_limit,marker=args.marker)
        print(json.dumps(result))
        if result['errors']: raise SystemExit(1)
    finally: engine.dispose()

if __name__=='__main__': main()
