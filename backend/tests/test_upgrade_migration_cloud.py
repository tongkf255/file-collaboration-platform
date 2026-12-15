"""Exercise the real kubectl installer only in a disposable namespace."""
import os,json,secrets,subprocess,sys
from pathlib import Path
import pytest
from sqlalchemy import text,create_engine
from sqlalchemy.exc import DBAPIError
from test_auth import auth_engine

@pytest.mark.mysql
def test_upgrade_installer_real_kubectl(auth_engine):
    namespace=os.environ.get('GRANT_TEST_NAMESPACE','')
    if not namespace.startswith('auth-check-') or os.environ.get('RUN_MYSQL_INTEGRATION')!='1':
        pytest.skip('Explicit disposable cluster required')
    sys.path.insert(0,str(Path(__file__).parents[1]))
    from ops.iam.upgrade_migration import upgrade
    context=subprocess.check_output(['kubectl','config','current-context'],text=True).strip()
    database=auth_engine.url.database
    assert database=='test_auth'
    password=secrets.token_hex(32)
    limited=None
    try:
        with auth_engine.begin() as conn:
            conn.execute(text("CREATE USER 'filemigrate'@'%' IDENTIFIED BY :pw"),dict(pw=password))
            partial=conn.scalar(text('SELECT @@GLOBAL.partial_revokes'))
            name=database if partial else database.replace('_',r'\_')
            conn.execute(text(f"GRANT SELECT,INSERT,UPDATE,CREATE,ALTER,INDEX,REFERENCES ON `{name}`.* TO 'filemigrate'@'%'"))
        obj=dict(apiVersion='v1',kind='Secret',metadata=dict(name='mysql-migration-auth',namespace=namespace,labels={'file-platform/identity':'filemigrate'}),type='Opaque',stringData=dict(password=password))
        subprocess.run(['kubectl','create','-f','-'],input=json.dumps(obj),text=True,check=True,capture_output=True)
        for _ in range(2):
            result=upgrade(context,namespace,database,'mysql-test')
            assert result['status']=='UPGRADE_GRANT_READY' and result['migration_executed'] is False
        limited=create_engine(auth_engine.url.set(username='filemigrate',password=password),hide_parameters=True)
        with limited.connect() as conn:
            conn.execute(text('DELETE FROM role_permissions WHERE 1=0'))
        with limited.connect() as conn,pytest.raises(DBAPIError):
            conn.execute(text('DELETE FROM users WHERE 1=0'))
        with auth_engine.begin() as conn:
            conn.execute(text(f"GRANT DELETE ON `{database}`.users TO 'filemigrate'@'%'"))
        with pytest.raises(RuntimeError,match='unreviewed'):
            upgrade(context,namespace,database,'mysql-test')
    finally:
        if limited is not None:limited.dispose()
        with auth_engine.begin() as conn:conn.execute(text("DROP USER IF EXISTS 'filemigrate'@'%'"))
        subprocess.run(['kubectl','-n',namespace,'delete','secret','mysql-migration-auth','--ignore-not-found'],check=True,capture_output=True)
