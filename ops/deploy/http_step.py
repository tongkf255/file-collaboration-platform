"""Durable Service-level frozen HTTP observation, never an opening verify.

Trusted caller supplies the reviewed running API snapshot, protected kubeconfig
and network policy allowing http-client -> API/DNS only. No business credentials
are mounted. Failure leaves the bounded probe and intent for reconciliation.
API/Pod ownership observations are samples, not a lock on Kubernetes objects.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy import maintenance_http
from ops.deploy.cluster_target import verify_target
from ops.deploy.initial_action_lock import serialized
from ops.deploy.release_component import database_state
from ops.deploy.rollout import inspect_rollout, _owner
from ops.deploy.workload_step import _save, _check_running


def inspect_service(expected, deployment, replica_sets, pods, service, slices):
    rollout=inspect_rollout(expected,deployment,replica_sets,pods)
    ns=expected['metadata']['namespace'];meta=service.get('metadata',{});spec=service.get('spec',{})
    if (not rollout or len(pods)!=expected['spec']['replicas']
            or meta.get('name')!='file-platform-api' or meta.get('namespace')!=ns
            or not meta.get('uid') or meta.get('deletionTimestamp')
            or spec.get('type')!='ClusterIP' or spec.get('selector')!={'app':'file-platform-api'}
            or spec.get('publishNotReadyAddresses',False) is not False
            or len(spec.get('ports',[]))!=1
            or any(spec['ports'][0].get(k)!=v for k,v in {'port':8000,'protocol':'TCP'}.items())):
        raise ValueError('Untrusted or unready Service target')
    target=spec['ports'][0].get('targetPort')
    if target != 8000 or type(target) is not int:
        # Resolve the reviewed named port on the API container, never a sidecar.
        for containers in [expected['spec']['template']['spec']['containers']]+[p['spec']['containers'] for p in pods]:
            matches=[(c.get('name'),p) for c in containers for p in c.get('ports',[])
                     if p.get('name')==target]
            if (target!='http' or len(matches)!=1 or matches[0][0]!='api'
                    or type(matches[0][1].get('containerPort')) is not int
                    or matches[0][1]['containerPort']!=8000
                    or matches[0][1].get('protocol','TCP')!='TCP'):
                raise ValueError('Untrusted Service target port')
    by_uid={p['metadata']['uid']:p for p in pods};seen=[]
    if not slices:raise ValueError('Missing Service endpoints')
    for part in slices:
        if (part.get('metadata',{}).get('namespace')!=ns or _owner(part,'Service')!=meta['uid']
                or part['metadata'].get('deletionTimestamp') or len(part.get('ports',[]))!=1
                or part['ports'][0].get('port')!=8000 or part['ports'][0].get('protocol')!='TCP'):
            raise ValueError('Untrusted endpoint slice')
        for endpoint in part.get('endpoints',[]):
            ref=endpoint.get('targetRef',{});pod=by_uid.get(ref.get('uid'))
            if (not pod or ref.get('kind')!='Pod' or ref.get('namespace')!=ns
                    or ref.get('name')!=pod['metadata']['name']
                    or endpoint.get('conditions',{}).get('ready') is not True
                    or endpoint.get('conditions',{}).get('terminating',False) is not False
                    or not pod['status'].get('podIP') or endpoint.get('addresses')!=[pod['status']['podIP']]):
                raise ValueError('Unexpected Service backend')
            seen.append(ref['uid'])
    if sorted(seen)!=rollout['pod_uids']:raise ValueError('Incomplete or duplicate endpoints')
    return dict(rollout,service_uid=meta['uid'],service_spec=spec)


def observe_service(snapshot, run):
    deployment=run('get','deployment','file-platform-api','-o','json')
    rs=run('get','replicasets','-l','app=file-platform-api','-o','json')['items']
    pods=run('get','pods','-l','app=file-platform-api','-o','json')['items']
    service=run('get','service','file-platform-api','-o','json')
    slices=run('get','endpointslices','-l','kubernetes.io/service-name=file-platform-api','-o','json')['items']
    return inspect_service(snapshot,deployment,rs,pods,service,slices)


def collect_http(namespace, image, name, run):
    source=Path(maintenance_http.__file__).read_text(encoding='utf-8')
    source+='\nprint(json.dumps(probe_frozen_http('+repr(namespace)+')))\n'
    manifest=dict(apiVersion='v1',kind='Pod',metadata=dict(name=name,namespace=namespace,labels=dict(app='http-client')),
        spec=dict(restartPolicy='Never',activeDeadlineSeconds=60,automountServiceAccountToken=False,
            dnsPolicy='ClusterFirst',enableServiceLinks=False,
            imagePullSecrets=[dict(name='swr-pull')],containers=[dict(name='client',image=image,
                command=['python','-I','-c',source],resources=dict(requests=dict(cpu='10m',memory='32Mi'),limits=dict(cpu='100m',memory='64Mi')))]))
    created=run('create','-f','-','-o','json',data=manifest)
    accepted=created.get('spec',{});containers=accepted.get('containers',[])
    if (created.get('metadata',{}).get('name')!=name or created['metadata'].get('namespace')!=namespace
            or created['metadata'].get('labels')!={'app':'http-client'}
            or any(accepted.get(k)!=manifest['spec'][k] for k in ('restartPolicy','activeDeadlineSeconds','automountServiceAccountToken','dnsPolicy','enableServiceLinks'))
            or any(accepted.get(k) for k in ('hostAliases','dnsConfig','hostNetwork','hostPID','hostIPC','securityContext','ephemeralContainers'))
            or accepted.get('volumes') or accepted.get('initContainers') or len(containers)!=1
            or any(containers[0].get(k)!=manifest['spec']['containers'][0][k] for k in ('name','image','command','resources'))
            or any(containers[0].get(k) for k in ('env','envFrom','args','volumeMounts','lifecycle','workingDir','securityContext'))):
        raise ValueError('HTTP probe admission changed the reviewed contract')
    uid=created['metadata']['uid'];expected_spec=dict(created['spec'])
    expected_spec.pop('nodeName',None)  # Assigned asynchronously by the scheduler.
    for _ in range(81):
        pod=run('get','pod',name,'-o','json')
        actual_spec=dict(pod['spec']);actual_spec.pop('nodeName',None)
        if (pod['metadata']['uid']!=uid or pod['metadata'].get('deletionTimestamp') or actual_spec!=expected_spec):
            raise ValueError('HTTP probe identity changed')
        if pod.get('status',{}).get('phase') in ('Succeeded','Failed'):break
        time.sleep(1)
    else:raise TimeoutError('HTTP probe did not finish')
    states=pod['status'].get('containerStatuses',[])
    if (pod['status']['phase']!='Succeeded' or len(states)!=1
            or states[0].get('name')!='client' or states[0].get('state',{}).get('terminated',{}).get('exitCode')!=0
            or states[0].get('imageID','').split('@')[-1].removeprefix('docker://')!=image.split('@')[-1]):
        raise ValueError('HTTP probe failed')
    result=run('logs',name,'-c','client')
    expected=dict(status='FROZEN_HTTP_OBSERVED',namespace=namespace,business_verified=False,
        requests=[dict(method=method,path=path,status=status) for method,path,status in (
            ('GET','/livez',200),('GET','/readyz',200),('GET','/api/v1/auth/me',503),('POST','/api/v1/auth/login',503))])
    if result!=expected:raise ValueError('HTTP observation mismatch')
    # UID precondition prevents deleting a same-name replacement. Completion does
    # not rely on asynchronous deletion: the caller also reconciles test resources.
    run('delete','--raw','/api/v1/namespaces/'+namespace+'/pods/'+name,'-f','-',
        data=dict(apiVersion='v1',kind='DeleteOptions',preconditions=dict(uid=uid)))
    return dict(result,probe_uid=uid,probe_delete_requested=True)


@serialized
def run_http_step(engine, environment_id, binding, operation_id, owner, epoch, *,
        request_id, directory, resource_config, context, cluster_uid, namespace_uid, snapshot):
    ns=resource_config.get('POD_NAMESPACE');maintenance_http.service_url(ns)
    directory=Path(directory).resolve()
    if (not isinstance(request_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}',request_id)
            or not directory.is_dir() or resource_config.get('JOBS_ENVIRONMENT_ID')!=environment_id
            or resource_binding(resource_config)!=binding
            or snapshot.get('metadata',{}).get('namespace')!=ns
            or snapshot['metadata'].get('name')!='file-platform-api' or snapshot.get('spec',{}).get('replicas')!=2):
        raise ValueError('Trusted running API target and durable directory required')
    api=[c for c in snapshot['spec']['template']['spec']['containers'] if c['name']=='api']
    if len(api)!=1 or not re.fullmatch(r'[^\s]+@sha256:[a-f0-9]{64}',api[0]['image']):
        raise ValueError('Immutable API candidate required')
    target=dict(context=context,cluster_uid=cluster_uid,namespace_uid=namespace_uid)
    verify_target(namespace=ns,**target)
    owned=engine,environment_id,binding,operation_id,owner,epoch
    initial=database_state(owned)
    if initial['db_revision']!='0007_maintenance' or not set(initial['retained_task_formats'])<={'1'}:
        raise ValueError('Expected M4 schema and task formats')
    key=hashlib.sha256((operation_id+':'+request_id).encode()).hexdigest()
    intent=directory/('http-'+key+'-intent.json')
    if intent.exists():raise ValueError('Existing HTTP intent; reconcile, never replay')
    name='http-check-'+key[:24]
    record=dict(environment_id=environment_id,binding=binding,operation_id=operation_id,owner=owner,
        maintenance_epoch=epoch,request_id=request_id,target=target,probe_name=name,image=api[0]['image'])
    _save(intent,record)
    try:
        m.heartbeat(*owned,ttl=300)
        step=m.start_step(*owned,'publish',request_id)
        deadline=time.monotonic()+180
        def run(*args,data=None):
            _check_running(owned,step)
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('HTTP stage deadline exceeded')
            result=subprocess.run(['kubectl','--context',context,'--request-timeout=15s','-n',ns,*args],
                input=json.dumps(data) if data is not None else None,capture_output=True,text=True,
                timeout=min(20,remaining),check=False)
            _check_running(owned,step)
            if time.monotonic()>=deadline:raise TimeoutError('Late HTTP stage result')
            if result.returncode or len(result.stdout)>2*1024*1024:raise RuntimeError('HTTP stage command failed')
            return json.loads(result.stdout)
        before=observe_service(snapshot,run)
        http=collect_http(ns,api[0]['image'],name,run)
        after=observe_service(snapshot,run)
        verify_target(namespace=ns,**target)
        _check_running(owned,step)
        if before!=after or database_state(owned)!=initial or time.monotonic()>=deadline:
            raise ValueError('HTTP target or maintenance database changed')
        result=dict(record,service=after,http=http,status='SERVICE_HTTP_CONFIRMED',business_verified=False)
        digest=_save(directory/('http-'+key+'-result.json'),result)
        evidence='http:'+step+':sha256:'+digest
        m.finish_step(*owned,step,evidence)
        return dict(status='SERVICE_HTTP_CONFIRMED',business_verified=False,evidence_ref=evidence)
    except Exception:
        try:m.mark_reconcile(*owned,'HTTP observation incomplete; reconcile probe and intent, keep maintenance closed')
        except (m.MaintenanceError,SQLAlchemyError):pass
        raise RuntimeError('HTTP stage requires reconciliation; do not replay') from None
