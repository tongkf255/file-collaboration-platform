"""Install persistent Redis login ACLs from a Linux control node during maintenance.

The existing admin credential is read only inside Redis at startup. A restricted
StatefulSet backup is required before mutation. Replays reuse the managed Secret.
This changes the Redis pod template and waits for its rollout; it never patches API.
"""
import argparse
import base64
import copy
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

SECRET = 'redis-api-auth'
MARKER = '# file-platform-login-acl-v1'
ENTRYPOINT = re.compile(r'exec (?:/usr/local/bin/)?docker-entrypoint\.sh redis-server(?=\s)')
ACL_STARTUP = r'''# file-platform-login-acl-v1
umask 077
admin_password="$(cat /run/redis-auth/password)"
api_password="$(cat /run/redis-api-auth/password)"
case "$admin_password" in ''|*[!0-9a-f]*) exit 1;; esac
case "$api_password" in ''|*[!0-9a-f]*) exit 1;; esac
[ "${#admin_password}" -eq 48 ]
[ "${#api_password}" -eq 64 ]
admin_hash="$(printf '%s' "$admin_password" | sha256sum)"
admin_hash="${admin_hash%% *}"
api_hash="$(printf '%s' "$api_password" | sha256sum)"
api_hash="${api_hash%% *}"
printf 'user default on #%s ~* &* +@all\nuser fileapi reset on #%s ~auth:login:* -@all +ping +eval +get +ttl +incr +expire +client|setinfo\n' "$admin_hash" "$api_hash" > /tmp/redis-runtime/users.acl
printf '\naclfile /tmp/redis-runtime/users.acl\n' >> /tmp/redis-runtime/redis.conf
chmod 600 /tmp/redis-runtime/users.acl
if [ "$(id -u)" = 0 ]; then chown redis:redis /tmp/redis-runtime/users.acl /tmp/redis-runtime/redis.conf; fi
unset admin_password api_password admin_hash api_hash
'''


def run(args, data=None):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=360)
    if result.returncode:
        raise RuntimeError('Redis provisioning command failed; inspect current state before retry')
    return result.stdout


def desired_template(statefulset, container='redis'):
    template = copy.deepcopy(statefulset['spec']['template'])
    spec = template['spec']
    matches = [c for c in spec['containers'] if c['name'] == container]
    if len(matches) != 1:
        raise ValueError('Expected exactly one Redis container')
    redis = matches[0]
    command = redis.get('command', [])
    args = redis.get('args', [])
    # Refuse unrecognized startup structures rather than replace Redis settings.
    if command[:2] not in (['sh', '-ec'], ['/bin/sh', '-ec']):
        raise ValueError('Unexpected Redis startup structure')
    if len(command) == 2 and len(args) == 1:
        script = args[0]
        script_field, script_index = 'args', 0
    elif len(command) == 3 and not args:
        script = command[2]
        script_field, script_index = 'command', 2
    else:
        raise ValueError('Unexpected Redis startup structure')
    entrypoints = list(ENTRYPOINT.finditer(script))
    if len(entrypoints) != 1 or '/tmp/redis-runtime/redis.conf' not in script:
        raise ValueError('Unexpected Redis startup script')
    mounts = redis.setdefault('volumeMounts', [])
    volumes = spec.setdefault('volumes', [])
    mount = {'name': SECRET, 'mountPath': '/run/redis-api-auth', 'readOnly': True}
    volume = {'name': SECRET, 'secret': {'secretName': SECRET, 'defaultMode': 0o444}}
    existing_mounts = [m for m in mounts if m['name'] == SECRET or m['mountPath'] == mount['mountPath']]
    existing_volumes = [v for v in volumes if v['name'] == SECRET]
    if MARKER in script:
        if script.count(ACL_STARTUP) != 1 or existing_mounts != [mount] or existing_volumes != [volume]:
            raise ValueError('Managed Redis ACL configuration has drifted')
        return template
    if existing_mounts or existing_volumes or 'aclfile' in script:
        raise ValueError('Unmanaged Redis ACL configuration already exists')
    offset = entrypoints[0].start()
    redis[script_field][script_index] = script[:offset] + ACL_STARTUP + script[offset:]
    mounts.append(mount)
    volumes.append(volume)
    return template


