import io
import json
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from ops.deploy import initial_job_runner as r
from ops.deploy.test_initial_job import args


@pytest.fixture
def runtime(args,tmp_path,monkeypatch):
    collector=Mock(resources=args['resources'],operation_id=args['operation_id'],context='context',namespace='file-platform')
    collector.bind_migration_job.return_value=dict(job_uid='job-uid',pod_uid='pod-uid')
    pod=dict(metadata=dict(name='pod-name',uid='pod-uid'),status=dict(phase='Running',containerStatuses=[
        dict(name='migration',restartCount=0,state={'running':{}})]))
    job=dict(metadata=dict(uid='job-uid'),status=dict(conditions=[dict(type='Complete',status='True')]))
    calls=[]
    def command(argv,**kwargs):
        calls.append(argv)
        if 'create' in argv:return SimpleNamespace(returncode=0,stdout=b'created')
        if 'pods' in argv:return SimpleNamespace(returncode=0,stdout=json.dumps({'items':[pod]}).encode())
        return SimpleNamespace(returncode=0,stdout=json.dumps(job).encode())
    monkeypatch.setattr(r.subprocess,'run',command)
    stream=Mock();stream.stdin=io.BytesIO();stream.stdout=Mock();stream.stdout.fileno.return_value=17
    stream.poll.return_value=0
    def wait(**_):
        pod['status']['phase']='Succeeded'
        pod['status']['containerStatuses'][0]['state']={'terminated':{'exitCode':0}}
        return 0
    stream.wait.side_effect=wait
    popen=Mock(return_value=stream);monkeypatch.setattr(r.subprocess,'Popen',popen)
    messages=[]
    for sequence,(kind,payload) in enumerate([('verify',{}),('bind',{'connection_id':123}),('verify',{}),('verify',{})],1):
        messages.append(json.dumps(dict(kind=kind,payload=payload,operation_id=args['operation_id'],
            pod_uid='pod-uid',sequence=sequence,nonce='a'*64)).encode())
    messages.append(json.dumps(dict(kind='result',operation_id=args['operation_id'],pod_uid='pod-uid',
        result=dict(status='FROZEN',maintenance_epoch=1,operation_id=args['operation_id'],environment_id='production'))).encode())
    read=Mock(side_effect=lambda *_args,**_kwargs:messages.pop(0));monkeypatch.setattr(r,'read_line',read)
    verify=Mock(return_value={'live':'evidence'})
    def invoke():
        return r.run_job(collector,owner=args['owner'],server_uuid=args['server_uuid'],image=args['image'],
            node=args['node'],journal_directory=tmp_path,verify=verify)
    return SimpleNamespace(invoke=invoke,collector=collector,verify=verify,read=read,messages=messages,
        root=tmp_path,calls=calls,popen=popen,stream=stream,pod=pod,job=job)


def test_success_requires_protocol_actual_job_and_exit(runtime):
    assert runtime.invoke()['status']=='FROZEN'
    assert runtime.verify.call_count==4
    runtime.collector.bind_migration_connection.assert_called_once_with(123)
    record=json.loads((runtime.root/'initial-job-production-result.json').read_text())
    assert record['exit_code']==0 and record['identity']['pod_uid']=='pod-uid'
    assert not any('delete' in call for call in runtime.calls)
    with pytest.raises(ValueError,match='intent'):runtime.invoke()
    assert runtime.popen.call_count==1


def test_preflight_failure_does_not_create(runtime):
    runtime.verify.side_effect=ValueError('not isolated')
    with pytest.raises(ValueError):runtime.invoke()
    assert runtime.calls==[] and list(runtime.root.iterdir())==[]


def test_uncertain_job_creation_keeps_intent_and_no_attach(runtime,monkeypatch):
    monkeypatch.setattr(r.subprocess,'run',Mock(side_effect=r.subprocess.TimeoutExpired('kubectl',40)))
    with pytest.raises(r.subprocess.TimeoutExpired):runtime.invoke()
    assert (runtime.root/'initial-job-production.json').exists()
    runtime.popen.assert_not_called()


def test_disconnection_keeps_intent_without_success_or_retry(runtime):
    runtime.read.side_effect=EOFError()
    with pytest.raises(EOFError):runtime.invoke()
    assert (runtime.root/'initial-job-production-bound.json').exists()
    assert not (runtime.root/'initial-job-production-result.json').exists()
    with pytest.raises(ValueError,match='intent'):runtime.invoke()
    assert runtime.popen.call_count==1


def test_replaced_job_after_result_is_not_success(runtime):
    runtime.job['metadata']['uid']='replacement'
    with pytest.raises(ValueError,match='replaced'):runtime.invoke()
    assert not (runtime.root/'initial-job-production-result.json').exists()


def test_reported_result_without_binding_refused(runtime):
    runtime.messages[:]=[runtime.messages[-1]]
    with pytest.raises(ValueError,match='completion'):runtime.invoke()
    assert not (runtime.root/'initial-job-production-result.json').exists()


def test_child_stop_saved_as_diagnostic_not_misreported_as_channel_mismatch(runtime):
    diagnostic=[dict(error_type='ValueError',frames=[dict(file='activation.py',function='verify',line=12)])]
    runtime.messages[:]=[json.dumps(dict(kind='stopped',diagnostic=diagnostic)).encode()]
    with pytest.raises(RuntimeError,match='child stopped'):runtime.invoke()
    assert json.loads((runtime.root/'initial-job-production-stopped.json').read_text())['diagnostic']==diagnostic
    assert not (runtime.root/'initial-job-production-result.json').exists()


def test_broken_input_pipe_still_reaps_local_attachment(runtime):
    runtime.stream.stdin=Mock()
    runtime.stream.stdin.close.side_effect=BrokenPipeError()
    runtime.stream.poll.return_value=None
    runtime.read.side_effect=EOFError()
    with pytest.raises(EOFError):runtime.invoke()
    runtime.stream.terminate.assert_called_once()
    runtime.stream.wait.assert_called_once()
    runtime.stream.stdout.close.assert_called_once()
