"""Prepare and start the three stopped M4 writers, without opening maintenance.

Caller must first complete/verify initial grants, candidate contracts and legacy
process isolation. This is the component stage, not the complete first-enable
CLI: no migration, backup installation, Cleaner/Web change or business probe.
"""
import copy
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import time

from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy.cluster_target import verify_target
from ops.deploy.initial_action_lock import serialized
from ops.deploy.initial_start import run_initial_start
from ops.deploy.release_component import database_state
from ops.deploy.workload_step import run_workload_step, _save, _check_running
from ops.deploy.rollout import wait_rollout
from ops.deploy import workloads

COMPONENTS = ('api','worker','dispatcher')
# The stage holds the same global flock for the entire sequence. Only this
# internal call bypasses reacquiring it; ownership checks remain in the child.
_start_component = run_initial_start.__wrapped__


def read_deployment(context, namespace, name):
    result = subprocess.run(['kubectl','--context',context,'-n',namespace,'--request-timeout=15s',
        'get','deployment',name,'-o','json'],capture_output=True,text=True,timeout=20,check=False)
    if result.returncode or len(result.stdout)>2*1024*1024:
        raise RuntimeError('Deployment snapshot unavailable')
    obj=json.loads(result.stdout)
    if obj.get('kind')!='Deployment' or obj.get('metadata',{}).get('name')!=name or obj['metadata'].get('namespace')!=namespace:
        raise ValueError('Unexpected deployment response')
    return obj


def prepared_snapshot(snapshot, patch):
    """Apply only internally generated patches to predict the full stored spec."""
    value=copy.deepcopy(snapshot)
    for change in patch[2:]:
        parts=change['path'].strip('/').split('/');target=value
        for part in parts[:-1]:target=target[int(part)] if isinstance(target,list) else target[part]
        if isinstance(target,list):
            if change['op']=='add':target.insert(int(parts[-1]),copy.deepcopy(change['value']))
            else:target[int(parts[-1])]=copy.deepcopy(change['value'])
        else:target[parts[-1]]=copy.deepcopy(change['value'])
    return value


def wait_prepared(owned, expected, *, context):
    deadline=time.monotonic()+60
    for _ in range(61):
        database_state(owned)
        actual=read_deployment(context,expected['metadata']['namespace'],expected['metadata']['name'])
        if (actual['metadata'].get('uid')!=expected['metadata']['uid']
                or actual.get('spec')!=expected['spec'] or actual['metadata'].get('deletionTimestamp')):
            raise ValueError('Prepared deployment changed; do not proceed')
        generation=actual['metadata'].get('generation');observed=actual.get('status',{}).get('observedGeneration')
        database_state(owned)
        if time.monotonic()>=deadline:raise TimeoutError('Template observation timed out')
        if type(generation) is int and type(observed) is int and observed>=generation:
            workloads._stopped_writer(actual)
            return actual
        time.sleep(min(1,deadline-time.monotonic()))
    raise TimeoutError('Template observation did not converge')


