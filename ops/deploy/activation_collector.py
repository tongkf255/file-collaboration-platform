"""Read-only first activation for a deliberately restricted M3 history.

Run on the control node: prepare() proves isolation, then an external authorized
backup runs, then __call__ rereads isolation and OBS. The activation adapter
binds its live schema-lock connection before verification inside the DDL scope.
No report/boolean inputs.
No retries, environment writes or automatic backup/scale/suspend operations.

Semantic reconciliation does NOT claim remote requests have terminated. M2
allocates a UUID attempt/key before PUT (m2.upload_content); object_key is UNIQUE,
content length and SHA256 are fixed and checked before PUT. Recovery completes
only after full read/hash verification, without a second PUT. Worker attempts
also get fresh keys (jobs.claim) and publish only after readback (job_worker).
Thus with ONLY LIVE objects, COMPLETED uploads, SUCCEEDED attempts, no cleanup
history and exact OBS bytes, a late same-key/same-payload PUT changes no business
content. Any failed/abandoned/deleted/quarantined history blocks this narrow path.
This proof is specific to the additive 0006 -> 0007 coordination migration.
"""
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

from file_platform.jobs import resource_binding
from ops.deploy.check import strict_client
from ops.deploy.activation import validate_isolation, verify_backup
from ops.deploy.maintenance_health import OBS_PROBE, _json_bytes


# Count all other foreground sessions, including privileged/unexpected writers.
# Never infer that an expired lease is safe. GARBAGE and terminal attempts are
# included because earlier M3 recovery may have hidden an ambiguous PUT outcome.
# The zero sentinel permits no exemption. The binder accepts integers only.
MIGRATION_SESSION_SQL = """SELECT ID FROM information_schema.processlist
 WHERE ID = __MIGRATION_ID__
 AND ID = IS_USED_LOCK('file-platform-schema-bootstrap')
 AND USER NOT IN ('fileapp','fileapi','fileworker','filedispatcher','filecleaner',
                  'system user','event_scheduler')"""
DATABASE_SQL = """SELECT JSON_OBJECT(
'server_uuid', @@server_uuid,
'migration_connection_valid', CAST((__MIGRATION_ID__ = 0 OR EXISTS (__MIGRATION_SESSION__)) AS UNSIGNED),
'schema_revision', (SELECT version_num FROM alembic_version),
'sessions', (SELECT COUNT(*) FROM information_schema.processlist
 WHERE ID <> CONNECTION_ID() AND USER NOT IN ('system user','event_scheduler')
 AND ID NOT IN (__MIGRATION_SESSION__)),
'transactions', (SELECT COUNT(*) FROM information_schema.innodb_trx
 WHERE trx_mysql_thread_id <> CONNECTION_ID()
 AND trx_mysql_thread_id NOT IN (__MIGRATION_SESSION__)),
'uploads', (SELECT COUNT(*) FROM upload_sessions WHERE state <> 'COMPLETED'),
'objects', (SELECT COUNT(*) FROM object_records WHERE state <> 'LIVE'),
'running_jobs', (SELECT COUNT(*) FROM image_jobs WHERE state='RUNNING'),
'uncertain_attempts', (SELECT COUNT(*) FROM job_attempts WHERE state <> 'SUCCEEDED'),
'downloads', (SELECT COUNT(*) FROM download_leases WHERE expires_at > UTC_TIMESTAMP()),
'cleanup_history', (SELECT COUNT(*) FROM cleanup_events),
'environments', (SELECT JSON_ARRAYAGG(JSON_OBJECT('id',id,'binding',binding,'recovery_mode',recovery_mode)) FROM job_environments),
'live_objects', (SELECT JSON_ARRAYAGG(JSON_OBJECT('key',object_key,'bytes',size,'sha256',sha256)) FROM object_records));"""

# Share the reviewed root-owned credential loading / TLS / no-retry client.
LIVE_PROBE = OBS_PROBE[:OBS_PROBE.index('def read(')] + r'''
try:
    results = []
    for obj in request['objects']:
        response = client.getObject(request['bucket'], obj['key'])
        if response.status != 200: raise RuntimeError('OBS live object read failed')
        stream = response.body.response
        digest, size = hashlib.sha256(), 0
        try:
            while True:
                chunk = stream.read(min(1048576, obj['bytes'] + 1 - size))
                if not chunk: break
                size += len(chunk)
                if size > obj['bytes']: raise RuntimeError('OBS object oversized')
                digest.update(chunk)
        finally: stream.close()
        if size != obj['bytes'] or digest.hexdigest() != obj['sha256']:
            raise RuntimeError('OBS live object mismatch')
        results.append(obj)
    print(json.dumps(results))
finally: client.close()
'''

