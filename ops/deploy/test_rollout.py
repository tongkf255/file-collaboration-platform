"""Synthetic Deployment observations; no cluster mutation in these tests."""
import copy
import pytest
from ops.deploy.rollout import inspect_rollout

IMAGE = 'registry.example/api@sha256:' + 'a' * 64


def observations():
    expected = dict(kind='Deployment', metadata=dict(name='file-platform-api', namespace='auth-check-aabbccdd', uid='dep'),
        spec=dict(replicas=2, template=dict(spec=dict(containers=[dict(name='api', image=IMAGE)],
            initContainers=[dict(name='check-schema', image=IMAGE)]))))
    deployment = copy.deepcopy(expected)
    deployment['metadata']['generation'] = 3
    deployment['status'] = dict(observedGeneration=3, replicas=2, updatedReplicas=2, readyReplicas=2, availableReplicas=2)
    rs = [dict(metadata=dict(name='rs', uid='rs-uid', namespace='auth-check-aabbccdd', ownerReferences=[dict(kind='Deployment', uid='dep', controller=True)]))]
    rs[0]['spec'] = dict(template=copy.deepcopy(expected['spec']['template']))
    pods = []
    for i in range(2):
        pods.append(dict(metadata=dict(name='pod-'+str(i), uid='pod-uid-'+str(i), namespace='auth-check-aabbccdd',
            ownerReferences=[dict(kind='ReplicaSet', uid='rs-uid', controller=True)]),
            spec=dict(expected['spec']['template']['spec'], nodeName='node-'+str(i)),
            status=dict(phase='Running', conditions=[dict(type='Ready', status='True')],
                containerStatuses=[dict(name='api', ready=True, imageID=IMAGE)],
                initContainerStatuses=[dict(name='check-schema', state=dict(terminated=dict(exitCode=0)), imageID=IMAGE)])))
    return expected, deployment, rs, pods


def test_exact_ready_revision_across_two_nodes():
    result = inspect_rollout(*observations())
    assert result['ready'] is True and result['replicas'] == 2
    assert len(result['pod_uids']) == 2


@pytest.mark.parametrize('failure', ['observed', 'old_replicas', 'available', 'terminating', 'not_ready',
    'old_image', 'image_id', 'init_failed', 'same_node', 'unknown_owner', 'phase'])
def test_incomplete_rollout_not_ready(failure):
    args = observations(); expected, deployment, rs, pods = args
    if failure == 'observed': deployment['status']['observedGeneration'] = 2
    if failure == 'old_replicas': deployment['status']['replicas'] = 3
    if failure == 'available': deployment['status']['availableReplicas'] = 1
    if failure == 'terminating': pods[0]['metadata']['deletionTimestamp'] = 'now'
    if failure == 'not_ready': pods[0]['status']['containerStatuses'][0]['ready'] = False
    if failure == 'old_image': pods[0]['spec'] = copy.deepcopy(pods[0]['spec']); pods[0]['spec']['containers'][0]['image'] = 'old'
    if failure == 'image_id': pods[0]['status']['containerStatuses'][0]['imageID'] = 'sha256:' + 'b'*64
    if failure == 'init_failed': pods[0]['status']['initContainerStatuses'][0]['state']['terminated']['exitCode'] = 1
    if failure == 'same_node': pods[1]['spec']['nodeName'] = pods[0]['spec']['nodeName']
    if failure == 'unknown_owner': pods[0]['metadata']['ownerReferences'][0]['uid'] = 'other'
    if failure == 'phase': pods[0]['status']['phase'] = 'Pending'
    assert inspect_rollout(*args) is None


@pytest.mark.parametrize('failure', ['uid', 'namespace', 'spec', 'kind', 'zero'])
def test_target_drift_is_rejected(failure):
    args = observations(); expected, deployment, rs, pods = args
    if failure == 'uid': deployment['metadata']['uid'] = 'other'
    if failure == 'namespace': deployment['metadata']['namespace'] = 'other'
    if failure == 'kind': deployment['kind'] = 'StatefulSet'
    if failure == 'spec': deployment['spec']['replicas'] = 1
    if failure == 'zero': expected['spec']['replicas'] = deployment['spec']['replicas'] = 0
    with pytest.raises(ValueError): inspect_rollout(*args)


def test_old_replica_set_with_same_image_cannot_pass():
    expected, deployment, rs, pods = observations()
    rs[0]['spec']['template']['spec']['containers'][0]['env'] = [{'name':'OLD_CONFIGURATION','value':'1'}]
    assert inspect_rollout(expected, deployment, rs, pods) is None


def test_wait_pins_context_and_checks_owner():
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from ops.deploy.rollout import wait_rollout
    expected, deployment, rs, pods = observations()
    owner = Mock()
    def reply(command, **kwargs):
        assert command[1:3] == ['--context','trusted']
        kind = command[command.index('get')+1]
        value = deployment if kind=='deployment' else dict(items=rs if kind=='replicasets' else pods)
        return SimpleNamespace(returncode=0,stdout=json.dumps(value))
    with patch('ops.deploy.rollout.subprocess.run',side_effect=reply) as run:
        assert wait_rollout(expected,context='trusted',timeout=10,check_owner=owner)['ready'] is True
        assert run.call_count==3 and owner.call_count==2


def test_late_rollout_result_rejected():
    import json
    from types import SimpleNamespace
    from unittest.mock import patch
    from ops.deploy.rollout import wait_rollout
    expected, deployment, rs, pods = observations()
    clock=[0]
    def reply(command, **kwargs):
        kind=command[command.index('get')+1]
        value=deployment if kind=='deployment' else dict(items=rs if kind=='replicasets' else pods)
        if kind=='pods': clock[0]=11
        return SimpleNamespace(returncode=0,stdout=json.dumps(value))
    with patch('ops.deploy.rollout.subprocess.run',side_effect=reply):
        with pytest.raises(TimeoutError):
            wait_rollout(expected,context='trusted',timeout=10,check_owner=lambda:None,monotonic=lambda:clock[0])


def test_lost_owner_stops_before_query():
    from unittest.mock import Mock, patch
    from ops.deploy.rollout import wait_rollout
    with patch('ops.deploy.rollout.subprocess.run') as run:
        with pytest.raises(ValueError):
            wait_rollout(observations()[0],context='trusted',timeout=10,check_owner=Mock(side_effect=ValueError))
        run.assert_not_called()
