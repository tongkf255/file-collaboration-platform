"""Control-node Job driver. Creates once, attaches once, retains all failures.

No namespace/resource deletion, automatic retry, replacement or business reopen.
The selected node's persistent journal must be prepared before entering here.
"""
import json
from pathlib import Path
import subprocess
import time
import re

from file_platform.maintenance_activation import _save
from ops.deploy.initial_job import render
from ops.deploy.initial_job_channel import ParentChannel,read_line


def run_job(collector,*,owner,server_uuid,image,node,journal_directory,verify):
    rendered=render(collector.resources,operation_id=collector.operation_id,owner=owner,
        server_uuid=server_uuid,image=image,node=node)
    directory=Path(journal_directory)
    intent=directory/('initial-job-'+collector.resources['JOBS_ENVIRONMENT_ID']+'.json')
    if intent.exists():raise ValueError('Existing Job intent requires reconciliation')
    base=['kubectl','--context',collector.context,'--namespace',collector.namespace,'--request-timeout=10s']
    def kube(*args,data=None):
        completed=subprocess.run([*base,*args],input=None if data is None else json.dumps(data).encode(),
            capture_output=True,timeout=40,check=False)
        if completed.returncode:raise RuntimeError('Migration Job action failed; reconcile')
        return completed.stdout
    # No Job may start until a fresh external verification has succeeded.
    verify()
    _save(intent,dict(status='INTENT',operation_id=collector.operation_id,
        environment_id=collector.resources['JOBS_ENVIRONMENT_ID'],rendered=rendered))
    kube('create','-f','-',data=rendered['config_map'])
    kube('create','-f','-',data=rendered['job'])
    name=rendered['job']['metadata']['name']
    deadline=time.monotonic()+100
    while True:
        pods=json.loads(kube('get','pods','-l','job-name='+name,'-o','json'))['items']
        if len(pods)>1:raise RuntimeError('Duplicate migration Pods; reconcile')
        if pods:
            pod=pods[0]
            if pod.get('status',{}).get('phase') in ('Failed','Succeeded'):
                raise RuntimeError('Migration Pod exited before attachment')
            statuses=pod.get('status',{}).get('containerStatuses',[])
            if len(statuses)==1 and 'running' in statuses[0].get('state',{}):break
        if time.monotonic()>=deadline:raise TimeoutError('Migration Pod not ready; reconcile')
        time.sleep(1)
    pod_name=pod['metadata']['name']
    identity=collector.bind_migration_job(rendered,pod_name)
    _save(directory/('initial-job-'+collector.resources['JOBS_ENVIRONMENT_ID']+'-bound.json'),
        dict(identity,pod_name=pod_name,job_name=name,operation_id=collector.operation_id))
    channel=ParentChannel(collector.operation_id,identity['pod_uid'],verify=verify,
        bind=collector.bind_migration_connection)
    attached=subprocess.Popen([*base,'attach',pod_name,'-c','migration','-i'],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        attached.stdin.write((json.dumps(dict(kind='start',operation_id=collector.operation_id,
            pod_uid=identity['pod_uid']))+'\n').encode());attached.stdin.flush()
        while True:
            raw=read_line(attached.stdout.fileno(),timeout=90)
            message=json.loads(raw)
            if message.get('kind')=='stopped':
                diagnostic=message.get('diagnostic',[])
                if not isinstance(diagnostic,list) or not 1<=len(diagnostic)<=6:
                    raise ValueError('Invalid child diagnostic')
                for entry in diagnostic:
                    if (not isinstance(entry,dict) or set(entry)!={'error_type','frames'}
                            or not isinstance(entry['error_type'],str)
                            or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}',entry['error_type'])
                            or not isinstance(entry['frames'],list) or len(entry['frames'])>12):
                        raise ValueError('Invalid child diagnostic')
                    for frame in entry['frames']:
                        if (not isinstance(frame,dict) or set(frame)!={'file','function','line'}
                                or type(frame['line']) is not int or not 0<frame['line']<1000000
                                or any(not isinstance(frame[k],str) or not re.fullmatch(r'[A-Za-z0-9_.<>-]{1,128}',frame[k]) for k in ('file','function'))):
                            raise ValueError('Invalid child diagnostic frame')
                _save(directory/('initial-job-'+collector.resources['JOBS_ENVIRONMENT_ID']+'-stopped.json'),
                    dict(status='STOPPED_RECONCILE',identity=identity,diagnostic=diagnostic))
                raise RuntimeError('Migration child stopped; inspect private diagnostic and actual schema')
            if message.get('kind')=='result':
                result=message.get('result',{})
                if (message.get('operation_id')!=collector.operation_id or message.get('pod_uid')!=identity['pod_uid']
                        or not channel.bound or result.get('status')!='FROZEN'
                        or result.get('maintenance_epoch')!=1 or result.get('operation_id')!=collector.operation_id
                        or result.get('environment_id')!=collector.resources['JOBS_ENVIRONMENT_ID']):
                    raise ValueError('Unbound migration completion')
                break
            reply=channel.respond(raw)
            attached.stdin.write(reply.encode());attached.stdin.flush()
        if attached.wait(timeout=40)!=0:raise RuntimeError('Migration attachment failed; reconcile')
    finally:
        # Closing stdinOnce stops a waiting child. It is not proof that an active
        # DDL stopped: retain Job and journals for actual-state reconciliation.
        try:
            attached.stdin.close()
        except BrokenPipeError:
            pass  # The child already closed its input; still reap local kubectl.
        if attached.poll() is None:
            attached.terminate()
            try:attached.wait(timeout=10)
            except subprocess.TimeoutExpired:
                attached.kill();attached.wait(timeout=10)
        attached.stdout.close()
    deadline=time.monotonic()+40
    while True:
        job=json.loads(kube('get','job',name,'-o','json'))
        if job['metadata']['uid']!=identity['job_uid']:raise ValueError('Migration Job replaced')
        status=job.get('status',{})
        if status.get('failed',0):raise RuntimeError('Migration Job failed; reconcile')
        if any(c.get('type')=='Complete' and c.get('status')=='True' for c in status.get('conditions',[])):break
        if time.monotonic()>=deadline:raise TimeoutError('Migration Job completion uncertain')
        time.sleep(1)
    pods=json.loads(kube('get','pods','-l','job-name='+name,'-o','json'))['items']
    if len(pods)!=1 or pods[0]['metadata']['uid']!=identity['pod_uid']:
        raise ValueError('Migration completion has different or duplicate Pods')
    statuses=pods[0].get('status',{}).get('containerStatuses',[])
    if (len(statuses)!=1 or statuses[0].get('name')!='migration'
            or statuses[0].get('restartCount')!=0
            or statuses[0].get('state',{}).get('terminated',{}).get('exitCode')!=0):
        raise ValueError('Migration exit was not confirmed')
    _save(directory/('initial-job-'+collector.resources['JOBS_ENVIRONMENT_ID']+'-result.json'),
        dict(status='FROZEN',identity=identity,activation=result,exit_code=0))
    return result
