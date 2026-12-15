from copy import deepcopy
import pytest
from ops.deploy.initial_job import render
from ops.deploy.initial_job_identity import MigrationJobIdentity
from ops.deploy.test_initial_job import args


@pytest.fixture
def observed(args):
    rendered=render(**args)
    job=deepcopy(rendered['job']);job['metadata']['uid']='job-uid';job['status']={'active':1}
    pod=dict(metadata=dict(name='migration-pod',namespace='file-platform',uid='pod-uid',labels=deepcopy(job['spec']['template']['metadata']['labels']),
        ownerReferences=[dict(kind='Job',name=job['metadata']['name'],uid='job-uid',controller=True)]),
        spec=deepcopy(job['spec']['template']['spec']),status=dict(phase='Running',containerStatuses=[
            dict(name='migration',restartCount=0,state={'running':{}},containerID='containerd://runtime-id')]))
    pod['spec']['nodeName']='test-node'
    cm=deepcopy(rendered['config_map']);cm['metadata']['uid']='config-uid'
    identity=MigrationJobIdentity(rendered,job,pod,cm)
    return identity,job,pod,cm


def test_defaults_do_not_change_identity(observed):
    identity,job,pod,cm=observed
    pod['spec']['dnsPolicy']='ClusterFirst'
    pod['spec']['containers'][0]['terminationMessagePolicy']='File'
    assert identity.validate([job],[pod],cm)==('job-uid','pod-uid','runtime-id')


def test_api_omitted_false_tty_and_explicit_false_are_equivalent(observed):
    identity,job,pod,cm=observed
    assert 'tty' not in pod['spec']['containers'][0]
    identity.validate([job],[pod],cm)
    pod['spec']['containers'][0]['tty']=False
    identity.validate([job],[pod],cm)
    pod['spec']['containers'][0]['tty']=True
    with pytest.raises(ValueError):identity.validate([job],[pod],cm)


@pytest.mark.parametrize('change',['job-uid','pod-uid','config-uid','source','job-delete','pod-delete',
    'config-delete','restart','runtime','owner','duplicate','sidecar','init','debug','hostpid',
    'credential','args','lifecycle','privileged','image','command','node','suspend','policy-label'])
def test_changed_or_duplicate_execution_refused(observed,change):
    identity,job,pod,cm=observed;pods=[pod]
    if change=='job-uid':job['metadata']['uid']='replacement'
    if change=='pod-uid':pod['metadata']['uid']='replacement'
    if change=='config-uid':cm['metadata']['uid']='replacement'
    if change=='source':cm['data']['initial_job_child.py']='changed'
    if change=='job-delete':job['metadata']['deletionTimestamp']='now'
    if change=='pod-delete':pod['metadata']['deletionTimestamp']='now'
    if change=='config-delete':cm['metadata']['deletionTimestamp']='now'
    if change=='restart':pod['status']['containerStatuses'][0]['restartCount']=1
    if change=='runtime':pod['status']['containerStatuses'][0]['containerID']='containerd://other'
    if change=='owner':pod['metadata']['ownerReferences'][0]['controller']=False
    if change=='duplicate':pods.append(deepcopy(pod))
    if change=='sidecar':pod['spec']['containers'].append(deepcopy(pod['spec']['containers'][0]))
    if change=='init':pod['spec']['initContainers']=[{'name':'unexpected'}]
    if change=='debug':pod['spec']['ephemeralContainers']=[{'name':'unexpected'}]
    if change=='hostpid':pod['spec']['hostPID']=True
    if change=='credential':pod['spec']['volumes'][1]['secret']['secretName']='mysql-auth'
    if change=='args':pod['spec']['containers'][0]['args']=['override']
    if change=='lifecycle':pod['spec']['containers'][0]['lifecycle']={'postStart':{'exec':{'command':['sh']}}}
    if change=='privileged':pod['spec']['containers'][0]['securityContext']['privileged']=True
    if change=='image':pod['spec']['containers'][0]['image']='other'
    if change=='command':pod['spec']['containers'][0]['command']=['sh']
    if change=='node':pod['spec']['nodeName']='other'
    if change=='suspend':job['spec']['suspend']=True
    if change=='policy-label':pod['metadata']['labels'].pop('component')
    with pytest.raises(ValueError):identity.validate([job],pods,cm)