@serialized
def run_initial_components(engine, environment_id, binding, operation_id, owner, epoch, *,
        request_id, directory, resource_config, context, cluster_uid, namespace_uid,
        image, rollout_timeout=300):
    if not isinstance(request_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,24}',request_id):
        raise ValueError('Bounded component-stage request identity required')
    if type(rollout_timeout) not in (int,float) or not math.isfinite(rollout_timeout) or not 0<rollout_timeout<=600:
        raise ValueError('Bounded component rollout timeout required')
    directory=Path(directory).resolve();namespace=resource_config.get('POD_NAMESPACE')
    if (not directory.is_dir() or resource_config.get('JOBS_ENVIRONMENT_ID')!=environment_id
            or resource_binding(resource_config)!=binding):
        raise ValueError('Matching resources and private durable directory required')
    target=dict(context=context,cluster_uid=cluster_uid,namespace_uid=namespace_uid)
    verify_target(namespace=namespace,**target)
    owned=engine,environment_id,binding,operation_id,owner,epoch
    observed=database_state(owned)
    if observed['db_revision']!='0007_maintenance' or not set(observed['retained_task_formats'])<={'1'}:
        raise ValueError('Initial M4 schema and supported retained tasks required')
    key=hashlib.sha256((operation_id+':'+request_id).encode()).hexdigest()
    intent=directory/('initial-components-'+key+'-intent.json')
    if intent.exists():raise ValueError('Existing component-stage intent; reconcile instead of replay')
    snapshots={};expected={}
    for role in COMPONENTS:
        obj=read_deployment(context,namespace,'file-platform-'+role);meta=obj['metadata']
        patch=workloads.activation_patch(obj,meta.get('uid'),meta.get('resourceVersion'),image,environment_id,binding)
        if role=='api':patch+=workloads.api_scheduling_patch(obj,meta['uid'],meta['resourceVersion'])[2:]
        snapshots[role]=obj;expected[role]=prepared_snapshot(obj,patch)
    record=dict(environment_id=environment_id,binding=binding,operation_id=operation_id,owner=owner,
        maintenance_epoch=epoch,request_id=request_id,target=target,image=image,observed=observed,
        workloads={r:dict(uid=o['metadata']['uid'],resource_version=o['metadata']['resourceVersion']) for r,o in snapshots.items()})
    _save(intent,record)
    prepared={};started={}
    try:
        for role in COMPONENTS:
            m.heartbeat(*owned,ttl=900)
            obj=snapshots[role];meta=obj['metadata']
            prepared[role]=run_workload_step(*owned,request_id=request_id+'-'+role+'-prepare',directory=directory,
                resource_config=resource_config,**target,snapshot=obj,uid=meta['uid'],version=meta['resourceVersion'],
                image=image,enable_maintenance=True,prepare_api_scheduling=(role=='api'))
            wait_prepared(owned,expected[role],context=context)
        # No component starts until every template has been prepared and observed.
        for role in COMPONENTS:
            m.heartbeat(*owned,ttl=900)
            obj=wait_prepared(owned,expected[role],context=context)
            started[role]=_start_component(*owned,request_id=request_id+'-'+role+'-start',directory=directory,
                resource_config=resource_config,**target,snapshot=obj,image=image,rollout_timeout=rollout_timeout)
        final_step=m.start_step(*owned,'publish',request_id+'-final')
        rollouts={}
        for role in COMPONENTS:
            m.heartbeat(*owned,ttl=900)
            running=copy.deepcopy(expected[role])
            running['spec']['replicas']=workloads.WORKLOADS['file-platform-'+role][2]
            rollouts[role]=wait_rollout(running,context=context,timeout=rollout_timeout,
                check_owner=lambda:_check_running(owned,final_step))
        if database_state(owned)!=observed:raise RuntimeError('Database changed during component stage')
        api_snapshot=copy.deepcopy(expected['api'])
        api_snapshot['spec']['replicas']=workloads.WORKLOADS['file-platform-api'][2]
        summary=dict(record,prepared=prepared,started=started,final_rollouts=rollouts,
            status='INITIAL_COMPONENTS_READY',business_verified=False,api_snapshot=api_snapshot)
        digest=_save(directory/('initial-components-'+key+'-result.json'),summary)
        evidence='initial-components:'+final_step+':sha256:'+digest
        m.finish_step(*owned,final_step,evidence)
        return dict(status='INITIAL_COMPONENTS_READY',business_verified=False,
                    evidence_ref=evidence,api_snapshot=api_snapshot)
    except Exception:
        try:m.mark_reconcile(*owned,'Initial component stage incomplete; reconcile all steps and live objects; no replay')
        except (m.MaintenanceError,SQLAlchemyError):pass
        raise RuntimeError('Initial component stage requires reconciliation; keep maintenance closed') from None
