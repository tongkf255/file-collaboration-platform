from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from ops.deploy import initial_runtime as s


@pytest.fixture
def case(tmp_path,monkeypatch):
    from ops.deploy import initial_action_lock
    monkeypatch.setattr(initial_action_lock,'exclusive_action',nullcontext)
    monkeypatch.setattr(s,'private_directory',lambda path:None)
    monkeypatch.setattr(s,'database_state',lambda owned:{'db_revision':'0007_maintenance'})
    identity=Mock(return_value=('test_auth','uuid'));monkeypatch.setattr(s,'database_identity',identity)
    snapshot={'spec':{'replicas':2},'metadata':{'uid':'trusted'}}
    components=Mock(return_value={'status':'INITIAL_COMPONENTS_READY','api_snapshot':snapshot})
    http=Mock(return_value={'status':'SERVICE_HTTP_CONFIRMED'})
    backup=Mock(return_value={'status':'SUCCEEDED'})
    for name,fn in [('_components',components),('_http',http),('_backup',backup)]:monkeypatch.setattr(s,name,fn)
    return SimpleNamespace(root=tmp_path,owned=(object(),'env','binding','op','owner',1),
        identity=identity,components=components,http=http,backup=backup,snapshot=snapshot)


def run(c):
    return s.run_initial_runtime(*c.owned,request_id='initial',directory=c.root,
        resource_config={'MYSQL_DATABASE':'test_auth','OBS_BUCKET':'business'},
        context='context',cluster_uid='cluster',namespace_uid='ns',image='image',
        backup_directory=c.root,bucket='backup')


def test_pinned_component_snapshot_reaches_http_before_backup(case):
    events=[]
    for name in ('components','http','backup'):
        fn=getattr(case,name)
        def observe(*a,_name=name,_fn=fn,**kw):events.append(_name);return _fn.return_value
        fn.side_effect=observe
    result=run(case)
    assert events==['components','http','backup']
    assert case.http.call_args.kwargs['snapshot'] is case.snapshot
    assert result['business_verified'] is False
    with pytest.raises(ValueError,match='intent'):run(case)
    assert case.components.call_count==1


@pytest.mark.parametrize('phase',['components','http','backup'])
def test_stage_failure_never_advances_or_replays(case,phase):
    getattr(case,phase).side_effect=RuntimeError('private details')
    with pytest.raises(RuntimeError,match='reconciliation') as error:run(case)
    assert 'private details' not in str(error.value)
    if phase=='components':case.http.assert_not_called()
    if phase!='backup':case.backup.assert_not_called()
    with pytest.raises(ValueError,match='intent'):run(case)


def test_database_change_after_components_stops_http(case):
    case.identity.side_effect=[('test_auth','uuid'),('test_auth','uuid'),('test_auth','other')]
    with pytest.raises(RuntimeError,match='reconciliation'):run(case)
    case.http.assert_not_called();case.backup.assert_not_called()


def test_wrong_database_refused_before_mutation(case):
    case.identity.return_value=('file_platform','uuid')
    with pytest.raises(ValueError):run(case)
    case.components.assert_not_called()
