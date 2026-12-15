"""Fixed read-only health collector for the control-node scheduled backup.

Requires a trusted kubectl context, installed backend modules in the API pod,
and a separately provisioned OBS read identity. Only read operations are used;
this module cannot prove the IAM identity lacks write privileges. Never treat
the retained observations as proof of whole-system HA or backup restore.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

from sqlalchemy import select
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from file_platform.maintenance_schedule import validate_health


API_PROBE = r'''
import json, os, sys, urllib.request
from sqlalchemy import select, text
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.jobs import environment_binding
from file_platform import maintenance as m
expected = json.load(sys.stdin)
if (os.environ.get('MAINTENANCE_ENABLED') != '1'
    or os.environ.get('JOBS_ENVIRONMENT_ID') != expected['environment_id']
    or os.environ.get('POD_NAMESPACE') != expected['namespace']
    or environment_binding() != expected['binding']
    or os.environ.get('JOBS_ENVIRONMENT_BINDING') != expected['binding']):
    raise RuntimeError('API resource binding mismatch')
engine = create_database(DatabaseSettings.from_env())
try:
    with engine.connect().execution_options(fp_readiness_probe=True) as conn:
        revision = conn.scalar(text('SELECT version_num FROM alembic_version'))
        row = conn.execute(select(m.environment_controls).where(
            m.environment_controls.c.environment_id == expected['environment_id'])).mappings().one()
        for key in ('binding', 'operation_id', 'owner', 'maintenance_epoch'):
            if row[key] != expected[key]: raise RuntimeError('API maintenance binding mismatch')
        if row['state'] != 'FROZEN' or revision != expected['schema_revision'] or revision not in ('0007_maintenance', '0008_file_actions'):
            raise RuntimeError('API schema or maintenance state mismatch')
    with urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=5) as response:
        if response.status != 200 or json.loads(response.read(4096)) != {'status': 'ready'}:
            raise RuntimeError('API dependencies not ready')
    print(json.dumps(dict(expected, schema_revision=revision, maintenance_state='FROZEN', ready=True)))
finally:
    engine.dispose()
'''


OBS_PROBE = r'''
import hashlib, json, os, stat, sys
from obs import ObsClient
request = json.load(sys.stdin)
fd = os.open(request['credentials'], os.O_RDONLY | os.O_NOFOLLOW)
with os.fdopen(fd) as source:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError('Private root-owned OBS credentials required')
    credentials = json.loads(source.read(16385))
client = ObsClient(access_key_id=credentials['ak'], secret_access_key=credentials['sk'],
    server=request['endpoint'], ssl_verify='/etc/ssl/certs/ca-certificates.crt',
    timeout=request['timeout'], max_retry_count=0)
client.context.check_hostname = True
del credentials
def read(name, limit):
    response = client.getObject(request['bucket'], request['prefix'] + '/' + name)
    if response.status != 200: raise RuntimeError('OBS read failed')
    stream = response.body.response
    digest, size, chunks = hashlib.sha256(), 0, []
    try:
        while True:
            data = stream.read(min(1024 * 1024, limit + 1 - size))
            if not data: break
            size += len(data)
            if size > limit: raise RuntimeError('OBS object exceeds expected size')
            digest.update(data)
            if name == 'manifest.json': chunks.append(data)
    finally:
        stream.close()
    return digest.hexdigest(), size, b''.join(chunks)
try:
    _, _, raw = read('manifest.json', 65536)
    manifest = json.loads(raw)
    canonical = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(canonical).hexdigest() != request['manifest_sha256']:
        raise RuntimeError('OBS manifest mismatch')
    digest, size, _ = read('database.sql.gz', request['bytes'])
    if digest != request['sha256'] or size != request['bytes']:
        raise RuntimeError('OBS backup digest mismatch')
    print(json.dumps(dict(sha256=digest, bytes=size, manifest_sha256=request['manifest_sha256'])))
finally:
    client.close()
'''


def _json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _read_json(path):
    with path.open('rb') as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError('Backup metadata exceeds size limit')
    return data, json.loads(data)


class MaintenanceHealthCollector:
    def __init__(self, engine, resource_config, directory, release, backup_bucket, credentials_path,
                 obs_python='/opt/file-platform/obs-tools/bin/python'):
        self.engine = engine
        self.resources = dict(resource_config)
        self.binding = resource_binding(self.resources)
        self.namespace = self.resources['POD_NAMESPACE']
        if (self.namespace != 'file-platform' and not re.fullmatch(r'auth-check-[a-f0-9]{8}', self.namespace)):
            raise ValueError('Unexpected health namespace')
        if self.resources['OBS_ENDPOINT'] != 'https://obs.cn-north-4.myhuaweicloud.com':
            raise ValueError('Unreviewed OBS endpoint')
        if not isinstance(backup_bucket, str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', backup_bucket):
            raise ValueError('Explicit backup bucket required')
        self.directory = Path(directory).resolve()
        if not self.directory.is_dir() or not isinstance(release, str) or not release:
            raise ValueError('Existing private backup directory and release required')
        self.release, self.bucket = release, backup_bucket
        # Preserve the final path component so the child O_NOFOLLOW check
        # rejects a symlink instead of silently resolving it here.
        self.credentials = str(Path(credentials_path).absolute())
        self.obs_python = obs_python

    def _authority(self, expected):
        owned = (expected['environment_id'], expected['binding'], expected['operation_id'],
                 expected['owner'], expected['maintenance_epoch'])
        with m._transaction(self.engine) as conn:
            row = m._owned(conn, *owned)
            steps = list(conn.execute(select(m.maintenance_steps).where(
                m.maintenance_steps.c.operation_id == expected['operation_id']
            ).order_by(m.maintenance_steps.c.ordinal.desc()).limit(2)).mappings())
            if (row['state'] != 'FROZEN' or len(steps) != 2
                    or steps[0]['step_id'] != expected['step_id'] or steps[0]['kind'] != 'verify'
                    or steps[0]['status'] != 'RUNNING' or steps[1]['kind'] != 'backup'
                    or steps[1]['status'] != 'SUCCEEDED'
                    or any(s['maintenance_epoch'] != expected['maintenance_epoch']
                           or s['environment_id'] != expected['environment_id'] for s in steps)):
                raise m.MaintenanceError('Health requires current verify after verified backup')
            return dict(steps[1])

    def __call__(self, expected, *, timeout):
        # Validate exact expected contract before any subprocess or object read.
        fields = {'environment_id', 'binding', 'operation_id', 'owner', 'maintenance_epoch',
                  'step_id', 'schema_revision', 'maintenance_state'}
        if (set(expected) != fields or expected['environment_id'] != self.resources['JOBS_ENVIRONMENT_ID']
                or expected['binding'] != self.binding or expected['schema_revision'] not in ('0007_maintenance', '0008_file_actions')
                or expected['maintenance_state'] != 'FROZEN'
                or not re.fullmatch(r'[a-f0-9]{32}', expected['step_id'])):
            raise ValueError('Health resource binding mismatch')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError('Bounded health timeout required')
        deadline = time.monotonic() + timeout
        def run(command, request):
            remaining = min(timeout, deadline - time.monotonic())
            if remaining <= 0: raise TimeoutError('Health deadline exceeded')
            response = subprocess.run(command, input=json.dumps(request), shell=False,
                capture_output=True, text=True, timeout=remaining, check=False)
            if response.returncode != 0 or len(response.stdout) > 16384:
                raise RuntimeError('Health subprocess failed')
            return json.loads(response.stdout)
        backup = self._authority(expected)
        match = re.fullmatch(r'backup:(\d{8}T\d{6}Z-[a-f0-9]{32}):sha256:([a-f0-9]{64})', backup['evidence_ref'] or '')
        if not match: raise ValueError('Backup evidence does not identify a verified manifest')
        run_id = match[1]
        raw, manifest = _read_json(self.directory / run_id / 'manifest.json')
        receipt = {k: expected[k] for k in ('environment_id', 'binding', 'operation_id', 'owner', 'maintenance_epoch')}
        receipt['step_id'] = backup['step_id']
        if (hashlib.sha256(raw).hexdigest() != match[2] or manifest.get('maintenance_receipt') != receipt
                or manifest.get('status') != 'READY' or manifest.get('schema_revision') != expected['schema_revision']
                or manifest.get('release') != self.release or manifest.get('bucket') != self.bucket
                or manifest.get('object_prefix') != f'mysql/{run_id[:4]}/{run_id[4:6]}/{run_id[6:8]}/{run_id}'
                or type(manifest.get('bytes')) is not int or not 0 < manifest['bytes'] <= 1024**3
                or not re.fullmatch(r'[a-f0-9]{64}', manifest.get('sha256', ''))
                or manifest.get('restore_check_required') is not True
                or _read_json(self.directory / 'last-success.json')[1] != manifest):
            raise ValueError('Backup manifest identity mismatch')
        probe = dict(expected, namespace=self.namespace)
        api = run(['kubectl', '--request-timeout=15s', '-n', self.namespace, 'exec', '-i',
            'deployment/file-platform-api', '-c', 'api', '--', 'python', '-c', API_PROBE], probe)
        if api != dict(probe, ready=True): raise RuntimeError('API probe result mismatch')
        self._authority(expected)
        remote_manifest = dict(manifest)
        remote_manifest.pop('completed_epoch', None)  # Added locally after OBS publication.
        request = dict(credentials=self.credentials, endpoint=self.resources['OBS_ENDPOINT'],
            timeout=min(10, max(1, math.ceil(deadline - time.monotonic()))), bucket=self.bucket,
            prefix=manifest['object_prefix'], sha256=manifest['sha256'], bytes=manifest['bytes'],
            manifest_sha256=hashlib.sha256(_json_bytes(remote_manifest)).hexdigest())
        obs = run([self.obs_python, '-c', OBS_PROBE], request)
        if obs != {k: request[k] for k in ('sha256', 'bytes', 'manifest_sha256')}:
            raise RuntimeError('OBS probe result mismatch')
        self._authority(expected)
        if time.monotonic() >= deadline: raise TimeoutError('Health deadline exceeded')
        evidence = dict(expected, api_sha256=hashlib.sha256(_json_bytes(api)).hexdigest(),
            backup_step_id=backup['step_id'], backup_manifest_sha256=match[2], obs=obs)
        target = self.directory / ('health-' + expected['step_id'] + '.json')
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(_json_bytes(evidence))
            stream.flush()
            os.fsync(stream.fileno())
        return validate_health(dict(expected, ready=True,
            checks=dict(mysql=True, redis=True, obs=True, schema=True)), expected)
