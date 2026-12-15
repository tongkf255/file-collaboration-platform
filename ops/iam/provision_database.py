"""Control-node component credentials. Run during reviewed frozen maintenance.

Secrets go directly to Kubernetes. No passwords or SQL are printed or written.
An existing DB identity without its managed Secret is an error, never reset.
The caller must keep old writers isolated and hold maintenance ownership. This
low-level installer does not establish that ownership or verify excess grants.
Run as python -m ops.iam.provision_database from the protected source root.
"""
import argparse
import base64
import json
import re
import secrets
import subprocess

API_GRANTS = {
    'alembic_version': 'SELECT', 'permissions': 'SELECT', 'roles': 'SELECT', 'role_permissions': 'SELECT',
    # MySQL 8.4 locking reads require UPDATE/DELETE/LOCK TABLES as well as SELECT.
    # A single-column UPDATE grant enables the mutex without broad scope edits.
    'authorization_scopes': 'SELECT,INSERT,UPDATE(id)', 'users': 'SELECT,INSERT,UPDATE',
    'teams': 'SELECT,INSERT,UPDATE', 'memberships': 'SELECT,INSERT,UPDATE',
    'sessions': 'SELECT,INSERT,UPDATE', 'spaces': 'SELECT,INSERT,UPDATE',
    'role_bindings': 'SELECT,INSERT,UPDATE,DELETE', 'audit_events': 'SELECT,INSERT',
    'space_quotas': 'SELECT,INSERT,UPDATE', 'files': 'SELECT,INSERT,UPDATE',
    'upload_sessions': 'SELECT,INSERT,UPDATE', 'quota_reservations': 'SELECT,INSERT,UPDATE',
    'object_records': 'SELECT,INSERT,UPDATE', 'file_versions': 'SELECT,INSERT',
    'download_leases': 'SELECT,INSERT,UPDATE,DELETE',
    'job_environments': 'SELECT', 'image_jobs': 'SELECT,INSERT,UPDATE',
    'job_attempts': 'SELECT,UPDATE', 'job_outbox': 'SELECT,INSERT,UPDATE',
}
CLEANER_GRANTS = {
    'alembic_version': 'SELECT', 'authorization_scopes': 'SELECT,UPDATE(id)', 'spaces': 'SELECT',
    'files': 'SELECT,UPDATE', 'download_leases': 'SELECT', 'file_versions': 'SELECT', 'space_quotas': 'SELECT,UPDATE',
    'upload_sessions': 'SELECT,UPDATE', 'quota_reservations': 'SELECT,UPDATE',
    'object_records': 'SELECT,INSERT,UPDATE', 'cleanup_events': 'SELECT,INSERT',
    'cleanup_cursors': 'SELECT,INSERT,UPDATE',
    'image_jobs': 'SELECT,UPDATE', 'job_attempts': 'SELECT,UPDATE', 'audit_events':'INSERT',
}

WORKER_GRANTS = {
    'alembic_version':'SELECT', 'authorization_scopes':'SELECT,UPDATE(id)',
    'users':'SELECT', 'teams':'SELECT', 'memberships':'SELECT', 'spaces':'SELECT',
    'roles':'SELECT', 'permissions':'SELECT', 'role_permissions':'SELECT', 'role_bindings':'SELECT',
    'job_environments':'SELECT', 'image_jobs':'SELECT,UPDATE',
    'job_attempts':'SELECT,INSERT,UPDATE', 'job_outbox':'SELECT,INSERT,UPDATE',
    'worker_heartbeats':'SELECT,INSERT,UPDATE', 'space_quotas':'SELECT,UPDATE',
    'object_records':'SELECT,INSERT,UPDATE', 'files':'SELECT,INSERT,UPDATE',
    'file_versions':'SELECT,INSERT', 'audit_events':'INSERT',
}
DISPATCHER_GRANTS = {
    **{name:privileges for name,privileges in WORKER_GRANTS.items()
       if name not in ('files','file_versions','object_records','worker_heartbeats','job_attempts')},
    'files':'SELECT', 'file_versions':'SELECT', 'object_records':'SELECT,UPDATE',
    'worker_heartbeats':'SELECT', 'job_attempts':'SELECT,UPDATE',
}

# Business identities may register and finish executions but cannot reopen an
# environment, take maintenance ownership, or erase reconciliation evidence.
MAINTENANCE_BUSINESS_GRANTS = {
    'environment_controls': 'SELECT',
    'environment_executions': 'SELECT,INSERT,UPDATE(status)',
}
for _grants in (API_GRANTS, CLEANER_GRANTS, WORKER_GRANTS, DISPATCHER_GRANTS):
    _grants.update(MAINTENANCE_BUSINESS_GRANTS)