def save_original(statefulset, backup_dir):
    if os.name != 'posix':
        raise RuntimeError('Run provisioning on the Linux control node for restricted backup permissions')
    folder = Path(backup_dir)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        raise RuntimeError('Backup directory must not be a symbolic link')
    os.chmod(folder, 0o700)
    meta = statefulset['metadata']
    destination = folder / (meta['namespace'] + '-' + meta['name'] + '-original.json')
    if destination.exists():
        if destination.is_symlink() or destination.stat().st_mode & 0o077:
            raise RuntimeError('Original backup permissions are not restricted')
        saved = json.loads(destination.read_text())
        if saved['metadata']['uid'] != meta['uid']:
            raise RuntimeError('Original backup belongs to another StatefulSet')
        return
    if MARKER in json.dumps(statefulset['spec']['template']):
        raise RuntimeError('Managed StatefulSet lacks its original backup')
    temporary = folder / ('.original-' + secrets.token_hex(12))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as handle:
            json.dump(statefulset, handle)
            handle.flush()
            os.fsync(handle.fileno())
        # Atomic and no overwrite, even if two invocations race.
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def finish_rollout(kube, statefulset, original):
    if original['spec'].get('updateStrategy', {}).get('type') != 'OnDelete':
        kube('rollout', 'status', 'statefulset/' + statefulset, '--timeout=300s')
        return
    if original['spec'].get('replicas', 1) != 1:
        raise RuntimeError('Only single-replica OnDelete Redis is supported')
    deleted = False
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        current = json.loads(kube('get', 'statefulset', statefulset, '-o', 'json'))
        status = current.get('status', {})
        revision = status.get('updateRevision')
        if status.get('observedGeneration', 0) >= current['metadata']['generation'] and revision:
            pods = json.loads(kube('get', 'pods', '-o', 'json'))['items']
            owned = [pod for pod in pods if any(
                ref.get('uid') == current['metadata']['uid'] and ref.get('controller')
                for ref in pod['metadata'].get('ownerReferences', []))]
            if len(owned) > 1:
                raise RuntimeError('Unexpected number of Redis pods')
            if owned and not owned[0]['metadata'].get('deletionTimestamp'):
                pod = owned[0]
                if pod['metadata'].get('labels', {}).get('controller-revision-hash') == revision:
                    if any(c['type'] == 'Ready' and c['status'] == 'True'
                           for c in pod.get('status', {}).get('conditions', [])):
                        return
                elif not deleted:
                    kube('delete', 'pod', pod['metadata']['name'], '--wait=true', '--timeout=120s')
                    deleted = True
        time.sleep(2)
    raise RuntimeError('Redis OnDelete replacement did not become ready; inspect before retry')


def provision(namespace='file-platform', statefulset='redis', container='redis',
              backup_dir='/root/file-platform/redis-acl-backup'):
    if not re.fullmatch(r'file-platform|auth-check-[a-z0-9-]+', namespace):
        raise ValueError('Unexpected namespace')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', statefulset):
        raise ValueError('Invalid StatefulSet name')
    def kube(*args, data=None):
        return run(['kubectl', '-n', namespace, *args], data)
    current = json.loads(kube('get', 'statefulset', statefulset, '-o', 'json'))
    if current['spec'].get('replicas', 1) != 1:
        raise ValueError('Only single-replica Redis provisioning is supported')
    desired = desired_template(current, container)
    managed = MARKER in json.dumps(current['spec']['template'])
    payload = kube('get', 'secret', SECRET, '--ignore-not-found', '-o', 'json')
    if payload.strip():
        try:
            password = base64.b64decode(json.loads(payload)['data']['password'], validate=True).decode('ascii')
        except (ValueError, KeyError, UnicodeError):
            raise RuntimeError('Invalid managed Redis Secret') from None
        if not re.fullmatch('[0-9a-f]{64}', password):
            raise RuntimeError('Unexpected managed Redis credential encoding')
    elif managed:
        raise RuntimeError('Managed Redis ACL lacks its Secret; refusing credential rotation')
    save_original(current, backup_dir)
    if not payload.strip():
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque',
                  'metadata': {'name': SECRET, 'namespace': namespace},
                  'stringData': {'password': secrets.token_hex(32)}}
        # create, never apply: concurrent invocations cannot overwrite credentials.
        kube('create', '-f', '-', data=json.dumps(secret).encode())
    if desired != current['spec']['template']:
        patch = [{'op': 'test', 'path': '/metadata/resourceVersion',
                  'value': current['metadata']['resourceVersion']},
                 {'op': 'replace', 'path': '/spec/template', 'value': desired}]
        kube('patch', 'statefulset', statefulset, '--type=json', '--patch-file=/dev/stdin',
             data=json.dumps(patch).encode())
    finish_rollout(kube, statefulset, current)
    print('Redis login ACL template installed; rollout ready; credentials not displayed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--namespace', default='file-platform')
    parser.add_argument('--statefulset', default='redis')
    parser.add_argument('--container', default='redis')
    parser.add_argument('--backup-dir', default='/root/file-platform/redis-acl-backup')
    args = parser.parse_args()
    try:
        provision(args.namespace, args.statefulset, args.container, args.backup_dir)
    except Exception:
        parser.exit(1, 'Redis ACL provisioning failed; inspect current state before retry; no credentials displayed.\n')
