"""Trusted control-node first activation entry. Never opens business.

isolate establishes the announced maintenance boundary and stops there.
activate requires retained isolation and rechecks actual
nodes, MySQL and OBS through ActivationCollector; audit never claims readiness.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform.config import DatabaseSettings
from file_platform.jobs import RESOURCE_FIELDS, resource_binding
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.initial_activation import run_initial_activation
from ops.deploy.initial_job import render
from ops.deploy.scheduled_backup import private_file, trusted_parents, BACKUP_BUCKET

CONFIG_PATH = "/etc/file-platform-maintenance/initial.json"
CERTIFICATE_PATH = "/etc/file-platform-maintenance/entry-ca.pem"


def validate_config(config, *, allow_isolated=False):
    fields = {"resources", "binding", "operation_id", "context", "namespace_uid", "cluster_uid",
        "inventory", "known_hosts", "backup_directory", "release", "backup_bucket",
        "business_credentials", "backup_credentials", "mysql", "journal_directory", "migration_job"}
    if not isinstance(config, dict) or set(config) != fields:
        raise ValueError("Unexpected initial activation configuration")
    resources = config["resources"]
    isolated = (allow_isolated and isinstance(resources,dict)
        and isinstance(resources.get('POD_NAMESPACE'),str)
        and re.fullmatch(r'auth-check-[a-f0-9]{8}',resources['POD_NAMESPACE']))
    if (not isinstance(resources, dict) or set(resources) != set(RESOURCE_FIELDS)
            or any(not isinstance(v, str) or not v for v in resources.values())
            or (not isolated and resources["POD_NAMESPACE"] != "file-platform")
            or resources["MYSQL_DATABASE"] != ('test_auth' if isolated else 'file_platform')
            or resources["MYSQL_HOST"] != "mysql" or resources["MYSQL_PORT"] != "3306"
            or resources["OBS_ENDPOINT"] != "https://obs.cn-north-4.myhuaweicloud.com"
            or resources["OBS_BUCKET"] == config["backup_bucket"]
            or config["backup_bucket"] != BACKUP_BUCKET
            or resource_binding(resources) != config["binding"]):
        raise ValueError("Unexpected activation target or binding")
    if not re.fullmatch(r"[a-z0-9-]{1,64}", resources["JOBS_ENVIRONMENT_ID"]):
        raise ValueError("Invalid environment")
    if not isinstance(config["operation_id"],str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",config["operation_id"]):
        raise ValueError("Invalid operation identity")
    target=config['migration_job']
    if not isinstance(target,dict) or set(target)!={'image','node'}:
        raise ValueError('Explicit pinned migration Job target required')
    render(resources,operation_id=config['operation_id'],owner='configuration-validation',
        server_uuid='00000000-0000-0000-0000-000000000000',**target)
    for field in ("context","namespace_uid","cluster_uid","release"):
        if not isinstance(config[field],str) or not config[field].strip() or len(config[field])>255:
            raise ValueError("Explicit activation identity required")
    database=config["mysql"]
    if (not isinstance(database,dict) or set(database)!={"host","port","database","user","password_file"}
            or database["host"]!="127.0.0.1" or type(database["port"]) is not int
            or not 1024<=database["port"]<=65535 or database["database"]!=resources['MYSQL_DATABASE']
            or database["user"]!="filemigrate"):
        raise ValueError("Dedicated migration connection through local forward required")
    inventory=config["inventory"]
    if (not isinstance(inventory,dict) or set(inventory)!={"control","compute01","compute02"}
            or any(not isinstance(v,str) or not v for v in inventory.values())
            or len(set(inventory.values()))!=3):
        raise ValueError("Three distinct node identities required")
    for path in [*(config[k] for k in ("known_hosts","backup_directory","business_credentials",
            "backup_credentials","journal_directory")), database["password_file"]]:
        if not isinstance(path,str) or not Path(path).is_absolute():
            raise ValueError("Absolute trusted paths required")
    if config["business_credentials"]==config["backup_credentials"]:
        raise ValueError("Separate OBS read identities required")


def private_directory(path):
    trusted_parents(path)
    info=Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o700:
        raise ValueError("Private root-owned directory required")


def run(action, owner):
    if action not in ("audit","isolate","activate","restore-legacy","resume-closed-entry") or not isinstance(owner,str) or not owner.strip() or len(owner)>128:
        raise ValueError("Explicit action and owner required")
    config=json.loads(private_file(CONFIG_PATH))
    validate_config(config)
    # Validate all sensitive paths before any connection or intent creation.
    for key in ("known_hosts","business_credentials","backup_credentials"):
        private_file(config[key])
    password=None
    if action=='activate':
        password=private_file(config["mysql"]["password_file"]).decode().rstrip("\r\n")
        if not password:raise ValueError('Private migration credential required')
    if not os.environ.get("FP_SSH_PASSWORD"):
        raise ValueError("Private SSH credential required")
    for key in ("backup_directory","journal_directory"):
        private_directory(config[key])
    certificate = private_file(CERTIFICATE_PATH).decode() if action in ("isolate", "restore-legacy", "resume-closed-entry") else None
    collector=ActivationCollector(config["resources"],config["operation_id"],
        context=config["context"],namespace_uid=config["namespace_uid"],
        cluster_namespace_uid=config["cluster_uid"],inventory=config["inventory"],known_hosts=config["known_hosts"],
        backup_directory=Path(config["backup_directory"])/"pending",
        release=config["release"],backup_bucket=config["backup_bucket"],
        business_credentials=config["business_credentials"],backup_credentials=config["backup_credentials"])
    if action=="audit":
        report=collector.collect()
        return dict(status="AUDITED_ONLY",activation_executed=False,
            schema_revision=report["database"]["schema_revision"],captured_at=report["captured_at"])
    if action=="isolate":
        # Late import: the isolation module shares this entry's private-directory check.
        from ops.deploy.initial_isolation import isolate
        return isolate(collector,journal_directory=config["journal_directory"],certificate=certificate)
    if action=="restore-legacy":
        from ops.deploy.initial_restore import restore_legacy
        return restore_legacy(collector,journal_directory=config["journal_directory"],certificate=certificate)
    if action=="resume-closed-entry":
        from ops.deploy.initial_isolation_resume import resume_closed_entry
        return resume_closed_entry(collector,journal_directory=config["journal_directory"],certificate=certificate)
    database=config["mysql"]
    settings=DatabaseSettings(database["host"],database["port"],database["database"],database["user"],password)
    engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,
        connect_args=dict(connect_timeout=5,read_timeout=60,write_timeout=60,
            init_command="SET time_zone = '+00:00'"))
    try:
        return run_initial_activation(engine,collector,owner=owner,
            journal_directory=config["journal_directory"],**config['migration_job'])
    finally:
        engine.dispose()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("audit","isolate","activate","restore-legacy","resume-closed-entry"))
    parser.add_argument("--owner",required=True)
    args=parser.parse_args()
    try:
        result=run(args.action,args.owner)
    except Exception as error:
        # Exception text can include SQL/URLs; retain private journals for diagnosis.
        print(json.dumps(dict(status="STOPPED_RECONCILE",error_type=type(error).__name__)))
        return 1
    print(json.dumps(result))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