# Capture raw runtime observations rather than claiming every process is known.
# /proc cmdline content is never returned: only matching PIDs and cgroup data.
NODE_PROBE = r'''
import json, os, pathlib, subprocess, sys
collector_pid, collector_start, collector_boot = json.loads(sys.argv[1])
boot_id = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if collector_boot is not None and collector_boot != boot_id:
    raise RuntimeError('Collector must run on the inventory control node')
def run(args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=8).stdout
processes = []
for item in pathlib.Path('/proc').iterdir():
    if not item.name.isdigit() or int(item.name) == os.getpid(): continue
    try:
        # Only the initiating collector on the control node is exempt, and
        # starttime must match so PID reuse cannot hide another process.
        start = (item / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        if int(item.name) == collector_pid and start == collector_start: continue
        cmd = (item / 'cmdline').read_bytes()
        group = (item / 'cgroup').read_text()
    except FileNotFoundError: continue
    if any(token in cmd for token in (b'file_platform', b'celery', b'/opt/file-platform/backup',
            b'/opt/file-platform-backup/', b'/ops/backup/')):
        processes.append(dict(pid=int(item.name), cgroup=group))
print(json.dumps(dict(boot_id=boot_id,
    containers=json.loads(run(['crictl','ps','-o','json'])), processes=processes)))
'''


def writer_processes(node, namespace):
    """Keep host/unknown writers; only isolated runs may exclude formal containers.

    Full container IDs must match a cgroup path component from the node's live
    runtime inventory. A namespace label or PID alone is not an exemption.
    """
    if namespace == 'file-platform':
        return node['processes']
    formal = {x['id'] for x in node['containers']['containers']
        if re.fullmatch(r'[a-f0-9]{64}', x.get('id', ''))
        and x.get('labels', {}).get('io.kubernetes.pod.namespace') == 'file-platform'}
    def belongs_to_formal(process):
        groups = process['cgroup'].splitlines()
        if not groups:
            return False
        for group in groups:
            parts = group.split(':', 2)
            if len(parts) != 3:
                return False
            ids = {match.group(1) for part in parts[2].split('/')
                if (match := re.fullmatch(r'(?:cri-containerd-)?([a-f0-9]{64})(?:\.scope)?', part))}
            if len(ids) != 1 or not ids <= formal:
                return False
        return True
    return [p for p in node['processes'] if not belongs_to_formal(p)]


