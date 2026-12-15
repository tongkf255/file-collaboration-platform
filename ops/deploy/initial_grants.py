"""Install grants under existing FROZEN ownership; never retries or opens traffic.

Trusted caller supplies a bootstrap control engine (operator may not exist yet),
protected target configuration and durable directory, and keeps legacy writers
isolated. A timed-out remote SQL request must be reconciled before takeover.
Installation does not prove effective privileges or application health.
"""
import hashlib
from pathlib import Path
import re
import time
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.iam.provision_database import provision
from ops.deploy.cluster_target import verify_target
from ops.deploy.initial_action_lock import serialized
from ops.deploy.release_component import database_state
from ops.deploy.workload_step import _save, _check_running


def database_identity(engine):
    with engine.connect().execution_options(fp_maintenance_control=True) as conn:
        return conn.scalar(text('SELECT DATABASE()')), conn.scalar(text('SELECT @@server_uuid'))


@serialized
def run_initial_grants(engine, environment_id, binding, operation_id, owner, epoch, *,
        request_id, directory, resource_config, context, cluster_uid, namespace_uid, pod='mysql-0'):
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', request_id):
        raise ValueError('Bounded grant request identity required')
    directory = Path(directory).resolve()
    namespace, database = resource_config.get('POD_NAMESPACE'), resource_config.get('MYSQL_DATABASE')
    if (not directory.is_dir() or resource_config.get('JOBS_ENVIRONMENT_ID') != environment_id
            or resource_binding(resource_config) != binding
            or (namespace == 'file-platform' and (database != 'file_platform' or pod != 'mysql-0'))
            or (namespace != 'file-platform' and (not re.fullmatch(r'auth-check-[a-f0-9]{8}', namespace or '')
                or not isinstance(database,str) or not database.startswith('test_') or pod != 'mysql-test'))):
        raise ValueError('Trusted database target and private durable directory required')
    target = dict(context=context, cluster_uid=cluster_uid, namespace_uid=namespace_uid)
    verify_target(namespace=namespace, **target)
    owned = engine, environment_id, binding, operation_id, owner, epoch
    observed = database_state(owned)
    actual_database, server_uuid = database_identity(engine)
    if (observed['db_revision'] != '0007_maintenance' or actual_database != database
            or not isinstance(server_uuid,str) or not re.fullmatch(r'[a-f0-9-]{36}',server_uuid)):
        raise ValueError('Frozen schema 0007 and matching database identity required')
    key = hashlib.sha256((operation_id+':'+request_id).encode()).hexdigest()
    intent = directory / ('initial-grants-'+key+'-intent.json')
    if intent.exists():
        raise ValueError('Existing grant intent requires reconciliation; no replay')
    record = dict(environment_id=environment_id,binding=binding,operation_id=operation_id,
        owner=owner,maintenance_epoch=epoch,request_id=request_id,target=target,namespace=namespace,
        database=database,server_uuid=server_uuid,pod=pod)
    _save(intent,record)
    try:
        step = m.start_step(*owned,'publish',request_id)
        m.heartbeat(*owned,ttl=900)
        deadline = time.monotonic()+600
        def check_authority():
            if time.monotonic() >= deadline:
                raise TimeoutError('Grant installation deadline exceeded')
            _check_running(owned,step)
        check_authority()
        provision(namespace=namespace,database=database,pod=pod,**target,
                  expected_server_uuid=server_uuid,check_authority=check_authority)
        check_authority()
        if database_state(owned)!=observed or database_identity(engine)!=(actual_database,server_uuid):
            raise RuntimeError('Database changed during grant installation')
        check_authority()
        summary=dict(record,step_id=step,status='GRANTS_INSTALLED',privileges_verified=False)
        digest=_save(directory / ('initial-grants-'+key+'-result.json'),summary)
        evidence='initial-grants:'+step+':sha256:'+digest
        m.finish_step(*owned,step,evidence)
        return dict(status='GRANTS_INSTALLED',privileges_verified=False,evidence_ref=evidence)
    except Exception:
        try:
            m.mark_reconcile(*owned,'Grant installation incomplete; inspect retained intent and actual grants; no replay')
        except (m.MaintenanceError,SQLAlchemyError):
            pass
        raise RuntimeError('Grant installation requires reconciliation; keep writers isolated') from None
