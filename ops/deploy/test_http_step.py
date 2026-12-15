import copy
import json
from unittest.mock import patch
import pytest
from sqlalchemy import select
from file_platform import maintenance as m
from ops.deploy import http_step as step
from ops.deploy.test_rollout import observations, IMAGE
from ops.deploy.test_release_component import inputs, host_lock
from ops.deploy.test_workload_step import frozen


def topology():
    expected,dep,rs,pods=observations();ns=expected['metadata']['namespace']
    for i,p in enumerate(pods):p['status']['podIP']='10.0.0.'+str(i+1)
    svc=dict(metadata=dict(name='file-platform-api',namespace=ns,uid='svc'),spec=dict(type='ClusterIP',selector=dict(app='file-platform-api'),ports=[dict(port=8000,targetPort=8000,protocol='TCP')]))
    slices=[dict(metadata=dict(namespace=ns,ownerReferences=[dict(kind='Service',uid='svc',controller=True)]),ports=[dict(port=8000,protocol='TCP')],endpoints=[dict(targetRef=dict(kind='Pod',namespace=ns,name=p['metadata']['name'],uid=p['metadata']['uid']),addresses=[p['status']['podIP']],conditions=dict(ready=True)) for p in pods])]
    return expected,dep,rs,pods,svc,slices


def test_topology_validates_ready_owned_backends():
    assert step.inspect_service(*topology())['service_uid']=='svc'


@pytest.mark.parametrize('failure',['owner','extra_pod','address','port','terminating','selector','endpoint_uid','not_ready','service_deleted'])
def test_service_cannot_hide_untrusted_backends(failure):
    args=topology();expected,dep,rs,pods,svc,slices=args
    if failure=='owner':slices[0]['metadata']['ownerReferences'][0]['uid']='other'
    if failure=='extra_pod':pods.append(dict(metadata=dict(uid='rogue')))
    if failure=='address':slices[0]['endpoints'][0]['addresses']=['10.9.9.9']
    if failure=='port':slices[0]['ports'][0]['port']=80
    if failure=='terminating':slices[0]['endpoints'][0]['conditions']['terminating']=True
    if failure=='selector':svc['spec']['selector']={}
    if failure=='endpoint_uid':slices[0]['endpoints'][0]['targetRef']['uid']='rogue'
    if failure=='not_ready':slices[0]['endpoints'][0]['conditions']['ready']=False
    if failure=='service_deleted':svc['metadata']['deletionTimestamp']='now'
    with pytest.raises(ValueError):step.inspect_service(*args)


@pytest.fixture
def args(inputs):
    return {k:v for k,v in inputs.items() if k in ('request_id','directory','resource_config','context','cluster_uid','namespace_uid')} | {'snapshot':topology()[0]}


def test_durable_http_success_cannot_complete_maintenance_or_replay(frozen,args):
    with patch.object(step,'verify_target'),patch.object(step,'observe_service',return_value={'service_uid':'svc'}),patch.object(step,'collect_http',return_value={'status':'FROZEN_HTTP_OBSERVED','business_verified':False}):
        result=step.run_http_step(*frozen,**args)
        assert result['status']=='SERVICE_HTTP_CONFIRMED' and not result['business_verified']
        with pytest.raises(ValueError):step.run_http_step(*frozen,**args)
    with frozen[0].connect() as c:
        assert c.scalar(select(m.environment_controls.c.state))=='FROZEN'
        assert c.scalar(select(m.maintenance_steps.c.status))=='SUCCEEDED'
    with pytest.raises(m.MaintenanceError):m.complete(*frozen)


def test_wrong_cluster_cannot_create_intent_or_probe(frozen,args):
    with patch.object(step,'verify_target',side_effect=ValueError('wrong cluster')),patch.object(step,'collect_http') as collect:
        with pytest.raises(ValueError):step.run_http_step(*frozen,**args)
        collect.assert_not_called()
    assert not list(args['directory'].glob('http-*'))


@pytest.mark.parametrize('failure',['timeout','changed_service','takeover','save','finish','takeover_after_save'])
def test_failure_never_completes_or_replays(frozen,args,failure):
    def collect(*a,**kw):
        if failure=='timeout':raise TimeoutError()
        if failure=='takeover':
            m.mark_reconcile(*frozen,'isolate');m.takeover(*frozen,'new','proof')
        return {'status':'FROZEN_HTTP_OBSERVED'}
    original=step._save
    def save(path,value):
        if failure=='save' and str(path).endswith('-result.json'):raise OSError()
        result=original(path,value)
        if failure=='takeover_after_save' and str(path).endswith('-result.json'):
            m.mark_reconcile(*frozen,'isolate');m.takeover(*frozen,'new','proof')
        return result
    original_finish=m.finish_step
    def finish(*a,**kw):
        if failure=='finish':raise m.MaintenanceError('finish lost')
        return original_finish(*a,**kw)
    values=[{'service_uid':'svc'},{'service_uid':'other' if failure=='changed_service' else 'svc'}]
    with patch.object(step,'verify_target'),patch.object(step,'observe_service',side_effect=values),patch.object(step,'collect_http',side_effect=collect),patch.object(step,'_save',side_effect=save),patch.object(m,'finish_step',side_effect=finish):
        with pytest.raises(RuntimeError):step.run_http_step(*frozen,**args)
    assert list(args['directory'].glob('http-*-intent.json'))
    with frozen[0].connect() as c:assert c.scalar(select(m.environment_controls.c.state))==('DRAINING' if failure in ('takeover','takeover_after_save') else 'RECOVERY')


