"""M3 workload resources; API and authentication Redis remain independent."""
import argparse
import json
from pathlib import Path
import re
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from deployment_images import image_settings

NS='file-platform'
REDIS='docker.io/library/redis:8.2.10@sha256:a1da393d1b8099236b645f1471d2e93bcdcdcbbf7e829b38bcc9b71227f0a901'


def resource(kind,name,spec=None,api='v1',**extra):
    value=dict(apiVersion=api,kind=kind,metadata=dict(name=name,namespace=NS),**extra)
    if spec is not None:value['spec']=spec
    return value


def render_jobs(image,environment,binding,cluster_id='deployment-cluster',image_pull_secret=None):
    pull_policy, pull_secrets = image_settings(image, image_pull_secret)
    if not re.fullmatch('[a-z0-9-]{1,64}',environment) or not re.fullmatch('[a-f0-9]{64}',binding):raise ValueError('Invalid environment binding')
    result=[resource('ConfigMap','file-platform-jobs-config',data={
        'JOBS_ENABLED':'1','JOBS_ENVIRONMENT_ID':environment,'JOBS_ENVIRONMENT_BINDING':binding,
        'JOBS_REDIS_HOST':'redis-jobs','JOBS_REDIS_PASSWORD_FILE':'/run/job-queue/password',
        'JOBS_CLUSTER_ID':cluster_id,'POD_NAMESPACE':NS})]
    security=dict(allowPrivilegeEscalation=False,readOnlyRootFilesystem=True,capabilities={'drop':['ALL']})
    dns={'to':[{'namespaceSelector':{'matchLabels':{'kubernetes.io/metadata.name':'kube-system'}},'podSelector':{'matchLabels':{'k8s-app':'kube-dns'}}}],
         'ports':[{'protocol':'UDP','port':53},{'protocol':'TCP','port':53}]}
    for role in ('worker','dispatcher'):
        name='file-platform-'+role
        labels={'app':name,'app.kubernetes.io/part-of':'file-platform','component':role,'access-mysql':'true','access-job-queue':'true'}
        mounts=[{'name':'mysql-auth','mountPath':'/run/mysql-auth','readOnly':True},
                {'name':'job-queue','mountPath':'/run/job-queue','readOnly':True},{'name':'temporary','mountPath':'/tmp'}]
        volumes=[{'name':'mysql-auth','secret':{'secretName':'mysql-'+role+'-auth','defaultMode':292,'items':[{'key':'password','path':'app-password'}]}},
                 {'name':'job-queue','secret':{'secretName':'redis-jobs-auth','defaultMode':292}},
                 {'name':'temporary','emptyDir':{'sizeLimit':'256Mi'}}]
        envfrom=[{'configMapRef':{'name':'file-platform-api-config'}},{'configMapRef':{'name':'file-platform-jobs-config'}}]
        envfrom.append({'configMapRef':{'name':'obs-config'}})
        if role=='worker':
            mounts.append({'name':'obs-auth','mountPath':'/run/obs-auth','readOnly':True})
            volumes.append({'name':'obs-auth','secret':{'secretName':'obs-worker-auth','defaultMode':292}})
        probe=['python','-c',"import pathlib,time; p=pathlib.Path('/tmp/"+role+"-heartbeat'); assert p.is_file() and time.time()-float(p.read_text())<60"]
        container=dict(name=role,image=image,imagePullPolicy=pull_policy,command=['python','-m','file_platform.job_runtime',role],
            envFrom=envfrom,env=[{'name':'MYSQL_USER','value':'file'+role},
                {'name':'MAINTENANCE_ENABLED','value':'1'}],securityContext=security,volumeMounts=mounts,
            resources={'requests':{'cpu':'250m' if role=='worker' else '50m','memory':'384Mi' if role=='worker' else '128Mi','ephemeral-storage':'64Mi'},
                       'limits':{'cpu':'1' if role=='worker' else '500m','memory':'1Gi' if role=='worker' else '256Mi','ephemeral-storage':'384Mi'}},
            readinessProbe={'exec':{'command':probe},'periodSeconds':10,'timeoutSeconds':5},
            startupProbe={'exec':{'command':probe},'periodSeconds':5,'failureThreshold':30})
        # No liveness probe on dependencies: recover from DB/queue outages in place.
        pod=dict(automountServiceAccountToken=False,terminationGracePeriodSeconds=210,
            securityContext={'runAsNonRoot':True,'runAsUser':10001,'runAsGroup':10001,'seccompProfile':{'type':'RuntimeDefault'}},
            affinity={'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':['node-02','node-03']}]}]}}},
            containers=[container],volumes=volumes)
        pod.update(pull_secrets)
        result.append(resource('Deployment',name,api='apps/v1',spec={'replicas':1,'revisionHistoryLimit':2,'strategy':{'type':'Recreate'},
            'selector':{'matchLabels':{'app':name}},'template':{'metadata':{'labels':labels},'spec':pod}}))
        egress=[dns,{'to':[{'podSelector':{'matchLabels':{'app':'mysql'}}}],'ports':[{'protocol':'TCP','port':3306}]},
            {'to':[{'podSelector':{'matchLabels':{'app':'redis-jobs'}}}],'ports':[{'protocol':'TCP','port':6379}]}]
        if role=='worker':egress.append({'to':[{'ipBlock':{'cidr':'0.0.0.0/0'}}],'ports':[{'protocol':'TCP','port':443}]})
        result.append(resource('NetworkPolicy',name,api='networking.k8s.io/v1',spec={'podSelector':{'matchLabels':{'app':name}},'policyTypes':['Ingress','Egress'],'ingress':[],'egress':egress}))
    startup="""umask 077
password="$(cat /run/job-queue/password)"
case "$password" in ''|*[!0-9a-f]*) exit 1;; esac
[ "${#password}" -eq 64 ]
printf 'bind 0.0.0.0\nport 6379\nprotected-mode yes\nrequirepass %s\nsave ""\nappendonly no\nmaxmemory 96mb\nmaxmemory-policy noeviction\n' "$password" > /tmp/redis.conf
unset password
exec redis-server /tmp/redis.conf
"""
    broker=resource('Deployment','redis-jobs',api='apps/v1',spec={'replicas':1,'strategy':{'type':'Recreate'},
        'selector':{'matchLabels':{'app':'redis-jobs'}},'template':{'metadata':{'labels':{'app':'redis-jobs','app.kubernetes.io/part-of':'file-platform'}},'spec':{
            'automountServiceAccountToken':False,'securityContext':{'runAsNonRoot':True,'runAsUser':999,'runAsGroup':999,'seccompProfile':{'type':'RuntimeDefault'}},
            'nodeSelector':{'kubernetes.io/hostname':'node-03'},'containers':[{'name':'redis','image':REDIS,'imagePullPolicy':'IfNotPresent',
            'command':['sh','-ec',startup],'securityContext':security,'resources':{'requests':{'cpu':'50m','memory':'64Mi'},'limits':{'cpu':'500m','memory':'128Mi'}},
            'volumeMounts':[{'name':'job-queue','mountPath':'/run/job-queue','readOnly':True},{'name':'temporary','mountPath':'/tmp'}],
            'readinessProbe':{'exec':{'command':['sh','-ec','REDISCLI_AUTH="$(cat /run/job-queue/password)" redis-cli ping | grep -q PONG']},'periodSeconds':5}}],
            'volumes':[{'name':'job-queue','secret':{'secretName':'redis-jobs-auth','defaultMode':292}},{'name':'temporary','emptyDir':{'sizeLimit':'16Mi'}}]}}})
    result.extend([broker,resource('Service','redis-jobs',spec={'selector':{'app':'redis-jobs'},'ports':[{'port':6379,'targetPort':6379}]}),
        resource('NetworkPolicy','file-platform-job-broker',api='networking.k8s.io/v1',spec={'podSelector':{'matchLabels':{'app':'redis-jobs'}},
            'policyTypes':['Ingress','Egress'],'egress':[],'ingress':[{'from':[{'podSelector':{'matchLabels':{'access-job-queue':'true'}}}], 'ports':[{'protocol':'TCP','port':6379}]}]})])
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('image','environment','binding','output','cluster-id'):parser.add_argument('--'+key,required=True)
    parser.add_argument('--image-pull-secret',help='Name of one existing registry Secret (no credentials)')
    args=parser.parse_args()
    Path(args.output).write_text(json.dumps({'apiVersion':'v1','kind':'List','items':render_jobs(args.image,args.environment,args.binding,args.cluster_id,args.image_pull_secret)},indent=2)+'\n')
