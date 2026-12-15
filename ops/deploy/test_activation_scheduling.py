import copy
import pytest
from ops.deploy import workloads
from ops.deploy.test_activation_workload import stopped, IMAGE, resulting_env


def source():
    obj=stopped()
    obj['spec']['template']['metadata']={'labels':{'app':'file-platform-api'}}
    return obj


def test_prepare_scheduling_then_guarded_start():
    obj=source();before=copy.deepcopy(obj)
    patch=workloads.api_scheduling_patch(obj,'saved-uid','42')
    assert obj==before
    assert patch[:2]==workloads.identity(obj,'saved-uid','42')[1]
    assert not any(p['path']=='/spec/replicas' for p in patch)
    for c in patch[2:]:obj['spec']['template']['spec'][c['path'].split('/')[-1]]=c['value']
    guarded=workloads.activation_patch(obj,'saved-uid','42',IMAGE,'test-env','b'*64)
    for section in ('containers','initContainers'):
        obj['spec']['template']['spec'][section][0]['env']=resulting_env(obj,guarded,section)
        obj['spec']['template']['spec'][section][0]['image']=IMAGE
    assert workloads.activation_start_patch(obj,'saved-uid','42',IMAGE,'test-env','b'*64)[-1]['value']==2


@pytest.mark.parametrize('failure',['live','unobserved','remaining','worker','label','node','selector','scheduler','extra_affinity'])
def test_unsafe_scheduling_preparation_refused(failure):
    obj=source();pod=obj['spec']['template']['spec']
    if failure=='live':obj['spec']['replicas']=1
    if failure=='unobserved':obj['status']['observedGeneration']=2
    if failure=='remaining':obj['status']['replicas']=1
    if failure=='worker':obj['metadata']['name']='file-platform-worker'
    if failure=='label':obj['spec']['template']['metadata']['labels']['app']='other'
    if failure=='node':pod['nodeName']='node-02'
    if failure=='selector':pod['nodeSelector']={'kubernetes.io/hostname':'node-02'}
    if failure=='scheduler':pod['schedulerName']='custom'
    if failure=='extra_affinity':pod['affinity']={'podAffinity':{}}
    with pytest.raises(ValueError):workloads.api_scheduling_patch(obj,'saved-uid','42')