class ActivationCollector:
    def __init__(self, resource_config, operation_id, *, context, namespace_uid, inventory, known_hosts,
                 cluster_namespace_uid=None, backup_directory=None, release=None, backup_bucket=None,
                 business_credentials=None, backup_credentials=None):
        self.resources = dict(resource_config)
        self.binding = resource_binding(self.resources)
        self.namespace = self.resources['POD_NAMESPACE']
        if not re.fullmatch(r'file-platform|auth-check-[a-f0-9]{8}', self.namespace):
            raise ValueError('Unexpected namespace')
        if not re.fullmatch(r'[A-Za-z0-9_]+', self.resources['MYSQL_DATABASE']):
            raise ValueError('Unexpected database')
        if (set(inventory) != {'control', 'compute01', 'compute02'}
                or len(set(inventory.values())) != 3
                or not all(isinstance(v, str) and v for v in inventory.values())):
            raise ValueError('Inventory requires three distinct hosts')
        if not context or not namespace_uid or not operation_id:
            raise ValueError('Explicit context, namespace identity and operation required')
        self.context, self.namespace_uid, self.operation_id = context, namespace_uid, operation_id
        self.inventory, self.known_hosts = dict(inventory), Path(known_hosts)
        self.deadline = 0
        self.cluster_uid = cluster_namespace_uid
        self.backup_directory, self.release, self.backup_bucket = backup_directory, release, backup_bucket
        self.business_credentials, self.backup_credentials = business_credentials, backup_credentials
        self._prepared = None
        self._migration_connection_id = None
        self._migration_job = None

    def bind_migration_job(self, rendered, pod_name):
        """Pin a freshly created reviewed Job after prepare, before attaching stdin."""
        from ops.deploy.initial_job_identity import MigrationJobIdentity
        if self._prepared is None or self._migration_job is not None:
            raise ValueError('Prepare first and bind exactly one migration Job')
        config=json.loads(rendered['config_map']['data']['config.json'])
        if (config['resources']!=self.resources or config['operation_id']!=self.operation_id
                or config['binding']!=self.binding or config['server_uuid']!=self._prepared['database']):
            raise ValueError('Migration Job does not match prepared environment')
        self.deadline=time.monotonic()+60
        job=self._kube('get','job',rendered['job']['metadata']['name'],'-n',self.namespace)
        pod=self._kube('get','pod',pod_name,'-n',self.namespace)
        cm=self._kube('get','configmap',rendered['config_map']['metadata']['name'],'-n',self.namespace)
        self._migration_job=MigrationJobIdentity(rendered,job,pod,cm)
        return dict(job_uid=self._migration_job.job_uid,pod_uid=self._migration_job.pod_uid)

    def bind_migration_connection(self, connection_id):
        """Bind once, after prepare, to the live DDL connection holding schema lock.

        Every subsequent collection rechecks its lock and non-business identity.
        This does not verify schema structure; activate_initial must do that.
        """
        if type(connection_id) is not int or connection_id <= 0:
            raise ValueError('Migration connection must be a positive integer')
        if self._prepared is None:
            raise ValueError('Prepare before binding the migration connection')
        if self._migration_connection_id is not None:
            raise ValueError('Migration connection is already bound')
        self._migration_connection_id = connection_id

    def _database_sql(self):
        return DATABASE_SQL.replace('__MIGRATION_SESSION__', MIGRATION_SESSION_SQL).replace(
            '__MIGRATION_ID__', str(self._migration_connection_id or 0))

    def __call__(self):
        if self._prepared is None:
            raise RuntimeError('Call prepare before backup; external request semantics require live verification')
        report = self.collect()
        snapshot = self._isolation(report)
        if self._identity(snapshot) != self._prepared:
            raise ValueError('Isolation identity changed after preparation')
        self._objects(report['database'])
        raw = (Path(self.backup_directory) / 'manifest.json').read_bytes()
        if len(raw) > 65536:
            raise ValueError('Backup manifest oversized')
        manifest = json.loads(raw)
        if (manifest.get('source_server_uuid') != report['database']['server_uuid']
                or manifest['bucket'] != self.backup_bucket or self.backup_bucket == self.resources['OBS_BUCKET']
                or type(manifest['bytes']) is not int or not 0 < manifest['bytes'] <= 1024**3
                or not re.fullmatch(r'mysql/\d{4}/\d{2}/\d{2}/\d{8}T\d{6}Z-[a-f0-9]{32}', manifest['object_prefix'])
                or not re.fullmatch(r'[a-f0-9]{64}', manifest['sha256'])):
            raise ValueError('Backup identity mismatch')
        remote_manifest = dict(manifest)
        remote_manifest.pop('completed_epoch', None)
        request = self._obs_request(self.backup_credentials, self.backup_bucket)
        request.update(prefix=manifest['object_prefix'], bytes=manifest['bytes'], sha256=manifest['sha256'],
            manifest_sha256=hashlib.sha256(_json_bytes(remote_manifest)).hexdigest())
        readback = self._probe(OBS_PROBE, request)
        if readback != {k: request[k] for k in ('bytes','sha256','manifest_sha256')}:
            raise ValueError('OBS backup readback mismatch')
        snapshot['remote_backup'] = dict(manifest, verified_at=datetime.now(timezone.utc).isoformat())
        snapshot['captured_at'] = datetime.now(timezone.utc).isoformat()
        verify_backup(self.backup_directory, self.release, self.resources, snapshot, backup_bucket=self.backup_bucket)
        self._remaining()
        validate_isolation(snapshot, self.resources, self.operation_id)
        return snapshot

    def prepare(self):
        """Read isolation before backup. Restarting this object requires a new backup."""
        if self._prepared is not None:
            raise ValueError('Already prepared; do not reset the quiescence boundary')
        if not all((self.cluster_uid, self.backup_directory, self.release, self.backup_bucket,
                    self.business_credentials, self.backup_credentials)):
            raise ValueError('Explicit cluster and backup/OBS identities required')
        report = self.collect()
        self.quiesced_at = report['captured_at']
        snapshot = self._isolation(report)
        self._objects(report['database'])
        self._remaining()
        server_uuid = report['database'].get('server_uuid')
        if not isinstance(server_uuid, str) or not server_uuid:
            raise ValueError('Observed database server identity required')
        self._prepared = self._identity(snapshot)
        return dict(quiesced_at=self.quiesced_at, binding=self.binding, server_uuid=server_uuid)

    def _obs_request(self, credentials, bucket):
        if self.resources['OBS_ENDPOINT'] != 'https://obs.cn-north-4.myhuaweicloud.com':
            raise ValueError('Unreviewed OBS endpoint')
        return dict(credentials=str(Path(credentials).absolute()), bucket=bucket,
            endpoint=self.resources['OBS_ENDPOINT'], timeout=min(10, self._remaining()))

    def _probe(self, source, request):
        response = subprocess.run(['/opt/file-platform/obs-tools/bin/python', '-c', source],
            input=json.dumps(request), shell=False, capture_output=True, text=True,
            timeout=self._remaining(), check=False)
        if response.returncode or len(response.stdout) > 4 * 1024 * 1024:
            raise RuntimeError('OBS read-only probe failed')
        return json.loads(response.stdout)

    def _objects(self, database):
        objects = database['live_objects'] or []
        if not isinstance(objects, list) or len(objects) > 1000:
            raise ValueError('Too many objects for bounded first activation')
        for obj in objects:
            if (not obj['key'].startswith(('m2/objects/', 'm3/'))
                    or type(obj['bytes']) is not int or not 0 <= obj['bytes'] <= 100 * 1024**2
                    or not re.fullmatch(r'[a-f0-9]{64}', obj['sha256'] or '')):
                raise ValueError('Unverifiable immutable object')
        request = self._obs_request(self.business_credentials, self.resources['OBS_BUCKET'])
        request['objects'] = objects
        if self._probe(LIVE_PROBE, request) != objects:
            raise ValueError('OBS immutable object readback mismatch')

    @staticmethod
    def _identity(snapshot):
        return dict(namespace=snapshot['namespace_uid'], database=snapshot['database_server_uuid'],
            workloads={k:v['uid'] for k,v in snapshot['workloads'].items()},
            cleaner=snapshot['cleaner']['uid'], nodes={k:v['boot_id'] for k,v in snapshot['nodes'].items()})

    def _isolation(self, report):
        if report['cluster_namespace_uid'] != self.cluster_uid:
            raise ValueError('Cluster identity mismatch')
        db = report['database']
        allowed_revisions = {'0006_image_jobs'}
        if self._migration_connection_id is not None:
            allowed_revisions.add('0007_maintenance')
        if db['schema_revision'] not in allowed_revisions:
            raise ValueError('First activation requires 0006 or bound 0007')
        if type(db.get('migration_connection_valid')) is not int or db['migration_connection_valid'] != 1:
            raise ValueError('Migration connection missing, business identity or schema lock lost')
        environments = db['environments'] or []
        if environments != [dict(id=self.resources['JOBS_ENVIRONMENT_ID'], binding=self.binding, recovery_mode=0)]:
            raise ValueError('Database resource binding mismatch')
        for field in ('sessions','transactions','uploads','objects','running_jobs',
                      'uncertain_attempts','downloads','cleanup_history'):
            if type(db[field]) is not int or db[field] != 0:
                raise ValueError('Legacy activity/history requires reconciliation: ' + field)
        cluster = report['cluster']
        migration_job=migration_pod=migration_container=None
        if self._migration_job is not None:
            migration_job,migration_pod,migration_container=self._migration_job.validate(
                cluster['jobs']['items'],cluster['pods']['items'],report['migration_source'])
        writers = {'file-platform-api','file-platform-worker','file-platform-dispatcher'}
        workloads = {}
        for obj in cluster['deployments']['items']:
            meta, spec, status = obj['metadata'], obj['spec'], obj.get('status', {})
            if meta['name'] in writers:
                workloads[meta['name']] = dict(uid=meta['uid'], resource_version=meta['resourceVersion'],
                    generation=meta['generation'], observed_generation=status.get('observedGeneration'),
                    desired_replicas=spec.get('replicas',1), actual_replicas=status.get('replicas',0))
        cleaners = [x for x in cluster['cronjobs']['items'] if x['metadata']['name']=='file-platform-cleaner']
        if len(cleaners) != 1:
            raise ValueError('Missing cleaner')
        cleaner = cleaners[0]
        active_jobs = [x['metadata']['uid'] for x in cluster['jobs']['items']
            if x['metadata']['uid']!=migration_job and (x.get('status',{}).get('active',0) or not (x.get('status',{}).get('succeeded',0)
                or x.get('status',{}).get('failed',0)))]
        allowed = {'mysql','redis','redis-jobs','file-platform-web'}
        old_pods = [x['metadata']['uid'] for x in cluster['pods']['items']
            if x['metadata']['uid']!=migration_pod and x.get('status',{}).get('phase') not in ('Succeeded','Failed')
            and x['metadata'].get('labels',{}).get('app') not in allowed]
        nodes = {}
        migration_runtime_count=0
        for role, node in report['nodes'].items():
            migration_runtime_count+=sum(1 for x in node['containers']['containers']
                if migration_container is not None and x['id']==migration_container
                and x.get('labels',{}).get('io.kubernetes.pod.namespace')==self.namespace
                and x.get('labels',{}).get('io.kubernetes.pod.uid')==migration_pod
                and x.get('labels',{}).get('io.kubernetes.container.name')=='migration')
            old = [x['id'] for x in node['containers']['containers']
                if x.get('labels',{}).get('io.kubernetes.pod.namespace') == self.namespace
                and x.get('labels',{}).get('io.kubernetes.container.name') not in ('mysql','redis','web')
                and not (migration_container is not None and x['id']==migration_container
                    and x.get('labels',{}).get('io.kubernetes.pod.uid')==migration_pod
                    and x.get('labels',{}).get('io.kubernetes.container.name')=='migration')]
            nodes[role] = dict(boot_id=node['boot_id'], checked_at=report['captured_at'],
                old_containers=old, old_processes=writer_processes(node, self.namespace))
        if migration_container is not None and migration_runtime_count!=1:
            raise ValueError('Migration runtime missing or duplicated across nodes')
        units = [dict(line.split('=',1) for line in block.splitlines() if '=' in line)
                 for block in report['backup_units'].strip().split('\n\n')]
        unit = self._backup_unit()
        load_states = {'loaded'} if self.namespace == 'file-platform' else {'loaded', 'not-found'}
        if (len(units) != 2 or {x.get('Id') for x in units} != {unit+'.timer',unit+'.service'}
                or any(x.get('LoadState') not in load_states or x.get('ActiveState')!='inactive'
                    or x.get('MainPID','0')!='0' for x in units)):
            raise ValueError('Backup timer/service not stopped')
        snapshot = dict(environment_id=self.resources['JOBS_ENVIRONMENT_ID'], binding=self.binding,
            operation_id=self.operation_id, namespace=self.namespace, namespace_uid=self.namespace_uid,
            cluster_id=self.resources['JOBS_CLUSTER_ID'], database_server_uuid=db.get('server_uuid'), captured_at=report['captured_at'],
            quiesced_at=self.quiesced_at, workloads=workloads,
            cleaner=dict(uid=cleaner['metadata']['uid'], resource_version=cleaner['metadata']['resourceVersion'],
                suspended=cleaner['spec'].get('suspend',False), active_jobs=active_jobs), nodes=nodes,
            old_pods=old_pods, writer_database_sessions=[], writer_database_transactions=[],
            unresolved_external_requests=[], backup_timer_stopped=True, backup_service_processes=[],
            semantic_reconciliation='Immutable LIVE payloads verified from OBS; network termination is not asserted')
        validate_isolation(snapshot, self.resources, self.operation_id)
        return snapshot

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Activation audit exceeded 60 seconds')
        return remaining

    def _run(self, args, *, json_output=True):
        response = subprocess.run(args, shell=False, capture_output=True, text=True,
                                  timeout=self._remaining(), check=False)
        if response.returncode != 0 or len(response.stdout) > 4 * 1024 * 1024:
            raise RuntimeError('Read-only probe failed')
        return json.loads(response.stdout) if json_output else response.stdout.strip()

    def _kube(self, *args):
        return self._run(['kubectl', '--context', self.context, '--request-timeout=10s', *args, '-o', 'json'])

    def _backup_unit(self):
        # Disposable environments have no shared production backup schedule.
        # A runner must never install an alternate scheduler for this namespace.
        return 'file-platform-backup' + ('' if self.namespace == 'file-platform' else '-'+self.namespace)

    def _node(self, role):
        import paramiko
        password = os.environ.get('FP_SSH_PASSWORD')
        if not password:
            raise ValueError('Private SSH credential required')
        client = strict_client(paramiko, self.known_hosts)
        try:
            bounded = min(8, self._remaining())
            client.connect(self.inventory[role], username='root', password=password,
                look_for_keys=False, allow_agent=False, timeout=bounded,
                auth_timeout=bounded, banner_timeout=bounded)
            # This collector is required to run on the control node. No PID
            # exemption is passed to either compute node.
            identity = [0, '', None]
            if role == 'control':
                identity = [os.getpid(), Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
                    Path('/proc/sys/kernel/random/boot_id').read_text().strip()]
            _, stdout, _ = client.exec_command('exec python3 -c ' + shlex.quote(NODE_PROBE)
                + ' ' + shlex.quote(json.dumps(identity)),
                                              timeout=self._remaining())
            raw = stdout.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024 or stdout.channel.recv_exit_status() != 0:
                raise RuntimeError('Read-only node probe failed')
            return json.loads(raw)
        finally:
            client.close()

    def collect(self):
        self.deadline = time.monotonic() + 60
        started = datetime.now(timezone.utc).isoformat()
        current = self._run(['kubectl', 'config', 'current-context'], json_output=False)
        if current != self.context:
            raise ValueError('Unexpected kubectl context')
        cluster = self._kube('get', 'namespace', 'kube-system')['metadata']['uid']
        namespace = self._kube('get', 'namespace', self.namespace)
        if namespace['metadata']['uid'] != self.namespace_uid:
            raise ValueError('Unexpected namespace identity')
        observed = {}
        for resource in ('deployments', 'cronjobs', 'jobs', 'pods'):
            observed[resource] = self._kube('get', resource, '-n', self.namespace)
        nodes = {role: self._node(role) for role in self.inventory}
        pod, password = ('mysql-0', '/run/mysql-auth/root-password') if self.namespace == 'file-platform' else (
            'mysql-test', '/run/auth/password')
        database = self._run(['kubectl', '--context', self.context, '--request-timeout=10s',
            '-n', self.namespace, 'exec', pod, '--', 'sh', '-ec',
            'MYSQL_PWD="$(cat '+password+')" exec mysql -u root -N -B -D '
            + shlex.quote(self.resources['MYSQL_DATABASE']) + ' -e ' + shlex.quote(self._database_sql())])
        unit = self._backup_unit()
        systemd = self._run(['systemctl', 'show', unit+'.timer',
            unit+'.service', '--property=Id,LoadState,ActiveState,SubState,MainPID'], json_output=False)
        # Detect namespace recreation while collecting. All observations must
        # finish within one deadline; no partial report or retry on any error.
        if self._kube('get', 'namespace', self.namespace)['metadata']['uid'] != self.namespace_uid:
            raise ValueError('Changed namespace identity')
        self._remaining()
        migration_source=None
        if self._migration_job is not None:
            migration_source=self._kube('get','configmap',
                self._migration_job.expected['config_map']['metadata']['name'],'-n',self.namespace)
        self._remaining()
        return dict(kind='activation-audit-subset', activation_ready=False,
            environment_id=self.resources['JOBS_ENVIRONMENT_ID'], binding=self.binding,
            operation_id=self.operation_id, context=self.context, namespace=self.namespace,
            namespace_uid=self.namespace_uid, cluster_namespace_uid=cluster,
            started_at=started, captured_at=datetime.now(timezone.utc).isoformat(),
            cluster=observed, nodes=nodes, database=database, backup_units=systemd,migration_source=migration_source,
            blockers=['legacy_external_request_reconciliation_required',
                      'fresh_backup_obs_readback_required', 'durable_quiescence_protocol_required'])
