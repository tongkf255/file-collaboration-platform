"""Exercise application/cleanup queries through their real restricted identities."""
import os
import runpy
import secrets
from pathlib import Path
from dataclasses import replace
import pytest
from sqlalchemy import text, event
from sqlalchemy.exc import DBAPIError
from test_files import files_client, create, put, complete
from test_auth import auth_engine, password_hash, account, cache, client, csrf_headers
from file_platform.config import DatabaseSettings, FileSettings
from file_platform.database import create_database
from file_platform.cleanup import run_cleanup


@pytest.mark.mysql
def test_real_scoped_database_identities(files_client, auth_engine):
    if os.environ.get('RUN_MYSQL_INTEGRATION')!='1': pytest.skip('Disposable MySQL required')
    config=DatabaseSettings.from_env()
    assert config.database.startswith('test_')
    root=Path(__file__).resolve().parents[1]
    policy=root/'ops/iam/provision_database.py'
    if not policy.exists(): policy=root.parent/'ops/iam/provision_database.py'
    grants=runpy.run_path(str(policy))
    engines=[]
    try:
        for user, rules in [('test_fileapi',grants['API_GRANTS']),('test_filecleaner',grants['CLEANER_GRANTS'])]:
            password=secrets.token_hex(32)
            with auth_engine.begin() as db:
                db.execute(text(f"CREATE USER '{user}'@'%' IDENTIFIED BY :password"),{'password':password})
                for table, privileges in rules.items():
                    db.execute(text(f"GRANT {privileges} ON `{config.database}`.`{table}` TO '{user}'@'%'")).close()
            engines.append(create_database(replace(config,user=user,password=password)))
        failures=[]
        for engine in engines:
            event.listen(engine,'handle_error',lambda ctx: failures.append(str(ctx.original_exception)))
        c,sid=files_client
        c.app.state.database=engines[0]
        response=create(c,sid)
        assert response.status_code==201,(response.text,failures)
        uid=response.json()['id']
        assert put(c,uid).status_code==200
        assert complete(c,uid).status_code==200
        item=c.get(f'/api/v1/spaces/{sid}/files').json()['items'][0]
        assert c.get(f"/api/v1/files/{item['id']}/versions/{item['current_version_id']}/content").content==b'hello'
        assert c.delete(f"/api/v1/files/{item['id']}",headers=csrf_headers(c)).status_code==200
        assert run_cleanup(engines[1],c.app.state.object_store,FileSettings())['deleted']==1
        uid=create(c,sid,name='cancel.txt').json()['id']
        assert c.delete(f'/api/v1/uploads/{uid}',headers=csrf_headers(c)).status_code==200
        assert run_cleanup(engines[1],c.app.state.object_store,FileSettings())['errors']==0
        for engine in engines:
            for sql in ['CREATE TABLE denied_probe (id INT)','SELECT * FROM mysql.user',
                        'UPDATE authorization_scopes SET scope_type=scope_type WHERE 1=0']:
                with engine.connect() as db,pytest.raises(DBAPIError): db.execute(text(sql))
        with engines[1].connect() as db,pytest.raises(DBAPIError):
            db.execute(text('UPDATE users SET display_name=display_name WHERE 1=0'))
        with engines[0].connect() as db,pytest.raises(DBAPIError):
            db.execute(text('DELETE FROM file_versions WHERE 1=0'))
    finally:
        files_client[0].app.state.database=auth_engine
        for engine in engines: engine.dispose()
        with auth_engine.begin() as db:
            for user in ('test_fileapi','test_filecleaner'): db.execute(text(f"DROP USER IF EXISTS '{user}'@'%'")).close()
