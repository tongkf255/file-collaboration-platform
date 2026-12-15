import copy
import pytest
from ops.deploy.workloads import activation_patch
from ops.deploy.test_workloads import snapshot

IMAGE='registry.example/api@sha256:'+'a'*64


def stopped():
    obj=snapshot();obj['spec']['replicas']=0;obj['metadata']['generation']=3
    obj['status']=dict(observedGeneration=3,replicas=0,readyReplicas=0,availableReplicas=0,updatedReplicas=0)
    obj['spec']['template']['spec']['containers'][0]['env']=[dict(name='MYSQL_USER',value='fileapi')]
    return obj


def resulting_env(obj,patch,section):
    env=copy.deepcopy(obj['spec']['template']['spec'][section][0].get('env',[]))
    prefix='/spec/template/spec/'+section+'/0/env'
    for change in patch:
        if change['path']==prefix: env=change['value']
        elif change['path'].startswith(prefix+'/'):
            index=int(change['path'].rsplit('/',1)[1])
            if change['op']=='add':env.insert(index,change['value'])
            else:env[index]=change['value']
    return env


def invoke(obj):return activation_patch(obj,'saved-uid','42',IMAGE,'test-env','b'*64)


def test_prepare_guarded_template_keeps_zero_replicas():
    obj=stopped();before=copy.deepcopy(obj);patch=invoke(obj)
    assert obj==before
    assert patch[:2]==[dict(op='test',path='/metadata/uid',value='saved-uid'),dict(op='test',path='/metadata/resourceVersion',value='42')]
    assert not any(p['path']=='/spec/replicas' for p in patch[2:])
    changes={p['path']:p['value'] for p in patch[2:]}
    for section in ('containers','initContainers'):
        env={v['name']:v['value'] for v in resulting_env(obj,patch,section)}
        assert env['MAINTENANCE_ENABLED']=='1'
        assert env['JOBS_ENVIRONMENT_ID']=='test-env'
        assert env['JOBS_ENVIRONMENT_BINDING']=='b'*64
    assert resulting_env(obj,patch,'containers')[0]==dict(name='MYSQL_USER',value='fileapi')


@pytest.mark.parametrize('failure',['replicas','status','generation','deleting','web','identity','binding','duplicate_env'])
def test_unstopped_or_invalid_target_refused(failure):
    obj=stopped()
    if failure=='replicas':obj['spec']['replicas']=1
    if failure=='status':obj['status']['replicas']=1
    if failure=='generation':obj['status']['observedGeneration']=2
    if failure=='deleting':obj['metadata']['deletionTimestamp']='now'
    if failure=='web':obj['metadata']['name']='file-platform-web'
    if failure=='duplicate_env':obj['spec']['template']['spec']['containers'][0]['env']*=2
    with pytest.raises(ValueError):
        activation_patch(obj,'saved-uid','42',IMAGE,'bad env' if failure=='identity' else 'test-env','invalid' if failure=='binding' else 'b'*64)


def test_replaces_existing_gate_values_without_duplicates():
    obj=stopped()
    obj['spec']['template']['spec']['containers'][0]['env'] += [dict(name='MAINTENANCE_ENABLED',value='0'),dict(name='JOBS_ENVIRONMENT_BINDING',valueFrom=dict(configMapKeyRef=dict(name='old',key='binding')))]
    env=resulting_env(obj,invoke(obj),'containers')
    assert len([v for v in env if v['name']=='MAINTENANCE_ENABLED'])==1
    assert next(v for v in env if v['name']=='JOBS_ENVIRONMENT_BINDING')==dict(name='JOBS_ENVIRONMENT_BINDING',value='b'*64)


def test_existing_sensitive_environment_never_enters_patch_receipt():
    obj=stopped()
    obj['spec']['template']['spec']['containers'][0]['env'].append(dict(name='PRIVATE_TEST_VALUE',value='DO_NOT_RECORD'))
    import json
    assert 'DO_NOT_RECORD' not in json.dumps(invoke(obj))


@pytest.mark.parametrize('role',['worker','dispatcher'])
def test_other_writers_prepare_with_no_initializer(role):
    obj=stopped();obj['metadata']['name']='file-platform-'+role
    pod=obj['spec']['template']['spec'];pod['containers'][0]['name']=role;del pod['initContainers']
    patch=invoke(obj)
    assert not any('/initContainers/' in c['path'] or c['path']=='/spec/replicas' for c in patch)
    values={v['name']:v.get('value') for v in resulting_env(obj,patch,'containers')}
    assert values['MAINTENANCE_ENABLED']=='1'


@pytest.mark.parametrize('key',['readyReplicas','availableReplicas','updatedReplicas'])
def test_any_remaining_replica_refused(key):
    obj=stopped();obj['status'][key]=1
    with pytest.raises(ValueError):invoke(obj)


@pytest.mark.parametrize('value',[None,'3',True])
def test_invalid_observed_generation_refused(value):
    obj=stopped();obj['status']['observedGeneration']=value
    with pytest.raises(ValueError):invoke(obj)


@pytest.mark.parametrize('env',[None,{},[{}],[{'name':'MAINTENANCE_ENABLED','value':'0'}]*2])
def test_ambiguous_initializer_environment_refused(env):
    obj=stopped();obj['spec']['template']['spec']['initContainers'][0]['env']=env
    with pytest.raises(ValueError):invoke(obj)
