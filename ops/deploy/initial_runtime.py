"""Start reviewed M4 components, verify frozen HTTP, then take a bound backup.

Caller must first install and verify identities/candidate contracts and isolate
legacy writers. No migration, privilege setup, business verification or reopen.
"""
from pathlib import Path
import re
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_components import run_initial_components
from ops.deploy.http_step import run_http_step
from ops.deploy.backup_stage import run_bound_backup
from ops.deploy.initial_grants import database_identity
from ops.deploy.release_component import database_state
from ops.deploy.initial_activation_cli import private_directory
from file_platform.maintenance_activation import _save

_components=run_initial_components.__wrapped__
_http=run_http_step.__wrapped__
_backup=run_bound_backup.__wrapped__


@serialized
def run_initial_runtime(engine,environment_id,binding,operation_id,owner,epoch,*,request_id,
        directory,resource_config,context,cluster_uid,namespace_uid,image,backup_directory,bucket):
    if not isinstance(request_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,12}',request_id):
        raise ValueError('Bounded runtime request required')
    private_directory(directory);private_directory(backup_directory)
    if bucket==resource_config.get('OBS_BUCKET'):
        raise ValueError('Separate backup bucket required')
    directory=Path(directory);intent=directory/('initial-runtime-'+request_id+'-intent.json')
    if intent.exists():raise ValueError('Existing runtime intent requires reconciliation')
    owned=engine,environment_id,binding,operation_id,owner,epoch
    source=database_identity(engine)
    if source[0]!=resource_config.get('MYSQL_DATABASE'):
        raise ValueError('Runtime database target mismatch')
    def check():
        if database_identity(engine)!=source or database_state(owned)['db_revision']!='0007_maintenance':
            raise ValueError('Runtime database or ownership changed')
    check()
    target=dict(resource_config=resource_config,context=context,cluster_uid=cluster_uid,namespace_uid=namespace_uid)
    record=dict(environment_id=environment_id,binding=binding,operation_id=operation_id,owner=owner,
        maintenance_epoch=epoch,request_id=request_id,server_uuid=source[1],image=image,status='INTENT')
    _save(intent,record)
    try:
        components=_components(*owned,request_id=request_id+'-components',directory=directory,**target,image=image)
        if components.get('status')!='INITIAL_COMPONENTS_READY':raise ValueError('Components incomplete')
        check()
        http=_http(*owned,request_id=request_id+'-http',directory=directory,**target,snapshot=components['api_snapshot'])
        if http.get('status')!='SERVICE_HTTP_CONFIRMED':raise ValueError('HTTP incomplete')
        check()
        backup=_backup(*owned,request_id=request_id+'-backup',directory=backup_directory,**target,release=image,bucket=bucket)
        if backup.get('status')!='SUCCEEDED':raise ValueError('Backup incomplete')
        check()
        result=dict(record,status='INITIAL_RUNTIME_BACKED_UP',components=components,http=http,backup=backup,business_verified=False)
        _save(directory/('initial-runtime-'+request_id+'-result.json'),result)
        return result
    except Exception:
        raise RuntimeError('Initial runtime requires reconciliation; retain intent and maintenance') from None
