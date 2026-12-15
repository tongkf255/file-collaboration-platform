import json
from unittest.mock import Mock
import pytest
from ops.deploy.initial_job_channel import ChildChannel,ParentChannel,LIMIT
from ops.deploy.initial_job_channel import failure_summary


def test_diagnostic_keeps_hidden_cause_without_sql_or_secrets():
    try:
        try:raise ValueError('private-password SELECT secret FROM credentials')
        except ValueError:raise RuntimeError('reconcile') from None
    except RuntimeError as error:
        summary=failure_summary(error)
    assert [e['error_type'] for e in summary]==['RuntimeError','ValueError']
    assert all(e['frames'] for e in summary)
    assert 'private-password' not in json.dumps(summary) and 'SELECT' not in json.dumps(summary)


def test_frozen_module_frame_is_safe_for_parent_diagnostic():
    try:exec(compile('raise ValueError("private-message")','<frozen importlib._bootstrap>','exec'))
    except ValueError as error:summary=failure_summary(error)
    assert summary[0]['frames'][-1]['file']=='<frozen_importlib._bootstrap>'
    assert 'private-message' not in json.dumps(summary)


def channel():
    verify=Mock(side_effect=[{"evidence":"first"},{"evidence":"fresh"}])
    bind=Mock()
    parent=ParentChannel("op","pod",verify=verify,bind=bind)
    queue=[]
    child=ChildChannel("op","pod",read=lambda:queue.pop(0),
        write=lambda line:queue.append(parent.respond(line)))
    return child,parent,verify,bind


def test_live_verification_and_actual_connection_binding():
    child,parent,verify,bind=channel()
    assert child.verify()=={"evidence":"first"}
    child.bind(147)
    assert child.verify()=={"evidence":"fresh"}
    assert verify.call_count==2
    bind.assert_called_once_with(147)
    assert parent.sequence==3


@pytest.mark.parametrize("field,value",[("operation_id","other"),("pod_uid","replacement"),
    ("sequence",True),("sequence",2),("nonce","wrong"),("kind","open")])
def test_wrong_reply_permanently_closes_channel(field,value):
    lines=[]
    def read():
        reply=json.loads(lines[0]);reply.pop("payload");reply["result"]={}
        reply[field]=value
        return json.dumps(reply)
    child=ChildChannel("op","pod",read=read,write=lines.append)
    with pytest.raises(ValueError):child.verify()
    with pytest.raises(RuntimeError):child.verify()
    assert len(lines)==1


def test_duplicate_request_cannot_reuse_evidence():
    _,parent,verify,_=channel()
    request=json.dumps(dict(operation_id="op",pod_uid="pod",sequence=1,
        nonce="a"*64,kind="verify",payload={}))
    parent.respond(request)
    with pytest.raises(ValueError):parent.respond(request)
    assert verify.call_count==1


def test_second_binding_refused():
    child,_,_,bind=channel()
    child.bind(1)
    with pytest.raises(ValueError):child.bind(2)
    bind.assert_called_once_with(1)


@pytest.mark.parametrize("error",[EOFError(),TimeoutError(),ValueError("bad JSON")])
def test_transport_failure_never_retries(error):
    write=Mock();read=Mock(side_effect=error)
    child=ChildChannel("op","pod",read=read,write=write)
    with pytest.raises(type(error)):child.verify()
    with pytest.raises(RuntimeError):child.verify()
    assert write.call_count==read.call_count==1


def test_parent_failure_prevents_later_permission():
    child,parent,verify,_=channel()
    verify.side_effect=RuntimeError("isolation lost")
    with pytest.raises(RuntimeError):child.verify()
    assert parent.failed and child.failed


def test_oversized_request_refused_without_live_probe():
    _,parent,verify,_=channel()
    with pytest.raises(ValueError):parent.respond("x"*(LIMIT+1))
    verify.assert_not_called()