MAINTENANCE_OPERATOR_GRANTS = {
    'alembic_version': 'SELECT', 'job_environments': 'SELECT',
    'image_jobs': 'SELECT(environment_id,task_schema_version)',
    'environment_controls': 'SELECT,INSERT,UPDATE',
    'maintenance_runs': 'SELECT,INSERT,UPDATE',
    'environment_executions': 'SELECT,UPDATE(status,evidence_ref)',
    'maintenance_steps': 'SELECT,INSERT,UPDATE(status,evidence_ref)',
}


def run(args, data=None):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    if result.returncode:
        raise RuntimeError('Credential provisioning command failed; inspect current state before retry')
    return result.stdout


def provision(namespace='file-platform', database='file_platform', pod='mysql-0', *,
              context, cluster_uid, namespace_uid, expected_server_uuid=None, check_authority=None):
    from ops.deploy.cluster_target import verify_target
    if namespace != 'file-platform' and not re.fullmatch(r'auth-check-[a-f0-9]{8}', namespace):
        raise ValueError('Unexpected namespace')
    if database != 'file_platform' and not database.startswith('test_'):
        raise ValueError('Unexpected database')
    if not database.replace('_', '').isalnum(): raise ValueError('Invalid database')
    if check_authority is not None and not callable(check_authority):
        raise ValueError('Invalid installation authority callback')
    if expected_server_uuid is not None and (not isinstance(expected_server_uuid,str) or not re.fullmatch(r'[a-f0-9-]{36}',expected_server_uuid)):
        raise ValueError('Invalid expected database identity')
    if check_authority is not None: check_authority()
    verify_target(context=context, namespace=namespace, cluster_uid=cluster_uid, namespace_uid=namespace_uid)
    def kube(*args, data=None):
        if check_authority is not None: check_authority()
        result=run(['kubectl', '--context', context, '-n', namespace, *args], data)
        if check_authority is not None: check_authority()
        return result
    def sql(query):
        return kube('exec','-i',pod,'--','sh','-ec',
            'MYSQL_PWD="$(cat /run/mysql-auth/root-password)" exec mysql --protocol=SOCKET -u root -N', data=query.encode()).decode().strip()
    if expected_server_uuid is not None and sql('SELECT @@server_uuid;') != expected_server_uuid:
        raise RuntimeError('Installer database differs from maintenance control database')
    if sql(f"SELECT version_num FROM `{database}`.alembic_version;") != '0007_maintenance':
        raise RuntimeError('M4 grants require verified schema 0007 before any identity changes')
    names = "'environment_controls','maintenance_runs','environment_executions','maintenance_steps'"
    if sql(f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{database}' AND table_name IN ({names});") != '4':
        raise RuntimeError('Maintenance tables are incomplete; refusing identity changes')
    for username, secret_name, grants in [('fileapi','mysql-api-auth',API_GRANTS), ('filecleaner','mysql-cleaner-auth',CLEANER_GRANTS),
        ('fileworker','mysql-worker-auth',WORKER_GRANTS), ('filedispatcher','mysql-dispatcher-auth',DISPATCHER_GRANTS),
        ('filemaintenance','mysql-maintenance-auth',MAINTENANCE_OPERATOR_GRANTS)]:
        payload=kube('get','secret',secret_name,'--ignore-not-found','-o','json')
        exists=sql("SELECT COUNT(*) FROM mysql.user WHERE User='"+username+"' AND Host='%';") == '1'
        if not payload.strip() and exists:
            raise RuntimeError('Existing DB identity lacks its managed Secret; refusing password reset')
        if payload.strip():
            password=base64.b64decode(json.loads(payload)['data']['password']).decode()
        else:
            password=secrets.token_hex(32)
            # Secret first allows a safe replay if CREATE USER is interrupted.
            secret={'apiVersion':'v1','kind':'Secret','metadata':{'name':secret_name,'namespace':namespace,
                'labels':{'app.kubernetes.io/part-of':'file-platform'}},'type':'Opaque','stringData':{'password':password}}
            kube('apply','-f','-',data=json.dumps(secret).encode())
        if not password.isalnum(): raise RuntimeError('Unexpected managed credential encoding')
        if not exists: sql("CREATE USER '"+username+"'@'%' IDENTIFIED BY '"+password+"';")
        for table, privilege in grants.items():
            sql(f"GRANT {privilege} ON `{database}`.`{table}` TO '{username}'@'%';")
        print(username+': scoped grants installed; credentials not displayed',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--namespace',default='file-platform')
    parser.add_argument('--database',default='file_platform')
    parser.add_argument('--pod',default='mysql-0')
    parser.add_argument('--context',required=True)
    parser.add_argument('--cluster-uid',required=True)
    parser.add_argument('--namespace-uid',required=True)
    args=parser.parse_args();provision(args.namespace,args.database,args.pod,
        context=args.context,cluster_uid=args.cluster_uid,namespace_uid=args.namespace_uid)
