import copy
import pytest
from ops.deploy.initial_job import render


@pytest.fixture
def args():
    return dict(resources=dict(JOBS_ENVIRONMENT_ID='production',MYSQL_HOST='mysql',MYSQL_PORT='3306',
        MYSQL_DATABASE='file_platform',JOBS_REDIS_HOST='redis-jobs',
        OBS_ENDPOINT='https://obs.cn-north-4.myhuaweicloud.com',OBS_BUCKET='business',
        JOBS_CLUSTER_ID='cluster',POD_NAMESPACE='file-platform'),operation_id='first-m4',owner='operator',
        server_uuid='12345678-1234-1234-1234-123456789abc',node='test-node',
        image='swr.cn-north-4.myhuaweicloud.com/file-platform/api@sha256:'+'a'*64)


def test_one_shot_minimal_credentials_and_durable_journal(args):
    rendered=render(**args);job=rendered['job'];spec=job['spec'];pod=spec['template']['spec']
    assert spec['backoffLimit']==0 and spec['podReplacementPolicy']=='Failed'
    assert pod['restartPolicy']=='Never' and pod['automountServiceAccountToken'] is False
    assert 'hostPID' not in pod and 'hostNetwork' not in pod
    container=pod['containers'][0]
    assert container['stdin'] and container['stdinOnce'] and not container.get('tty',False)
    assert container['securityContext']['capabilities']=={'drop':['ALL']}
    assert len(pod['volumes'])==3
    assert pod['volumes'][1]['secret']['secretName']=='mysql-migration-auth'
    assert pod['volumes'][2]['hostPath']==dict(path='/var/lib/file-platform-maintenance/initial/production',type='Directory')
    assert rendered['config_map']['immutable']
    labels=spec['template']['metadata']['labels']
    assert labels['access-mysql']=='true' and labels['component']=='maintenance'
    assert labels['app.kubernetes.io/part-of']=='file-platform'
    assert render(**args)==rendered


@pytest.mark.parametrize('key,value',[('image','api:latest'),('image','other/api@sha256:'+'a'*64),
    ('node','../other'),('operation_id','../escape'),('owner',''),('server_uuid','unknown')])
def test_invalid_target_refused(args,key,value):
    args[key]=value
    with pytest.raises(ValueError):render(**args)


@pytest.mark.parametrize('key,value',[('POD_NAMESPACE','default'),('MYSQL_HOST','other'),
    ('MYSQL_DATABASE','mysql'),('JOBS_ENVIRONMENT_ID','../escape'),('MYSQL_PORT','3307')])
def test_changed_resources_refused(args,key,value):
    args['resources'][key]=value
    with pytest.raises(ValueError):render(**args)


def test_source_changes_pin_new_immutable_config_without_new_job_identity(args):
    first=render(**args)
    args['owner']='second-operator'
    second=render(**args)
    assert first['config_map']['metadata']['name']!=second['config_map']['metadata']['name']
    assert first['job']['metadata']['name']==second['job']['metadata']['name']
