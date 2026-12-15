import copy
from unittest.mock import patch
import pytest
from ops.deploy import opening_components as gate
from ops.deploy.test_release import manifest

@pytest.fixture
def args():
    release=manifest(); snapshots={}
    for role in ('api','worker','dispatcher','web'):
        image=release['images']['frontend' if role=='web' else 'api']
        snapshots[role]=dict(kind='Deployment',metadata=dict(name='file-platform-'+role,namespace='test',uid=role),spec=dict(replicas=2 if role=='api' else 1,template=dict(spec=dict(containers=[dict(name=role,image=image)]))))
    return dict(manifest=release,snapshots=snapshots,context='test',namespace='test',cluster_uid='cluster',namespace_uid='ns',check_owner=lambda:None)

def test_checks_all_four_without_mutation(args):
    original=copy.deepcopy(args['snapshots'])
    with patch.object(gate,'verify_target') as target,patch.object(gate,'wait_rollout',return_value={'ready':True}) as rollout:
        result=gate.inspect_opening_components(**args)
    assert rollout.call_count==4 and target.call_count==2
    assert result['opening_authorized'] is False
    assert args['snapshots']==original

@pytest.mark.parametrize('bad',['missing','image','namespace','replicas'])
def test_bad_expected_template_fails_before_observation(args,bad):
    if bad=='missing':args['snapshots'].pop('web')
    elif bad=='image':args['snapshots']['web']['spec']['template']['spec']['containers'][0]['image']='wrong'
    elif bad=='namespace':args['snapshots']['api']['metadata']['namespace']='other'
    else:args['snapshots']['api']['spec']['replicas']=1
    with patch.object(gate,'wait_rollout') as rollout,pytest.raises(ValueError):
        gate.inspect_opening_components(**args)
    rollout.assert_not_called()

def test_owner_failure_stops_observation(args):
    def expired():raise ValueError('expired')
    args['check_owner']=expired
    with patch.object(gate,'verify_target'),patch.object(gate,'wait_rollout') as rollout,pytest.raises(ValueError):
        gate.inspect_opening_components(**args)
    rollout.assert_not_called()
