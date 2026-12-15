"""Control-node isolated restore of the latest OBS backup. Never restore production."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid
from datetime import datetime, timezone

from backup import read_credentials, maintenance_lock, REQUIRED_TABLES, validate_restore, atomic_json
from obs import ObsClient

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source-stable', action='store_true', required=True,
                    help='Confirm business writes were stopped before the fresh backup and remain stopped through verification')
parser.parse_args()
os.umask(0o077)
namespace = 'backup-restore-' + uuid.uuid4().hex[:8]
state_path = Path('/root/backups/mysql/identity/last-success.json')
record = json.loads(state_path.read_text())
if record.get('status') != 'READY' or record.get('schema_revision') not in REQUIRED_TABLES:
    raise RuntimeError('Backup is not READY or has an unreviewed schema')

def kube(*args, data=None):
    return subprocess.check_output(['kubectl', *args], input=data, timeout=180)

def apply(obj):
    kube('apply', '-f', '-', data=json.dumps(obj).encode())

def sql(pod, ns, query):
    command = 'MYSQL_PWD="$(cat /run/mysql-auth/root-password)" exec mysql --protocol=SOCKET -u root --batch --skip-column-names file_platform'
    return kube('exec', '-i', '-n', ns, pod, '--', 'sh', '-ec', command, data=query.encode()).decode().strip()

def snapshot(pod, ns):
    tables = sorted(sql(pod, ns, 'SHOW TABLES;').splitlines())
    if not tables or not all(t.isascii() and t.replace('_', '').isalnum() for t in tables):
        raise RuntimeError('Unexpected table name or empty schema')
    checks = sql(pod, ns, 'CHECKSUM TABLE ' + ','.join('`' + t + '`' for t in tables) + ';')
    checksums = {}
    for line in checks.splitlines():
        table, value = line.split('\t')
        checksums[table.removeprefix('file_platform.')] = value
    counts = {table: int(sql(pod, ns, 'SELECT COUNT(*) FROM `' + table + '`;')) for table in tables}
    return {'revision': sql(pod, ns, 'SELECT version_num FROM alembic_version;'),
            'tables': set(tables), 'counts': counts, 'checksums': checksums,
            'active_users': int(sql(pod, ns, "SELECT COUNT(*) FROM users WHERE status='ACTIVE';")),
            'user_columns': {line.split('\t')[0] for line in sql(pod, ns, 'SHOW COLUMNS FROM users;').splitlines()},
            'team_columns': {line.split('\t')[0] for line in sql(pod, ns, 'SHOW COLUMNS FROM teams;').splitlines()}}

credentials = read_credentials('/etc/file-platform-backup/obs.json')
client = ObsClient(access_key_id=credentials['ak'], secret_access_key=credentials['sk'],
                   server='https://obs.cn-north-4.myhuaweicloud.com',
                   ssl_verify='/etc/ssl/certs/ca-certificates.crt', timeout=30, max_retry_count=1)
client.context.check_hostname = True
del credentials
try:
    response = client.getObject(record['bucket'], record['object_prefix'] + '/database.sql.gz')
    assert response.status == 200, 'Backup download failed'
    try:
        payload = response.body.response.read()
    finally:
        response.body.response.close()
    assert hashlib.sha256(payload).hexdigest() == record['sha256'], 'Backup checksum mismatch'
finally:
    client.close()

with maintenance_lock():
    try:
        kube('create', 'namespace', namespace)
        secret = json.loads(kube('get', 'secret/mysql-auth', '-n', 'file-platform', '-o', 'json'))
        apply({'apiVersion':'v1','kind':'Secret','metadata':{'name':'mysql-auth','namespace':namespace},
               'data':{'root-password':secret['data']['root-password']}})
        apply({'apiVersion':'networking.k8s.io/v1','kind':'NetworkPolicy',
               'metadata':{'name':'isolated','namespace':namespace},
               'spec':{'podSelector':{},'policyTypes':['Ingress','Egress'],'ingress':[],'egress':[]}})
        source = json.loads(kube('get','pod/mysql-0','-n','file-platform','-o','json'))
        probe = 'test "$(MYSQL_PWD="$(cat /run/mysql-auth/root-password)" mysql --protocol=SOCKET -u root -Nse "SELECT @@skip_networking")" = "0"'
        spec = {'restartPolicy':'Never','automountServiceAccountToken':False,
                'nodeSelector':{'kubernetes.io/hostname':'node-02'},
                'containers':[{'name':'mysql','image':source['spec']['containers'][0]['image'],
                    'imagePullPolicy':'IfNotPresent',
                    'args':['--innodb-buffer-pool-size=128M','--max-connections=20','--skip-log-bin','--event-scheduler=OFF'],
                    'env':[{'name':'MYSQL_ROOT_PASSWORD_FILE','value':'/run/mysql-auth/root-password'}],
                    'resources':{'requests':{'cpu':'250m','memory':'512Mi'},'limits':{'cpu':'1','memory':'1Gi'}},
                    'readinessProbe':{'exec':{'command':['sh','-ec',probe]},'periodSeconds':3,'timeoutSeconds':5},
                    'volumeMounts':[{'name':'data','mountPath':'/var/lib/mysql'},
                                    {'name':'auth','mountPath':'/run/mysql-auth','readOnly':True}]}],
                'volumes':[{'name':'data','emptyDir':{'sizeLimit':'2Gi'}},
                           {'name':'auth','secret':{'secretName':'mysql-auth'}}]}
        apply({'apiVersion':'v1','kind':'Pod','metadata':{'name':'mysql-restore','namespace':namespace},'spec':spec})
        kube('wait','--for=condition=Ready','pod/mysql-restore','-n',namespace,'--timeout=150s')
        kube('exec','-i','-n',namespace,'mysql-restore','--','sh','-ec',
             'MYSQL_PWD="$(cat /run/mysql-auth/root-password)" exec mysql --protocol=SOCKET -u root',
             data=gzip.decompress(payload))
        restored = snapshot('mysql-restore', namespace)
        original = snapshot('mysql-0', 'file-platform')
        validate_restore(record, restored, original)
        # The advisory lock excludes migrations, not normal application writes.
        # Compare a second observation to reject visible source changes during the drill.
        validate_restore(record, original, snapshot('mysql-0', 'file-platform'))
        result = {'status':'RESTORE_VERIFIED','checked_at':datetime.now(timezone.utc).isoformat(),
                  'backup_prefix':record['object_prefix'],'sha256':record['sha256'],
                  'schema_revision':record['schema_revision'],
                  'tables_checked':len(restored['tables']),
                  'active_users':restored['active_users'],'role_bindings':restored['counts']['role_bindings'],
                  'table_counts':restored['counts'], 'source_stable_confirmed':True,
                  'source_untouched':True,'source_table_checksums_match':True}
    finally:
        kube('delete','namespace',namespace,'--ignore-not-found','--wait=true','--timeout=120s')

# Publish only after cleanup and the context's final lock-ownership check succeed.
atomic_json(state_path.parent / 'restore-verification.json', result)
print(json.dumps(result), flush=True)
