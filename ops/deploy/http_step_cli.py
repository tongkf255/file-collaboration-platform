"""Trusted HTTP observation entry for an already-owned FROZEN M4 operation.

No ownership acquisition, grants, migration, retry, backup or opening actions.
Caller installs reviewed API snapshot/network policy and protects kubeconfig.
The standalone command uses fixed root-owned configuration. This is one stage,
not the complete initial activation CLI.
"""
import argparse
import json
from pathlib import Path
import re

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform.config import DatabaseSettings
from file_platform.jobs import RESOURCE_FIELDS, resource_binding
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.initial_grants import database_identity
from ops.deploy.scheduled_backup import private_file
from ops.deploy.http_step import run_http_step
from ops.deploy.maintenance_http import service_url

CONFIG_PATH='/etc/file-platform-maintenance/http.json'


def validate_config(config):
    fields={'resources','binding','operation_id','epoch','context','cluster_uid','namespace_uid',
        'mysql','journal_directory','api_snapshot','request_id'}
    if not isinstance(config,dict) or set(config)!=fields:raise ValueError('Unexpected HTTP configuration')
    resources=config['resources']
    if (not isinstance(resources,dict) or set(resources)!=set(RESOURCE_FIELDS)
            or any(not isinstance(v,str) or not v for v in resources.values())
            or resource_binding(resources)!=config['binding']):raise ValueError('Invalid HTTP resource binding')
    ns=resources['POD_NAMESPACE'];service_url(ns)
    if (resources['MYSQL_HOST']!='mysql' or resources['MYSQL_PORT']!='3306'
            or (ns=='file-platform' and resources['MYSQL_DATABASE']!='file_platform')
            or (ns!='file-platform' and not re.fullmatch(r'test_[A-Za-z0-9_]{1,40}',resources['MYSQL_DATABASE']))):
        raise ValueError('Unexpected HTTP database target')
    for key,limit in [('operation_id',64),('request_id',48)]:
        if not isinstance(config[key],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,'+str(limit)+'}',config[key]):
            raise ValueError('Invalid operation/request identity')
    if type(config['epoch']) is not int or config['epoch']<1:raise ValueError('Existing maintenance epoch required')
    for key in ('context','cluster_uid','namespace_uid'):
        if not isinstance(config[key],str) or not config[key].strip() or len(config[key])>255:
            raise ValueError('Explicit trusted target required')
    db=config['mysql']
    if (not isinstance(db,dict) or set(db)!={'host','port','database','user','password_file','server_uuid'}
            or db['host']!='127.0.0.1' or type(db['port']) is not int or not 1024<=db['port']<=65535
            or db['database']!=resources['MYSQL_DATABASE'] or db['user']!='filemaintenance'
            or not isinstance(db['server_uuid'],str) or not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',db['server_uuid'])):
        raise ValueError('Dedicated maintenance identity and pinned server required')
    for path in (config['journal_directory'],config['api_snapshot'],db['password_file']):
        if not isinstance(path,str) or not Path(path).is_absolute():raise ValueError('Absolute private paths required')


def run(owner, *, config_path=CONFIG_PATH):
    # config_path is an internal isolation-test seam, not a CLI option.
    if not isinstance(owner,str) or not owner.strip() or len(owner)>128:raise ValueError('Existing owner required')
    config=json.loads(private_file(config_path));validate_config(config)
    private_directory(config['journal_directory'])
    snapshot=json.loads(private_file(config['api_snapshot'],limit=256*1024))
    db=config['mysql'];password=private_file(db['password_file']).decode().rstrip('\r\n')
    if not password:raise ValueError('Empty maintenance credential')
    settings=DatabaseSettings(db['host'],db['port'],db['database'],db['user'],password)
    engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,
        connect_args=dict(connect_timeout=5,read_timeout=20,write_timeout=20,init_command="SET time_zone = '+00:00'"))
    try:
        if database_identity(engine)!=(db['database'],db['server_uuid']):raise ValueError('Maintenance database identity mismatch')
        return run_http_step(engine,config['resources']['JOBS_ENVIRONMENT_ID'],config['binding'],
            config['operation_id'],owner,config['epoch'],request_id=config['request_id'],directory=config['journal_directory'],
            resource_config=config['resources'],context=config['context'],cluster_uid=config['cluster_uid'],
            namespace_uid=config['namespace_uid'],snapshot=snapshot)
    finally:engine.dispose()


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--owner',required=True)
    args=parser.parse_args()
    try:result=run(args.owner)
    except Exception as error:
        print(json.dumps(dict(status='STOPPED_RECONCILE',error_type=type(error).__name__)));return 1
    print(json.dumps(result));return 0


if __name__=='__main__':raise SystemExit(main())