@pytest.mark.parametrize('failure',[None,'pod_replaced','image','logs','failed','admission_command','admission_secret','host_alias','dns','host_network','working_dir'])
def test_real_collector_command_contract(failure):
    created=None;deleted=[]
    result=dict(status='FROZEN_HTTP_OBSERVED',namespace='auth-check-aabbccdd',business_verified=False,requests=[dict(method=method,path=path,status=code) for method,path,code in [('GET','/livez',200),('GET','/readyz',200),('GET','/api/v1/auth/me',503),('POST','/api/v1/auth/login',503)]])
    def run(*args,data=None):
        nonlocal created
        if args[0]=='create':
            assert data['spec']['automountServiceAccountToken'] is False
            assert data['spec']['activeDeadlineSeconds']==60 and 'volumes' not in data['spec']
            created=copy.deepcopy(data);created['metadata']['uid']='probe-uid'
            if failure=='admission_command':created['spec']['containers'][0]['command']=['python','-c','print("fake")']
            if failure=='admission_secret':created['spec']['containers'][0]['envFrom']=[{'secretRef':{'name':'business'}}]
            if failure=='host_alias':created['spec']['hostAliases']=[dict(ip='10.9.9.9',hostnames=['file-platform-api.auth-check-aabbccdd.svc.cluster.local'])]
            if failure=='dns':created['spec']['dnsPolicy']='Default'
            if failure=='host_network':created['spec']['hostNetwork']=True
            if failure=='working_dir':created['spec']['containers'][0]['workingDir']='/tmp'
            return created
        if args[0]=='get':
            pod=copy.deepcopy(created)
            pod['spec']['nodeName']='compute-test'
            if failure=='pod_replaced':pod['metadata']['uid']='replacement'
            pod['status']=dict(phase='Failed' if failure=='failed' else 'Succeeded',containerStatuses=[dict(name='client',imageID='wrong' if failure=='image' else IMAGE,state=dict(terminated=dict(exitCode=0)))])
            return pod
        if args[0]=='logs':return {} if failure=='logs' else result
        if args[0]=='delete':
            assert data['preconditions']=={'uid':'probe-uid'};deleted.append(args);return {}
        raise AssertionError(args)
    if failure:
        with pytest.raises(ValueError):step.collect_http('auth-check-aabbccdd',IMAGE,'http-check-test',run)
        assert not deleted
    else:
        assert step.collect_http('auth-check-aabbccdd',IMAGE,'http-check-test',run)['probe_uid']=='probe-uid'
        assert len(deleted)==1

@pytest.mark.parametrize('target,number,protocol,accepted', [('http',8000,'TCP',True),('http',8080,'TCP',False),('http',8000,'UDP',False),('other',8000,'TCP',False)])
def test_standard_named_service_port(target,number,protocol,accepted):
    args=topology();expected,dep,rs,pods,svc,slices=args
    for obj in (expected,dep):
        obj['spec']['template']['spec']['containers'][0]['ports']=[dict(name='http',containerPort=number,protocol=protocol)]
    rs[0]['spec']['template']=copy.deepcopy(expected['spec']['template'])
    for pod in pods:pod['spec']['containers']=copy.deepcopy(expected['spec']['template']['spec']['containers'])
    svc['spec']['ports'][0]['targetPort']=target
    if accepted:assert step.inspect_service(*args)['service_uid']=='svc'
    else:
        with pytest.raises(ValueError):step.inspect_service(*args)

def test_named_service_rejects_actual_pod_port_drift():
    args=topology();expected,dep,rs,pods,svc,slices=args
    for obj in (expected,dep):obj['spec']['template']['spec']['containers'][0]['ports']=[dict(name='http',containerPort=8000)]
    rs[0]['spec']['template']=copy.deepcopy(expected['spec']['template'])
    for pod in pods:pod['spec']['containers']=copy.deepcopy(expected['spec']['template']['spec']['containers'])
    svc['spec']['ports'][0]['targetPort']='http'
    pods[0]['spec']['containers'][0]['ports'][0]['containerPort']=8080
    with pytest.raises(ValueError):step.inspect_service(*args)
