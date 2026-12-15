"""Explicit trusted opening command; no installation, takeover or retries.

The fixed private configuration contains reviewed templates and scheduler pins.
Opening only starts manual acceptance, never certifies business acceptance.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import shlex
import os
import stat
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform import maintenance as m
from file_platform.config import DatabaseSettings
from file_platform.jobs import resource_binding
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.scheduled_backup import private_file, trusted_parents
from ops.deploy.initial_grants import database_identity
from ops.deploy.release_component import database_state
from ops.deploy.opening_components import inspect_opening_components
from ops.deploy.opening_state import inspect_opening_state
from ops.deploy.http_step import run_http_step
from ops.deploy.backup_stage import run_bound_backup
from ops.deploy.workload_step import _save

CONFIG_PATH='/etc/file-platform-maintenance/opening.json'
_http=run_http_step.__wrapped__
_backup=run_bound_backup.__wrapped__


def installed_file(path, *, limit=4*1024*1024):
    """Public installed units may be 0644; secrets still use private_file."""
    if not Path(path).is_absolute():raise ValueError('Absolute installed path required')
    trusted_parents(path)
    fd=os.open(path,os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as source:
        info=os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or stat.S_IMODE(info.st_mode) not in (0o600,0o644):
            raise ValueError('Root-owned non-writable installed file required')
        data=source.read(limit+1)
    if len(data)>limit:raise ValueError('Installed file exceeds size limit')
    return data


def stable_properties(properties):
    result=dict(properties)
    for key in ('TimersCalendar','TimersMonotonic'):
        if key in result:
            result[key]=re.sub(r'; next_elapse=[^}]*', '', result[key])
    if 'ExecStart' in result:
        result['ExecStart']=re.sub(r'; start_time=[^}]*', '', result['ExecStart'])
    return result


def parse_systemd(output):
    result={}
    for line in output.splitlines():
        if '=' not in line:raise ValueError('Invalid systemd property output')
        key,value=line.split('=',1)
        if key in result:
            if key not in ('TimersCalendar','TimersMonotonic'):raise ValueError('Duplicate systemd property')
            result[key]+='\n'+value
        else:result[key]=value
    # Empty timer arrays are omitted by some systemd versions.
    return result


def check_schedules(config):
    """Compare actual scheduler configuration to reviewed private expectations."""
    s=config['schedules'];ns=config['resources']['POD_NAMESPACE']
    if set(s)!={'cleaner','files','systemd'} or not s['files']:
        raise ValueError('Reviewed cleaner and installed scheduler files required')
    cleaner=s['cleaner']
    pod=cleaner['spec']['jobTemplate']['spec']['template']['spec']
    containers=pod.get('containers',[])
    if cleaner['spec'].get('suspend',False) or len(containers)!=1:
        raise ValueError('Enabled reviewed cleaner required')
    container=containers[0]
    if container.get('image')!=config['manifest']['images']['api'] or container.get('command')!=['python','-m','file_platform.cleanup']:
        raise ValueError('M4 cleaner image and command required')
    env={v['name']:v for v in container.get('env',[])}
    if env.get('MAINTENANCE_ENABLED')!={'name':'MAINTENANCE_ENABLED','value':'1'}:
        raise ValueError('Cleaner maintenance gate required')
    for key in ('JOBS_ENVIRONMENT_ID','JOBS_ENVIRONMENT_BINDING'):
        if env.get(key)!={'name':key,'valueFrom':{'configMapKeyRef':{'name':'file-platform-jobs-config','key':key}}}:
            raise ValueError('Cleaner binding references required')
    for path,digest in s['files'].items():
        if not re.fullmatch('[a-f0-9]{64}',digest) or hashlib.sha256(installed_file(path)).hexdigest()!=digest:
            raise ValueError('Installed scheduler file drift')
    args=['kubectl','--context',config['context'],'--request-timeout=15s','-n',ns,'get','cronjob','file-platform-cleaner','-o','json']
    p=subprocess.run(args,capture_output=True,text=True,timeout=20,check=True)
    actual=json.loads(p.stdout);expected=s['cleaner']
    if (actual.get('metadata',{}).get('uid')!=expected.get('metadata',{}).get('uid')
            or actual.get('spec')!=expected.get('spec') or actual.get('metadata',{}).get('deletionTimestamp')):
        raise ValueError('Cleaner scheduler drift')
    if ns!='file-platform':
        if s['systemd'] is not None:raise ValueError('Isolated opening cannot inspect a replacement system scheduler')
        return
    expected=s['systemd']
    if not isinstance(expected,dict) or set(expected)!={'file-platform-backup.timer','file-platform-backup.service'}:
        raise ValueError('Pinned backup timer and service required')
    from ops.deploy import scheduled_backup
    path=scheduled_backup.CONFIG_PATH
    if path not in s['files']:raise ValueError('Pinned maintenance schedule configuration required')
    schedule=json.loads(private_file(path));scheduled_backup.validate_config(schedule)
    if (schedule['resource_config']!=config['resources'] or schedule['binding']!=config['binding']
            or schedule['release']!=config['manifest']['images']['api'] or schedule['backup_bucket']!=config['backup_bucket']):
        raise ValueError('Backup schedule target mismatch')
    if expected['file-platform-backup.timer'].get('ActiveState')!='active' or expected['file-platform-backup.timer'].get('UnitFileState')!='enabled':
        raise ValueError('Enabled active backup timer required')
    if 'ops.deploy.scheduled_backup' not in expected['file-platform-backup.service'].get('ExecStart',''):
        raise ValueError('Maintenance-aware backup entry required')
    check_systemd(expected,s['files'])


def check_systemd(expected,files):
    for unit,properties in expected.items():
        fields={'LoadState','ActiveState','UnitFileState','FragmentPath','DropInPaths'}
        fields |= {'TimersCalendar','TimersMonotonic','Unit','SubState'} if unit.endswith('.timer') else {'ExecStart','Environment','EnvironmentFiles','WorkingDirectory','User'}
        if set(properties)!=fields:
            raise ValueError('Exact scheduler property set required')
        paths=[properties['FragmentPath'],*shlex.split(properties['DropInPaths'])]
        if any(not p or not PurePosixPath(p).is_absolute() or p not in files for p in paths):
            raise ValueError('Every unit and drop-in must be pinned')
        if properties.get('EnvironmentFiles'):
            raise ValueError('Opening scheduler must use explicit Environment, not EnvironmentFiles')
        if properties['LoadState']!='loaded':raise ValueError('Loaded scheduler required')
        if unit.endswith('.timer') and properties['SubState']!='waiting':raise ValueError('Waiting backup timer required')
        if unit.endswith('.timer') and (properties['Unit']!='file-platform-backup.service' or not (properties['TimersCalendar'] or properties['TimersMonotonic'])):
            raise ValueError('Pinned backup timer trigger required')
        queried=list(properties)
        if unit.endswith('.timer'):queried+=['NextElapseUSecRealtime','NextElapseUSecMonotonic']
        p=subprocess.run(['systemctl','show',unit,'--no-pager',*[f'--property={k}' for k in queried]],capture_output=True,text=True,timeout=20,check=True)
        observed=parse_systemd(p.stdout)
        if unit.endswith('.service'):observed.setdefault('EnvironmentFiles','')
        if unit.endswith('.timer'):
            for key in ('TimersCalendar','TimersMonotonic'):observed.setdefault(key,'')
            triggers=[observed.pop(key,'') for key in ('NextElapseUSecRealtime','NextElapseUSecMonotonic')]
            if not any(value.strip().lower() not in ('','0','n/a','infinity') for value in triggers):
                raise ValueError('Backup timer has no next trigger')
        if stable_properties(observed)!=stable_properties(properties):raise ValueError('Backup scheduler drift')


def validate(config):
    fields={'resources','binding','operation_id','epoch','context','cluster_uid','namespace_uid','server_uuid','mysql','password_file','directory','backup_directory','backup_bucket','manifest','snapshots','schedules'}
    if not isinstance(config,dict) or set(config)!=fields:raise ValueError('Unexpected opening configuration')
    if type(config['epoch']) is not int or config['epoch']<1:raise ValueError('Positive maintenance epoch required')
    if resource_binding(config['resources'])!=config['binding']:raise ValueError('Resource binding mismatch')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',config['operation_id']):raise ValueError('Bounded operation required')
    if set(config['mysql'])!={'host','port','database'} or config['mysql']['host']!='127.0.0.1':raise ValueError('Private loopback SQL required')
    if config['mysql']['database']!=config['resources']['MYSQL_DATABASE']:raise ValueError('SQL target mismatch')
    if Path(config['directory']).resolve()==Path(config['backup_directory']).resolve():raise ValueError('Distinct journals required')


@serialized
def open_verified(engine,config,owner):
    validate(config)
    private_directory(config['directory']);private_directory(config['backup_directory'])
    root=Path(config['directory']);intent=root/'opening-intent.json'
    if intent.exists():raise ValueError('Existing opening intent requires reconciliation; never replay')
    resources=config['resources'];env=resources['JOBS_ENVIRONMENT_ID']
    owned=engine,env,config['binding'],config['operation_id'],owner,config['epoch']
    target={k:config[k] for k in ('context','cluster_uid','namespace_uid')}
    def check():
        if database_identity(engine)!=(config['mysql']['database'],config['server_uuid']):raise ValueError('SQL identity changed')
        observed=database_state(owned)
        if observed['db_revision']!='0007_maintenance' or not set(observed['retained_task_formats'])<=set(config['manifest']['consumed_task_schema_versions']):
            raise ValueError('Schema or retained task format mismatch')
    check()
    record=dict(environment_id=env,binding=config['binding'],operation_id=config['operation_id'],owner=owner,maintenance_epoch=config['epoch'],config_sha256=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest())
    _save(intent,record)
    try:
        m.heartbeat(*owned,ttl=900)
        components=inspect_opening_components(manifest=config['manifest'],snapshots=config['snapshots'],namespace=resources['POD_NAMESPACE'],check_owner=check,**target)
        check_schedules(config)
        http=_http(*owned,request_id='opening-http',directory=root,resource_config=resources,snapshot=config['snapshots']['api'],**target)
        if http['status']!='SERVICE_HTTP_CONFIRMED':raise ValueError('HTTP incomplete')
        backup=_backup(*owned,request_id='opening-backup',directory=config['backup_directory'],resource_config=resources,release=config['manifest']['images']['api'],bucket=config['backup_bucket'],**target)
        state=inspect_opening_state(*owned,backup_step_id=backup['step_id'])
        check();check_schedules(config)
        inspect_opening_components(manifest=config['manifest'],snapshots=config['snapshots'],namespace=resources['POD_NAMESPACE'],check_owner=check,**target)
        step=m.start_step(*owned,'verify','opening-verify')
        proof=dict(record,components=components,http=http,backup=backup,state=state,business_verified=False)
        digest=_save(root/'opening-verification.json',proof)
        check();m.finish_step(*owned,step,'opening:sha256:'+digest)
        inspect_opening_state(*owned,backup_step_id=backup['step_id']);check()
        m.complete(*owned)
        with m._transaction(engine) as conn:
            control=m._control(conn,env,config['binding'])
            if control['state']!='OPEN' or control['maintenance_epoch']!=config['epoch']:raise ValueError('Opening outcome uncertain')
        result=dict(record,status='OPEN_AWAITING_MANUAL_ACCEPTANCE',business_verified=False)
        _save(root/'opening-result.json',result)
        return result
    except Exception:
        # complete may have committed: never claim FROZEN or replay on failure.
        raise RuntimeError('Opening outcome requires reconciliation; inspect actual state and retained intent') from None


def run(owner,*,config_path=CONFIG_PATH):
    if not isinstance(owner,str) or not owner.strip() or len(owner)>128:raise ValueError('Existing owner required')
    config=json.loads(private_file(config_path,limit=256*1024));validate(config)
    if config_path==CONFIG_PATH and config['resources']['POD_NAMESPACE']!='file-platform':raise ValueError('Formal configuration target mismatch')
    password=private_file(config['password_file']).decode().rstrip('\r\n')
    if not password:raise ValueError('Empty SQL credential')
    db=config['mysql'];settings=DatabaseSettings(db['host'],db['port'],db['database'],'filemaintenance',password)
    engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,connect_args=dict(connect_timeout=5,read_timeout=60,write_timeout=60,init_command="SET time_zone = '+00:00'"))
    try:return open_verified(engine,config,owner)
    finally:engine.dispose()


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--owner',required=True)
    args=parser.parse_args()
    try:result=run(args.owner)
    except Exception as error:
        print(json.dumps(dict(status='RECONCILE_REQUIRED',error_type=type(error).__name__)));return 1
    print(json.dumps(result));return 0


if __name__=='__main__':raise SystemExit(main())
