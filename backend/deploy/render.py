"""Render reviewable JSON manifests (accepted by kubectl); contains no credentials."""
import argparse
import copy
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from file_platform.config import AuthSettings
from deployment_images import image_settings

NS = 'file-platform'


def resource(kind, name, spec=None, api='v1', **extra):
    result = {'apiVersion':api,'kind':kind,'metadata':{'name':name,'namespace':NS},**extra}
    if spec is not None: result['spec']=spec
    return result


def render(image, origin, image_pull_secret=None):
    AuthSettings(public_origin=origin)
    pull_policy, pull_secrets = image_settings(image, image_pull_secret)
    config = resource('ConfigMap','file-platform-api-config',data={
        'MYSQL_HOST':'mysql','MYSQL_PORT':'3306','MYSQL_DATABASE':'file_platform','MYSQL_USER':'fileapp',
        'MYSQL_PASSWORD_FILE':'/run/mysql-auth/app-password',
        'REDIS_HOST':'redis','REDIS_PORT':'6379','REDIS_PASSWORD_FILE':'/run/redis-auth/password',
        'OBS_ACCESS_KEY_ID_FILE':'/run/obs-auth/access-key-id','OBS_SECRET_ACCESS_KEY_FILE':'/run/obs-auth/secret-access-key',
        'AUTH_PUBLIC_ORIGIN':origin,'AUTH_ABSOLUTE_SECONDS':'28800','AUTH_IDLE_SECONDS':'1800',
        'AUTH_RATE_WINDOW_SECONDS':'300','AUTH_ACCOUNT_ATTEMPTS':'10','AUTH_SOURCE_ATTEMPTS':'50'})
    security = {'allowPrivilegeEscalation':False,'readOnlyRootFilesystem':True,'capabilities':{'drop':['ALL']}}
    maintenance_env = [{'name': 'MAINTENANCE_ENABLED', 'value': '1'}] + [
        {'name': key, 'valueFrom': {'configMapKeyRef': {'name': 'file-platform-jobs-config', 'key': key}}}
        for key in ('JOBS_ENVIRONMENT_ID', 'JOBS_ENVIRONMENT_BINDING')]
    base = {'automountServiceAccountToken':False,'restartPolicy':'Never',
            'securityContext':{'runAsNonRoot':True,'runAsUser':10001,'runAsGroup':10001,'seccompProfile':{'type':'RuntimeDefault'}},
            'affinity':{'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':['node-02','node-03']}]}]}}},
            'containers':[{'name':'maintenance','image':image,'imagePullPolicy':pull_policy,'securityContext':security,
                           'envFrom':[{'configMapRef':{'name':'file-platform-api-config'}}],
                           'resources':{'requests':{'cpu':'100m','memory':'128Mi'},'limits':{'cpu':'1','memory':'384Mi'}},
                           'volumeMounts':[{'name':'mysql-auth','mountPath':'/run/mysql-auth','readOnly':True}]}],
            'volumes':[{'name':'mysql-auth','secret':{'secretName':'mysql-auth','defaultMode':292,
                         'items':[{'key':'app-password','path':'app-password'}]}}]}
    base.update(pull_secrets)
    labels = {'app.kubernetes.io/part-of':'file-platform','access-mysql':'true','component':'maintenance'}
    job_pod = copy.deepcopy(base)
    job_pod['containers'][0]['command']=['python','-m','file_platform.operations','migrate']
    job = resource('Job','file-platform-migrate-0007',api='batch/v1',spec={
        'backoffLimit':0,'activeDeadlineSeconds':300,
        'template':{'metadata':{'labels':labels},'spec':job_pod}})
    admin_spec=copy.deepcopy(base)
    admin_spec['activeDeadlineSeconds']=1800
    admin_spec['containers'][0]['command']=['python','-c','import time; time.sleep(1800)']
    admin=resource('Pod','file-platform-admin',spec=admin_spec)
    admin['metadata']['labels']=labels
    api_spec=copy.deepcopy(base)
    api_spec['restartPolicy']='Always'
    check=copy.deepcopy(base['containers'][0]);check['name']='check-schema'
    check['command']=['python','-m','file_platform.operations','check-schema']
    api_spec['initContainers']=[check]
    container=api_spec['containers'][0];container['name']='api'
    container['resources']={'requests':{'cpu':'250m','memory':'256Mi'},'limits':{'cpu':'1','memory':'512Mi'}}
    container['env']=[{'name':'MYSQL_USER','value':'fileapi'}, {'name':'REDIS_USERNAME','value':'fileapi'}]
    check['env']=[{'name':'MYSQL_USER','value':'fileapi'}]
    container['env'].extend(copy.deepcopy(maintenance_env))
    check['env'].extend(copy.deepcopy(maintenance_env))
    api_spec['volumes'][0]['secret']['secretName']='mysql-api-auth'
    api_spec['volumes'][0]['secret']['items']=[{'key':'password','path':'app-password'}]
    container['volumeMounts'].append({'name':'temporary','mountPath':'/tmp'})
    api_spec['volumes'].append({'name':'temporary','emptyDir':{'sizeLimit':'512Mi'}})
    container['resources']['requests']['ephemeral-storage']='128Mi'
    container['resources']['limits']['ephemeral-storage']='640Mi'
    container['envFrom'].append({'configMapRef':{'name':'obs-config'}})
    container['envFrom'].append({'configMapRef':{'name':'file-platform-jobs-config'}})
    container['ports']=[{'name':'http','containerPort':8000}]
    container['startupProbe']={'httpGet':{'path':'/livez','port':'http'},'periodSeconds':3,'failureThreshold':30}
    container['livenessProbe']={'httpGet':{'path':'/livez','port':'http'},'periodSeconds':10,'timeoutSeconds':2,'failureThreshold':3}
    container['readinessProbe']={'httpGet':{'path':'/readyz','port':'http'},'periodSeconds':10,'timeoutSeconds':8,'failureThreshold':3}
    for name,secret,keys in [('redis-auth','redis-api-auth',['password']),('obs-auth','obs-api-auth',['access-key-id','secret-access-key'])]:
        container['volumeMounts'].append({'name':name,'mountPath':'/run/'+name,'readOnly':True})
        api_spec['volumes'].append({'name':name,'secret':{'secretName':secret,'defaultMode':292,'items':[{'key':k,'path':k} for k in keys]}})
    api_labels={'app':'file-platform-api','app.kubernetes.io/part-of':'file-platform','component':'api','access-mysql':'true','access-redis':'true'}
    api_spec['topologySpreadConstraints']=[{
        'maxSkew':1,'minDomains':2,'topologyKey':'kubernetes.io/hostname',
        'whenUnsatisfiable':'DoNotSchedule','nodeAffinityPolicy':'Honor','nodeTaintsPolicy':'Honor',
        'labelSelector':{'matchLabels':{'app':'file-platform-api'}},
        'matchLabelKeys':['pod-template-hash']}]
    deployment=resource('Deployment','file-platform-api',api='apps/v1',spec={
        'replicas':2,'revisionHistoryLimit':3,'progressDeadlineSeconds':180,
        'strategy':{'type':'RollingUpdate','rollingUpdate':{'maxUnavailable':0,'maxSurge':1}},
        'selector':{'matchLabels':{'app':'file-platform-api'}},
        'template':{'metadata':{'labels':api_labels},'spec':api_spec}})
    service=resource('Service','file-platform-api',spec={'type':'ClusterIP','selector':{'app':'file-platform-api'},
                                                     'ports':[{'name':'http','port':8000,'targetPort':'http'}]})
    dns={'to':[{'namespaceSelector':{'matchLabels':{'kubernetes.io/metadata.name':'kube-system'}},'podSelector':{'matchLabels':{'k8s-app':'kube-dns'}}}],
         'ports':[{'protocol':'UDP','port':53},{'protocol':'TCP','port':53}]}
    mysql={'to':[{'podSelector':{'matchLabels':{'app':'mysql'}}}],'ports':[{'protocol':'TCP','port':3306}]}
    policies=[]
    for component in ('maintenance','api','cleaner'):
        egress=[dns,mysql]
        if component=='api':
            egress=egress+[{'to':[{'podSelector':{'matchLabels':{'app':'redis'}}}],'ports':[{'protocol':'TCP','port':6379}]},
                           {'to':[{'ipBlock':{'cidr':'0.0.0.0/0'}}],'ports':[{'protocol':'TCP','port':443}]}]
        if component=='cleaner':
            egress=egress+[{'to':[{'ipBlock':{'cidr':'0.0.0.0/0'}}],'ports':[{'protocol':'TCP','port':443}]}]
        policies.append(resource('NetworkPolicy','file-platform-'+component,api='networking.k8s.io/v1',spec={
            'podSelector':{'matchLabels':{'app.kubernetes.io/part-of':'file-platform','component':component}},
            'policyTypes':['Ingress','Egress'],'ingress':[],'egress':egress}))
    cleanup=copy.deepcopy(base)
    worker=cleanup['containers'][0]
    worker['name']='cleaner'
    worker['command']=['python','-m','file_platform.cleanup']
    worker['env']=[{'name':'MYSQL_USER','value':'filecleaner'}]
    worker['env'].extend(copy.deepcopy(maintenance_env))
    worker['envFrom'].append({'configMapRef':{'name':'obs-config'}})
    cleanup['volumes'][0]['secret']['secretName']='mysql-cleaner-auth'
    cleanup['volumes'][0]['secret']['items']=[{'key':'password','path':'app-password'}]
    worker['volumeMounts'].append({'name':'obs-auth','mountPath':'/run/obs-auth','readOnly':True})
    cleanup['volumes'].append({'name':'obs-auth','secret':{'secretName':'obs-cleaner-auth','defaultMode':292}})
    cleaner=resource('CronJob','file-platform-cleaner',api='batch/v1',spec={
        'schedule':'*/5 * * * *','concurrencyPolicy':'Forbid','startingDeadlineSeconds':180,
        'successfulJobsHistoryLimit':1,'failedJobsHistoryLimit':2,
        'jobTemplate':{'spec':{'backoffLimit':0,'activeDeadlineSeconds':240,
            'template':{'metadata':{'labels':{'app.kubernetes.io/part-of':'file-platform','component':'cleaner','access-mysql':'true'}},'spec':cleanup}}}})
    return {'00-config.json':[config,*policies],'10-migrate.json':[job],'20-admin.json':[admin],
            '30-api.json':[deployment,service],'40-cleaner.json':[cleaner]}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--image',required=True);parser.add_argument('--origin',required=True)
    parser.add_argument('--image-pull-secret',help='Name of one existing registry Secret (no credentials)')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    for name,items in render(args.image,args.origin,args.image_pull_secret).items():
        (args.output/name).write_text(json.dumps({'apiVersion':'v1','kind':'List','items':items},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
