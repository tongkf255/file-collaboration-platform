"""Data-only migration with a disposable, restricted migration identity."""
import os
import secrets
from pathlib import Path
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from alembic.config import Config
from alembic import command
from test_auth import auth_engine

@pytest.mark.mysql
def test_0008_requires_only_role_table_delete(auth_engine):
    if os.environ.get('RUN_MYSQL_INTEGRATION') != '1':
        pytest.skip('Disposable MySQL required')
    database=auth_engine.url.database
    assert database.startswith('test_')
    username='test_migrate_'+secrets.token_hex(4)
    password=secrets.token_hex(32)
    limited=None
    try:
        with auth_engine.begin() as conn:
            assert conn.scalar(text('SELECT COUNT(*) FROM users'))==0
            assert conn.scalar(text('SELECT COUNT(*) FROM environment_controls'))==0
            conn.execute(text(f"CREATE USER '{username}'@'%' IDENTIFIED BY :password"),dict(password=password))
            partial=conn.scalar(text('SELECT @@GLOBAL.partial_revokes'))
            grant_db=database if partial else database.replace('_',r'\_')
            conn.execute(text(f"GRANT SELECT,INSERT,UPDATE,CREATE,ALTER,INDEX,REFERENCES ON `{grant_db}`.* TO '{username}'@'%'"))
            conn.execute(text("UPDATE alembic_version SET version_num='0007_maintenance'"))
        limited=create_engine(auth_engine.url.set(username=username,password=password),hide_parameters=True)
        with limited.connect() as conn,pytest.raises(DBAPIError):
            conn.exec_driver_sql('DELETE FROM role_permissions WHERE 1=0')
        with auth_engine.begin() as conn:
            conn.execute(text(f"GRANT DELETE ON `{database}`.role_permissions TO '{username}'@'%'"))
        with limited.connect() as conn:
            config=Config(str(Path(__file__).parents[1]/'alembic.ini'))
            config.attributes['connection']=conn
            command.upgrade(config,'0008_file_actions');conn.commit()
            command.upgrade(config,'0008_file_actions');conn.commit()
            assert conn.scalar(text('SELECT version_num FROM alembic_version'))=='0008_file_actions'
            rows=set(conn.execute(text("SELECT role_id,permission_key FROM role_permissions WHERE permission_key IN ('file.download','file.delete') AND role_id IN ('team_reader','team_collaborator','team_owner')")).tuples())
            assert rows=={('team_collaborator','file.download'),('team_owner','file.download'),('team_owner','file.delete')}
        with limited.connect() as conn,pytest.raises(DBAPIError):
            conn.exec_driver_sql('DELETE FROM users WHERE 1=0')
    finally:
        if limited is not None:limited.dispose()
        with auth_engine.begin() as conn:
            conn.execute(text(f"DROP USER IF EXISTS '{username}'@'%'"))
