"""Prepare root-private first-maintenance configuration and run audit only.

Never provisions database users, opens a port forward, stops business, installs
the backup scheduler, or activates maintenance. Existing configuration refuses
overwrite, including after an interrupted preparation.
"""
import base64
import json
import os
from pathlib import Path
import ssl
import subprocess
import uuid

from file_platform.jobs import RESOURCE_FIELDS,resource_binding
from file_platform.maintenance_activation import _save
from ops.deploy.initial_activation_cli import validate_config,private_directory,run
from ops.deploy.scheduled_backup import private_file,BACKUP_BUCKET


def prepare(*,inventory,known_hosts,certificate,image,source_directory):
    if os.geteuid()!=0:raise ValueError('Control-node root required')
    directory=Path('/etc/file-platform-maintenance')
    if directory.exists():raise ValueError('Existing maintenance configuration requires reconciliation')
    source=Path(source_directory).resolve()
    private_directory(source)
    host_keys=Path(known_hosts).read_bytes()
    if not host_keys:raise ValueError('Pinned SSH host keys required')
    ssl.create_default_context(cadata=certificate)
    backup_credentials='/etc/file-platform-backup/obs.json'
    private_file(backup_credentials)
    context=subprocess.check_output(['kubectl','config','current-context'],text=True,timeout=10).strip()
    def kube(*args):
        completed=subprocess.run(['kubectl','--context',context,'--request-timeout=10s',*args,'-o','json'],
            capture_output=True,check=True,timeout=20)
        return json.loads(completed.stdout)
    values={}
    for name in ('file-platform-api-config','file-platform-jobs-config','obs-config'):
        values.update(kube('get','configmap',name,'-n','file-platform')['data'])
    resources={key:values[key] for key in RESOURCE_FIELDS}
    binding=resource_binding(resources)
    if binding!=values['JOBS_ENVIRONMENT_BINDING']:raise ValueError('Existing resource binding mismatch')
    release=json.loads(Path('/root/backups/mysql/identity/last-success.json').read_bytes())['release']
    # Inspect only the reviewed business identity. It is used for GET/hash probes.
    obs=kube('get','secret','obs-api-auth','-n','file-platform')['data']
    business=dict(ak=base64.b64decode(obs['access-key-id'],validate=True).decode(),
        sk=base64.b64decode(obs['secret-access-key'],validate=True).decode())
    if not all(business.values()):raise ValueError('Business OBS read credential missing')
    config=dict(resources=resources,binding=binding,operation_id='initial-m4-'+uuid.uuid4().hex,
        context=context,namespace_uid=kube('get','namespace','file-platform')['metadata']['uid'],
        cluster_uid=kube('get','namespace','kube-system')['metadata']['uid'],inventory=inventory,
        known_hosts=str(directory/'known_hosts'),backup_directory=str(directory/'backups'),release=release,
        backup_bucket=BACKUP_BUCKET,business_credentials=str(directory/'business-obs.json'),
        backup_credentials=backup_credentials,journal_directory=str(directory/'journal'),
        mysql=dict(host='127.0.0.1',port=13306,database='file_platform',user='filemigrate',
            password_file=str(directory/'migration-password')),
        migration_job=dict(image=image,node='node-02'))
    validate_config(config)
    directory.mkdir(mode=0o700)
    private_directory(directory)
    _save(directory/'preparation.json',dict(status='PREPARING_AUDIT_ONLY',source_directory=str(source),
        operation_id=config['operation_id'],migration_executed=False))
    for name in ('backups','journal'):(directory/name).mkdir(mode=0o700)
    def write(path,data):
        descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(data);stream.flush();os.fsync(stream.fileno())
    write(directory/'known_hosts',host_keys)
    write(directory/'entry-ca.pem',certificate.encode())
    _save(directory/'business-obs.json',business)
    _save(directory/'initial.json',config)
    result=run('audit','codex-audit')
    _save(directory/'preparation-result.json',dict(status='AUDIT_READY_ONLY',audit=result,
        source_directory=str(source),migration_credentials_installed=False,backup_program_installed=False))
    return dict(status='AUDIT_READY_ONLY',audit=result,source_directory=str(source),
        migration_credentials_installed=False,backup_program_installed=False,activation_executed=False)
