"""Render the fixed first-activation Job. No create/apply or retry here.

An administrator must prepare the root-owned 0700 journal directory on the
selected node. Directory (not DirectoryOrCreate) prevents accidental new intent
storage after a missing mount. The parent must pin Job/Pod identities and retain
the maintenance boundary; rendering these objects does not authorize activation.
"""
import hashlib
import json
from pathlib import Path
import re

from file_platform.jobs import RESOURCE_FIELDS,resource_binding


def render(resources,*,operation_id,owner,server_uuid,image,node):
    if not isinstance(resources,dict) or set(resources)!=set(RESOURCE_FIELDS):
        raise ValueError('Exact resource binding required')
    binding=resource_binding(resources)
    namespace=resources['POD_NAMESPACE']
    if (namespace,resources['MYSQL_DATABASE'])!=('file-platform','file_platform'):
        if (not re.fullmatch(r'auth-check-[a-f0-9]{8}',namespace)
                or not re.fullmatch(r'test_[a-z0-9_]+',resources['MYSQL_DATABASE'])):
            raise ValueError('Unreviewed migration target')
    environment=resources['JOBS_ENVIRONMENT_ID']
    if (not re.fullmatch(r'[a-z0-9-]{1,64}',environment)
            or resources['MYSQL_HOST']!='mysql' or resources['MYSQL_PORT']!='3306'
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',operation_id)
            or not isinstance(owner,str) or not owner.strip() or len(owner)>128
            or not re.fullmatch(r'[a-f0-9-]{36}',server_uuid)
            or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?',node)
            or not re.fullmatch(r'swr\.cn-north-4\.myhuaweicloud\.com/file-platform/api@sha256:[a-f0-9]{64}',image)):
        raise ValueError('Invalid migration identity or unpinned image')
    config=dict(resources=resources,binding=binding,operation_id=operation_id,owner=owner,server_uuid=server_uuid)
    directory=Path(__file__).parent
    data={'config.json':json.dumps(config,sort_keys=True),
        'initial_job_child.py':(directory/'initial_job_child.py').read_text(encoding='utf-8'),
        'initial_job_channel.py':(directory/'initial_job_channel.py').read_text(encoding='utf-8')}
    digest=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    config_name='initial-migration-'+digest[:24]
    # Stable operation name; create, never apply/replace a previous Job.
    name='initial-migration-'+hashlib.sha256(operation_id.encode()).hexdigest()[:24]
    labels={'app':'file-platform-initial-migration','file-platform/operation':name.removeprefix('initial-migration-'),
        'app.kubernetes.io/part-of':'file-platform','component':'maintenance','access-mysql':'true'}
    job=dict(apiVersion='batch/v1',kind='Job',metadata=dict(name=name,namespace=namespace,labels=labels),
        spec=dict(backoffLimit=0,activeDeadlineSeconds=600,podReplacementPolicy='Failed',
            parallelism=1,completions=1,template=dict(metadata=dict(labels=labels),spec=dict(
                restartPolicy='Never',automountServiceAccountToken=False,
                nodeSelector={'kubernetes.io/hostname':node},imagePullSecrets=[dict(name='swr-pull')],
                securityContext=dict(runAsUser=0,runAsGroup=0,seccompProfile=dict(type='RuntimeDefault')),
                containers=[dict(name='migration',image=image,imagePullPolicy='IfNotPresent',
                    command=['python','-u','/migration/initial_job_child.py'],stdin=True,stdinOnce=True,
                    env=[dict(name=key,valueFrom=dict(fieldRef=dict(fieldPath=field))) for key,field in
                        (('POD_UID','metadata.uid'),('POD_NAMESPACE','metadata.namespace'))],
                    securityContext=dict(allowPrivilegeEscalation=False,readOnlyRootFilesystem=True,
                        capabilities=dict(drop=['ALL'])),
                    resources=dict(requests=dict(cpu='100m',memory='128Mi'),limits=dict(cpu='500m',memory='256Mi')),
                    volumeMounts=[dict(name='source',mountPath='/migration',readOnly=True),
                        dict(name='credential',mountPath='/migration-auth',readOnly=True),
                        dict(name='journal',mountPath='/journal')])],
                volumes=[dict(name='source',configMap=dict(name=config_name,defaultMode=0o444)),
                    dict(name='credential',secret=dict(secretName='mysql-migration-auth',defaultMode=0o400,
                        items=[dict(key='password',path='password')])),
                    dict(name='journal',hostPath=dict(path='/var/lib/file-platform-maintenance/initial/'+environment,
                        type='Directory'))]))))
    return dict(config_map=dict(apiVersion='v1',kind='ConfigMap',metadata=dict(name=config_name,namespace=namespace),
        immutable=True,data=data),job=job,source_sha256=digest)
