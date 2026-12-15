import os
import runpy
import secrets
from pathlib import Path
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_jobs import setup_job
from test_files import files_client
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers
from file_platform.config import DatabaseSettings, FileSettings
from file_platform.database import create_database
from file_platform import jobs
from file_platform.cleanup import run_cleanup


@pytest.mark.mysql
def test_scoped_job_identities_and_concurrent_claim(setup_job, auth_engine):
    if os.environ.get('RUN_MYSQL_INTEGRATION')!='1':pytest.skip('Disposable MySQL required')
    config=DatabaseSettings.from_env()
    assert config.database.startswith('test_')
    root=Path(__file__).resolve().parents[1]
    policy=root/'ops/iam/provision_database.py'
    if not policy.exists():policy=root.parent/'ops/iam/provision_database.py'
    policies=runpy.run_path(str(policy))
    c,sid,cfg,submit=setup_job
    engines={}
    try:
        for role in ('API','WORKER','DISPATCHER','CLEANER'):
            name='test_m3_'+role.lower()
            password=secrets.token_hex(32)
            with auth_engine.begin() as db:
                db.execute(text(f"CREATE USER '{name}'@'%' IDENTIFIED BY :password"),{'password':password})
                for table, privileges in policies[role+'_GRANTS'].items():
                    db.execute(text(f"GRANT {privileges} ON `{config.database}`.`{table}` TO '{name}'@'%'")).close()
            engines[role]=create_database(replace(config,user=name,password=password))
        c.app.state.database=engines['API']
        jid=submit()
        assert jobs.dispatch(engines['DISPATCHER'],cfg,lambda _:None)==1
        jobs.record_worker_heartbeat(engines['WORKER'],cfg,'scoped-worker')
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts=list(pool.map(lambda _:jobs.claim(engines['WORKER'],cfg,jid),range(2)))
        assert sum(x is not None for x in attempts)==1
        a=next(x for x in attempts if x)
        assert jobs.heartbeat(engines['WORKER'],cfg,jid,a['attempt_id'])
        assert jobs.publish(engines['WORKER'],cfg,jid,a['attempt_id'],8,'b'*64)
        jobs.recover(engines['DISPATCHER'],cfg,queue_empty=True)
        assert run_cleanup(engines['CLEANER'],c.app.state.object_store,FileSettings())['errors']==0
        # Defensive purge cancellation must work with Cleaner grants, including
        # a running attempt, its reserved quota and the audit insertion.
        from sqlalchemy.orm import Session
        from file_platform.models import ImageJob, FileVersion, File, utc_now
        from file_platform.cleanup import begin_purge
        pending=submit(); assert jobs.claim(engines['WORKER'],cfg,pending)
        with jobs.transaction(engines['CLEANER']) as db:
            job=db.get(ImageJob,pending)
            source=db.get(FileVersion,job.input_version_id)
            begin_purge(db,db.get(File,source.file_id),utc_now())
        with Session(auth_engine) as db:assert db.get(ImageJob,pending).state=='CANCELLED'
        for role in ('WORKER','DISPATCHER'):
            for sql in ('SELECT * FROM sessions','UPDATE users SET display_name=display_name WHERE 1=0',
                        'CREATE TABLE denied_job_probe(id INT)','SELECT * FROM mysql.user'):
                with engines[role].connect() as db,pytest.raises(DBAPIError):db.execute(text(sql))
        for sql in ('INSERT INTO file_versions SELECT * FROM file_versions WHERE 1=0','INSERT INTO files SELECT * FROM files WHERE 1=0'):
            with engines['DISPATCHER'].connect() as db,pytest.raises(DBAPIError):db.execute(text(sql))
    finally:
        c.app.state.database=auth_engine
        for engine in engines.values():engine.dispose()
        with auth_engine.begin() as db:
            for role in ('api','worker','dispatcher','cleaner'):
                db.execute(text(f"DROP USER IF EXISTS 'test_m3_{role}'@'%'")).close()
