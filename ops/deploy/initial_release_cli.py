"""Two-stage first-enable entry; both stages leave business closed.

install requires externally established legacy isolation. Between commands the
operator must verify effective identities, candidate contracts and zero-replica
templates. runtime does not infer those checks from the installation journal.
No ownership takeover, retry, legacy restore or opening command is provided.
"""
import argparse
import json
import os
from pathlib import Path
import re
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform.config import DatabaseSettings
from ops.deploy.initial_activation_cli import validate_config as validate_activation, private_directory
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.initial_install import run_initial_install
from ops.deploy.initial_runtime import run_initial_runtime
from ops.deploy.initial_grants import database_identity
from ops.deploy.scheduled_backup import private_file

CONFIG_PATH='/etc/file-platform-maintenance/release.json'


def validate_config(config, *, allow_isolated=False):
    fields={'activation','server_uuid','bootstrap_password_file','maintenance_password_file',
        'runtime_directory','runtime_backup_directory','request_id'}
    if not isinstance(config,dict) or set(config) not in (fields,fields|{'bootstrap_user'}):raise ValueError('Unexpected release configuration')
    if config.get('bootstrap_user','root') not in ('root','filemigrate'):raise ValueError('Unsupported bootstrap identity')
    validate_activation(config['activation'],allow_isolated=allow_isolated)
    if not isinstance(config['server_uuid'],str) or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',config['server_uuid']):
        raise ValueError('Pinned SQL server UUID required')
    if not isinstance(config['request_id'],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,12}',config['request_id']):
        raise ValueError('Bounded runtime request required')
    for key in ('bootstrap_password_file','maintenance_password_file','runtime_directory','runtime_backup_directory'):
        if not isinstance(config[key],str) or not Path(config[key]).is_absolute():raise ValueError('Absolute private path required')
    a=config['activation']
    directories=[a['journal_directory'],a['backup_directory'],config['runtime_directory'],config['runtime_backup_directory']]
    if len({Path(p).resolve() for p in directories})!=4:raise ValueError('Distinct stage directories required')


def check_install_result(config,owner):
    a=config['activation']
    result=json.loads(private_file(Path(a['journal_directory'])/'initial-install-result.json',limit=256*1024))
    expected=dict(status='INITIAL_IDENTITIES_INSTALLED',environment_id=a['resources']['JOBS_ENVIRONMENT_ID'],
        binding=a['binding'],operation_id=a['operation_id'],owner=owner,server_uuid=config['server_uuid'],
        image=a['migration_job']['image'],context=a['context'],cluster_uid=a['cluster_uid'],namespace_uid=a['namespace_uid'])
    if any(result.get(k)!=v for k,v in expected.items()):raise ValueError('Installation result does not match release')
    activation=result.get('activation',{})
    if (activation.get('status')!='FROZEN' or type(activation.get('maintenance_epoch')) is not int
            or activation['maintenance_epoch']!=1 or activation.get('operation_id')!=a['operation_id']
            or activation.get('environment_id')!=expected['environment_id']
            or result.get('grants',{}).get('status')!='GRANTS_INSTALLED'):
        raise ValueError('Installation phase incomplete')


def run(action,owner,*,config_path=CONFIG_PATH):
    if action not in ('install','runtime') or not isinstance(owner,str) or not owner.strip() or len(owner)>128:
        raise ValueError('Explicit stage and existing owner required')
    config=json.loads(private_file(config_path))
    # Alternate paths are a test seam, not a command-line option.
    validate_config(config,allow_isolated=config_path!=CONFIG_PATH)
    a=config['activation'];db=a['mysql'];engines=[]
    for path in (a['journal_directory'],a['backup_directory'],config['runtime_directory'],config['runtime_backup_directory']):
        private_directory(path)
    if action=='runtime':check_install_result(config,owner)
    if action=='install':
        for key in ('known_hosts','business_credentials','backup_credentials'):private_file(a[key])
        if not os.environ.get('FP_SSH_PASSWORD'):raise ValueError('Private SSH credential required')
        credentials=[('filemigrate',db['password_file']),(config.get('bootstrap_user','root'),config['bootstrap_password_file'])]
    else:credentials=[('filemaintenance',config['maintenance_password_file'])]
    passwords=[private_file(path).decode().rstrip('\r\n') for _,path in credentials]
    if not all(passwords):raise ValueError('Empty SQL credential')
    try:
        for (user,_),password in zip(credentials,passwords):
            settings=DatabaseSettings(db['host'],db['port'],db['database'],user,password)
            engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,
                connect_args=dict(connect_timeout=5,read_timeout=60,write_timeout=60,init_command="SET time_zone = '+00:00'"))
            engines.append(engine)
            if database_identity(engine)!=(db['database'],config['server_uuid']):raise ValueError('Release database identity mismatch')
        if action=='install':
            collector=ActivationCollector(a['resources'],a['operation_id'],context=a['context'],namespace_uid=a['namespace_uid'],
                cluster_namespace_uid=a['cluster_uid'],inventory=a['inventory'],known_hosts=a['known_hosts'],
                backup_directory=Path(a['backup_directory'])/'pending',release=a['release'],backup_bucket=a['backup_bucket'],
                business_credentials=a['business_credentials'],backup_credentials=a['backup_credentials'])
            return run_initial_install(*engines,collector,owner=owner,journal_directory=a['journal_directory'],**a['migration_job'])
        return run_initial_runtime(engines[0],a['resources']['JOBS_ENVIRONMENT_ID'],a['binding'],a['operation_id'],owner,1,
            request_id=config['request_id'],directory=config['runtime_directory'],resource_config=a['resources'],
            context=a['context'],cluster_uid=a['cluster_uid'],namespace_uid=a['namespace_uid'],image=a['migration_job']['image'],
            backup_directory=config['runtime_backup_directory'],bucket=a['backup_bucket'])
    finally:
        for engine in engines:engine.dispose()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('install','runtime'));parser.add_argument('--owner',required=True)
    args=parser.parse_args()
    try:result=run(args.action,args.owner)
    except Exception as error:
        print(json.dumps(dict(status='STOPPED_RECONCILE',error_type=type(error).__name__)));return 1
    print(json.dumps(dict(status=result['status'],business_verified=False)));return 0


if __name__=='__main__':raise SystemExit(main())
