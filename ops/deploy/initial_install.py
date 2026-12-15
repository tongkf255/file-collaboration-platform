"""First migration followed by identity installation under one control-node lock.

Trusted caller supplies dedicated DDL and bootstrap engines for the same source.
No restart, recovery, privilege verification, workload start or business reopen.
The retained intent makes any interruption require reconciliation, not replay.
"""
from pathlib import Path
from sqlalchemy.pool import NullPool
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.initial_activation import run_initial_activation
from ops.deploy.initial_grants import run_initial_grants, database_identity
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy.initial_action_lock import serialized
from file_platform.maintenance_activation import _save

# The outer sequence owns the same global flock; child ownership checks remain.
_activate = run_initial_activation.__wrapped__
_grants = run_initial_grants.__wrapped__


@serialized
def run_initial_install(ddl_engine, bootstrap_engine, collector, *, owner,
                        journal_directory, image, node):
    if not isinstance(collector, ActivationCollector):
        raise ValueError('Live activation collector required')
    if not all(isinstance(engine.pool, NullPool) for engine in (ddl_engine, bootstrap_engine)):
        raise ValueError('NullPool required for both initial connections')
    directory=Path(journal_directory)
    private_directory(directory)
    # A fixed name avoids using unvalidated environment data as a path component.
    intent=directory/'initial-install-intent.json'
    if intent.exists():
        raise ValueError('Existing install intent requires reconciliation')
    source=database_identity(ddl_engine)
    if source != database_identity(bootstrap_engine) or source[0]!=collector.resources['MYSQL_DATABASE']:
        raise ValueError('Initial connections must target the same database')
    record=dict(environment_id=collector.resources['JOBS_ENVIRONMENT_ID'],binding=collector.binding,
        operation_id=collector.operation_id,owner=owner,server_uuid=source[1],status='INTENT',
        image=image,context=collector.context,cluster_uid=collector.cluster_uid,namespace_uid=collector.namespace_uid)
    _save(intent,record)
    try:
        activation=_activate(ddl_engine,collector,owner=owner,journal_directory=directory,image=image,node=node)
        if (activation.get('status')!='FROZEN' or type(activation.get('maintenance_epoch')) is not int
                or activation['maintenance_epoch']!=1 or activation.get('operation_id')!=collector.operation_id
                or activation.get('environment_id')!=record['environment_id']
                or database_identity(bootstrap_engine)!=source):
            raise ValueError('Unexpected activation result or changed database')
        grants=_grants(bootstrap_engine,record['environment_id'],collector.binding,
            collector.operation_id,owner,activation['maintenance_epoch'],request_id='initial-install-grants',
            directory=directory,resource_config=collector.resources,context=collector.context,
            cluster_uid=collector.cluster_uid,namespace_uid=collector.namespace_uid,
            pod='mysql-0' if collector.resources['POD_NAMESPACE']=='file-platform' else 'mysql-test')
        if grants.get('status')!='GRANTS_INSTALLED' or database_identity(bootstrap_engine)!=source:
            raise ValueError('Unexpected grant result or changed database')
        result=dict(record,status='INITIAL_IDENTITIES_INSTALLED',activation=activation,grants=grants,
            privileges_verified=False,business_verified=False)
        _save(directory/'initial-install-result.json',result)
        return result
    except Exception:
        raise RuntimeError('Initial install requires reconciliation; retain isolation and intent') from None
