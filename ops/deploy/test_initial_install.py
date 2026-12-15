from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock
import pytest
from sqlalchemy.pool import NullPool
from ops.deploy import initial_install as stage


@pytest.fixture
def case(tmp_path, monkeypatch):
    from ops.deploy import initial_action_lock
    monkeypatch.setattr(initial_action_lock,'exclusive_action',nullcontext)
    monkeypatch.setattr(stage,'private_directory',lambda path:None)
    collector=Mock(spec=stage.ActivationCollector)
    collector.resources=dict(JOBS_ENVIRONMENT_ID='env',POD_NAMESPACE='auth-check-aabbccdd',MYSQL_DATABASE='test_auth')
    collector.binding='binding';collector.operation_id='operation';collector.context='context'
    collector.cluster_uid='cluster';collector.namespace_uid='namespace'
    ddl=MagicMock();bootstrap=MagicMock()
    ddl.pool=NullPool(lambda:None);bootstrap.pool=NullPool(lambda:None)
    identity=Mock(return_value=('test_auth','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'))
    monkeypatch.setattr(stage,'database_identity',identity)
    activation=Mock(return_value=dict(status='FROZEN',maintenance_epoch=1,operation_id='operation',environment_id='env'))
    grants=Mock(return_value=dict(status='GRANTS_INSTALLED',privileges_verified=False,evidence_ref='evidence'))
    monkeypatch.setattr(stage,'_activate',activation);monkeypatch.setattr(stage,'_grants',grants)
    return SimpleNamespace(collector=collector,ddl=ddl,bootstrap=bootstrap,root=tmp_path,
        identity=identity,activation=activation,grants=grants)


def invoke(c):
    return stage.run_initial_install(c.ddl,c.bootstrap,c.collector,owner='owner',
        journal_directory=c.root,image='image',node='node')


def test_same_operation_and_epoch_are_forwarded_without_opening(case):
    result=invoke(case)
    assert result['status']=='INITIAL_IDENTITIES_INSTALLED'
    assert result['privileges_verified'] is False and result['business_verified'] is False
    assert result['image']=='image' and result['context']=='context'
    assert result['cluster_uid']=='cluster' and result['namespace_uid']=='namespace'
    assert case.grants.call_args.args == (case.bootstrap,'env','binding','operation','owner',1)
    assert case.grants.call_args.kwargs['pod']=='mysql-test'
    assert case.grants.call_args.kwargs['namespace_uid']=='namespace'
    with pytest.raises(ValueError,match='intent'):invoke(case)
    assert case.activation.call_count==case.grants.call_count==1


def test_different_bootstrap_source_refused_before_activation(case):
    case.identity.side_effect=[('test_auth','one'),('test_auth','two')]
    with pytest.raises(ValueError,match='same database'):invoke(case)
    case.activation.assert_not_called();case.grants.assert_not_called()


def test_source_change_after_migration_never_installs(case):
    case.identity.side_effect=[('test_auth','one'),('test_auth','one'),('test_auth','two')]
    with pytest.raises(RuntimeError,match='reconciliation'):invoke(case)
    case.grants.assert_not_called()
    assert list(case.root.glob('*intent.json'))


@pytest.mark.parametrize('phase',['activation','grants'])
def test_failure_retains_parent_intent_and_does_not_replay(case,phase):
    getattr(case,phase).side_effect=RuntimeError('private details')
    with pytest.raises(RuntimeError,match='reconciliation') as error:invoke(case)
    assert 'private details' not in str(error.value)
    with pytest.raises(ValueError,match='intent'):invoke(case)
    assert case.activation.call_count==1
    if phase=='activation':case.grants.assert_not_called()


@pytest.mark.parametrize('field,value',[('status','OPEN'),('maintenance_epoch',True),
    ('maintenance_epoch',2),('operation_id','other'),('environment_id','other')])
def test_unexpected_migration_result_refuses_grants(case,field,value):
    case.activation.return_value[field]=value
    with pytest.raises(RuntimeError,match='reconciliation'):invoke(case)
    case.grants.assert_not_called()


def test_pooled_bootstrap_connection_refused(case):
    case.bootstrap.pool=object()
    with pytest.raises(ValueError,match='NullPool'):invoke(case)
    case.activation.assert_not_called()


@pytest.mark.parametrize('failure',['source','result'])
def test_grant_completion_cannot_hide_target_change_or_wrong_status(case,failure):
    if failure=='source':
        case.identity.side_effect=[('test_auth','one')]*3+[('test_auth','two')]
    else:case.grants.return_value['status']='OPEN'
    with pytest.raises(RuntimeError,match='reconciliation'):invoke(case)
    assert not (case.root/'initial-install-result.json').exists()


def test_one_global_lock_spans_both_child_stages(case,monkeypatch):
    from contextlib import contextmanager
    from ops.deploy import initial_action_lock
    held=False;entries=[]
    @contextmanager
    def lock():
        nonlocal held
        assert not held
        entries.append('acquire');held=True
        try:yield
        finally:held=False;entries.append('release')
    monkeypatch.setattr(initial_action_lock,'exclusive_action',lock)
    def activate(*args,**kwargs):
        assert held
        return case.activation.return_value
    def grants(*args,**kwargs):
        assert held
        return case.grants.return_value
    case.activation.side_effect=activate;case.grants.side_effect=grants
    invoke(case)
    assert entries==['acquire','release'] and not held
