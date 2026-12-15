"""Explicit first-release credential bridge. No SQL mutation or service action."""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform.config import DatabaseSettings
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_release_cli import CONFIG_PATH, validate_config
from ops.deploy.scheduled_backup import private_file, trusted_parents
from ops.deploy.cluster_target import verify_target
from ops.deploy.initial_grants import database_identity


def bootstrap_reference(pod):
    containers=pod['spec']['containers']
    mysql=[c for c in containers if c.get('name')=='mysql']
    if len(mysql)!=1:raise ValueError('One MySQL container required')
    mounts=[v for v in mysql[0].get('volumeMounts',[]) if v.get('mountPath')=='/run/mysql-auth' and not v.get('subPath')]
    if len(mounts)!=1:raise ValueError('Explicit MySQL credential mount required')
    volumes=[v for v in pod['spec']['volumes'] if v['name']==mounts[0]['name']]
    if len(volumes)!=1 or 'secret' not in volumes[0]:raise ValueError('Direct Secret volume required')
    source=volumes[0]['secret'];items=source.get('items')
    keys=[v['key'] for v in items if v.get('path')=='root-password'] if items is not None else ['root-password']
    if len(keys)!=1:raise ValueError('One root credential key required')
    return source['secretName'],keys[0]


@serialized
def prepare(role):
    if role not in ('bootstrap','maintenance'):raise ValueError('Explicit role required')
    config=json.loads(private_file(CONFIG_PATH,limit=262144));validate_config(config)
    a=config['activation'];namespace=a['resources']['POD_NAMESPACE']
    if namespace!='file-platform':raise ValueError('Fixed formal target required')
    target=dict(context=a['context'],namespace=namespace,cluster_uid=a['cluster_uid'],namespace_uid=a['namespace_uid'])
    verify_target(**target)
    def read(kind,name):
        p=subprocess.run(['kubectl','--context',a['context'],'-n',namespace,'--request-timeout=15s','get',kind,name,'-o','json'],capture_output=True,text=True,check=True,timeout=20)
        return json.loads(p.stdout)
    bootstrap_user=config.get('bootstrap_user','root')
    name,key=(bootstrap_reference(read('pod','mysql-0')) if bootstrap_user=='root' else ('mysql-migration-auth','password')) if role=='bootstrap' else ('mysql-maintenance-auth','password')
    secret=read('secret',name)
    password=base64.b64decode(secret['data'][key],validate=True).decode()
    if not password:raise ValueError('Empty credential')
    db=a['mysql'];user=bootstrap_user if role=='bootstrap' else 'filemaintenance'
    settings=DatabaseSettings(db['host'],db['port'],db['database'],user,password)
    engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,connect_args=dict(connect_timeout=5,read_timeout=10,write_timeout=10))
    try:
        if database_identity(engine)!=(db['database'],config['server_uuid']):raise ValueError('SQL target differs')
    finally:engine.dispose()
    verify_target(**target)
    path=Path(config['bootstrap_password_file' if role=='bootstrap' else 'maintenance_password_file'])
    expected=Path('/etc/file-platform-maintenance')/(('migration-password' if bootstrap_user=='filemigrate' else 'bootstrap-password') if role=='bootstrap' else 'maintenance-password')
    if path!=expected:raise ValueError('Fixed credential destination required')
    trusted_parents(path);data=password.encode()
    if path.exists() or path.is_symlink():
        if private_file(path)!=data:raise ValueError('Existing credential differs; reconcile')
        return dict(status='CREDENTIAL_ALREADY_MATCHES',role=role)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as output:output.write(data);output.flush();os.fsync(output.fileno())
    if private_file(path)!=data:raise ValueError('Credential file verification failed')
    return dict(status='CREDENTIAL_PREPARED',role=role)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('role',choices=('bootstrap','maintenance'));args=parser.parse_args()
    try:result=prepare(args.role)
    except Exception as error:
        print(json.dumps(dict(status='STOPPED_RECONCILE',error_type=type(error).__name__)));return 1
    print(json.dumps(result));return 0

if __name__=='__main__':raise SystemExit(main())
