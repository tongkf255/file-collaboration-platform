import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ops.deploy.cluster_target import verify_target


def response(command, **kwargs):
    name = command[command.index('namespace') + 1]
    return SimpleNamespace(returncode=0, stdout=json.dumps(dict(kind='Namespace', metadata=dict(
        name=name, uid='cluster-uid' if name == 'kube-system' else 'namespace-uid'))))


def test_explicit_context_and_identities():
    with patch('ops.deploy.cluster_target.subprocess.run', side_effect=response) as run:
        verify_target(context='trusted', namespace='auth-check-aabbccdd',
                      cluster_uid='cluster-uid', namespace_uid='namespace-uid')
    assert run.call_count == 2
    for call in run.call_args_list:
        command = call.args[0]
        assert command[1:3] == ['--context', 'trusted']
        assert call.kwargs['timeout'] == 30


@pytest.mark.parametrize('failure', ['cluster', 'namespace', 'name', 'kind', 'exit', 'json'])
def test_wrong_target_rejected(failure):
    def reply(command, **kwargs):
        value = response(command, **kwargs)
        obj = json.loads(value.stdout)
        if failure == 'cluster' and obj['metadata']['name'] == 'kube-system': obj['metadata']['uid'] = 'wrong'
        if failure == 'namespace' and obj['metadata']['name'] != 'kube-system': obj['metadata']['uid'] = 'wrong'
        if failure == 'name': obj['metadata']['name'] = 'wrong'
        if failure == 'kind': obj['kind'] = 'Pod'
        if failure == 'exit': value.returncode = 1
        value.stdout = 'invalid' if failure == 'json' else json.dumps(obj)
        return value
    with patch('ops.deploy.cluster_target.subprocess.run', side_effect=reply):
        with pytest.raises(ValueError):
            verify_target(context='trusted', namespace='auth-check-aabbccdd',
                          cluster_uid='cluster-uid', namespace_uid='namespace-uid')


@pytest.mark.parametrize('field', ['context', 'namespace', 'cluster_uid', 'namespace_uid'])
def test_missing_identity_never_calls(field):
    args = dict(context='trusted', namespace='auth-check-aabbccdd', cluster_uid='cluster-uid', namespace_uid='namespace-uid')
    args[field] = ''
    with patch('ops.deploy.cluster_target.subprocess.run') as run:
        with pytest.raises(ValueError): verify_target(**args)
        run.assert_not_called()
