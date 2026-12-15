"""Bind an existing frozen backup child to a trusted cluster and SQL source.

Uses the installed backup writer identity; never begins or opens maintenance.
Caller supplies reviewed release/target and protects kubeconfig and source code.
This does not install backup scheduling or verify restore.
"""
from pathlib import Path
from file_platform.jobs import resource_binding
from file_platform.maintenance_backup import run_backup_step
from ops.deploy.cluster_target import verify_target
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.scheduled_backup import private_file
from ops.deploy.initial_grants import database_identity
from ops.deploy.release_component import database_state
from ops.deploy.maintenance_http import service_url


def check_isolated_directory(namespace,directory):
    if namespace!='file-platform' and Path('/root/'+namespace).resolve() not in Path(directory).resolve().parents:
        raise ValueError('Isolated backup requires its own private run directory')


@serialized
def run_bound_backup(engine,environment_id,binding,operation_id,owner,epoch,*,request_id,
        directory,release,resource_config,context,cluster_uid,namespace_uid,bucket):
    ns=resource_config.get('POD_NAMESPACE');service_url(ns)
    expected_database='file_platform' if ns=='file-platform' else 'test_auth'
    if (resource_config.get('JOBS_ENVIRONMENT_ID')!=environment_id or resource_binding(resource_config)!=binding
            or resource_config.get('MYSQL_DATABASE')!=expected_database
            or resource_config.get('MYSQL_HOST')!='mysql' or resource_config.get('MYSQL_PORT')!='3306'
            or bucket==resource_config.get('OBS_BUCKET')):
        raise ValueError('Bound source database and separate backup bucket required')
    private_directory(directory)
    check_isolated_directory(ns,directory)
    program='/opt/file-platform-backup/backup.py' if ns=='file-platform' else '/root/'+ns+'/ops/backup/backup.py'
    private_file(program,limit=1024*1024)
    owned=engine,environment_id,binding,operation_id,owner,epoch
    target=dict(context=context,cluster_uid=cluster_uid,namespace_uid=namespace_uid)
    verify_target(namespace=ns,**target)
    source=database_identity(engine)
    if source[0]!=expected_database:raise ValueError('Maintenance connection uses another database')
    def check():
        verify_target(namespace=ns,**target)
        if database_identity(engine)!=source or database_state(owned)['db_revision']!='0007_maintenance':
            raise ValueError('Backup source identity or frozen schema changed')
    check()
    return run_backup_step(*owned,request_id=request_id,directory=directory,release=release,
        target=dict(context=context,server_uuid=source[1],namespace=ns,bucket=bucket,program=program),check_target=check)
