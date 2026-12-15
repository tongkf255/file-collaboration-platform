"""Read-only application Deployment rollout verification; not a business probe.

Digest equality supports the single-platform manifests used by this project.
Multi-platform index digests require a separately verified platform mapping.
"""
import json
import copy
import math
import subprocess
import time

from ops.deploy.workloads import WORKLOADS


def _owner(obj, kind):
    owners = [x for x in obj.get('metadata', {}).get('ownerReferences', []) if x.get('controller') is True]
    return owners[0].get('uid') if len(owners) == 1 and owners[0].get('kind') == kind else None


def _template(value):
    value = copy.deepcopy(value)
    value.get('metadata', {}).get('labels', {}).pop('pod-template-hash', None)
    return value


def _containers(pod, expected, initial=False):
    key = 'initContainers' if initial else 'containers'
    status_key = 'initContainerStatuses' if initial else 'containerStatuses'
    actual = pod.get('spec', {}).get(key, [])
    wanted = expected.get(key, [])
    statuses = pod.get('status', {}).get(status_key, [])
    if len(actual) != len(wanted) or len(statuses) != len(wanted):
        return False
    for container in wanted:
        entries = [x for x in actual if x.get('name') == container['name']]
        states = [x for x in statuses if x.get('name') == container['name']]
        if len(entries) != 1 or entries[0].get('image') != container['image'] or len(states) != 1:
            return False
        state = states[0]
        digest = container['image'].split('@')[-1]
        actual_id = state.get('imageID', '')
        if not actual_id or actual_id.split('@')[-1].removeprefix('docker://') != digest:
            return False
        if initial:
            exit_code = state.get('state', {}).get('terminated', {}).get('exitCode')
            if type(exit_code) is not int or exit_code != 0:
                return False
        elif state.get('ready') is not True:
            return False
    return True


def inspect_rollout(expected, deployment, replica_sets, pods):
    """Return a safe observation only when all current replicas are ready."""
    meta = expected['metadata']
    desired = expected['spec']['replicas']
    name = meta['name']
    if (name not in {'file-platform-api', 'file-platform-web', 'file-platform-worker', 'file-platform-dispatcher'}
            or type(desired) is not int or not 1 <= desired <= WORKLOADS[name][2]):
        raise ValueError('Running application Deployment required')
    actual = deployment.get('metadata', {})
    if (deployment.get('kind') != 'Deployment' or expected.get('kind') != 'Deployment'
            or any(actual.get(k) != meta[k] for k in ('name', 'namespace', 'uid'))
            or deployment.get('spec') != expected['spec'] or actual.get('deletionTimestamp')):
        raise ValueError('Deployment identity or specification changed')
    generation = actual.get('generation')
    status = deployment.get('status', {})
    observed = status.get('observedGeneration')
    if (type(generation) is not int or type(observed) is not int or observed < generation
            or any(type(status.get(k)) is not int or status[k] != desired
                   for k in ('replicas', 'updatedReplicas', 'readyReplicas', 'availableReplicas'))):
        return None
    rs_uids = {r['metadata']['uid'] for r in replica_sets
        if r.get('metadata', {}).get('namespace') == meta['namespace'] and _owner(r, 'Deployment') == meta['uid']}
    current_rs = {r['metadata']['uid'] for r in replica_sets
        if r['metadata']['uid'] in rs_uids and not r['metadata'].get('deletionTimestamp')
        and _template(r.get('spec', {}).get('template')) == _template(expected['spec']['template'])}
    selected = [p for p in pods if p.get('metadata', {}).get('namespace') == meta['namespace']
                and _owner(p, 'ReplicaSet') in rs_uids]
    if len(selected) != desired:
        return None
    for pod in selected:
        if (pod['metadata'].get('deletionTimestamp') or not pod['metadata'].get('uid')
                or _owner(pod, 'ReplicaSet') not in current_rs
                or not pod.get('spec', {}).get('nodeName') or pod.get('status', {}).get('phase') != 'Running'
                or not any(c.get('type') == 'Ready' and c.get('status') == 'True'
                           for c in pod.get('status', {}).get('conditions', []))
                or not _containers(pod, expected['spec']['template']['spec'])
                or not _containers(pod, expected['spec']['template']['spec'], initial=True)):
            return None
    nodes = sorted({p['spec']['nodeName'] for p in selected})
    if name == 'file-platform-api' and len(nodes) != desired:
        return None
    return dict(ready=True, uid=meta['uid'], generation=generation, replicas=desired,
                pod_uids=sorted(p['metadata']['uid'] for p in selected), nodes=nodes)


def wait_rollout(expected, *, context, timeout, check_owner, monotonic=time.monotonic, sleep=time.sleep):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 600:
        raise ValueError('Bounded rollout timeout required')
    if not isinstance(context, str) or not context.strip() or not callable(check_owner):
        raise ValueError('Explicit context and ownership check required')
    deadline = monotonic() + timeout
    namespace = expected['metadata']['namespace']
    def read(*args):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError('Rollout observation timed out')
        result = subprocess.run(['kubectl', '--context', context, '--namespace', namespace,
            '--request-timeout=15s', 'get', *args, '--output=json'], shell=False, capture_output=True,
            text=True, timeout=min(20, remaining), check=False)
        if result.returncode or len(result.stdout) > 4 * 1024 * 1024:
            raise RuntimeError('Rollout response unavailable')
        return json.loads(result.stdout)
    for _ in range(math.ceil(timeout) + 1):
        check_owner()
        deployment = read('deployment', expected['metadata']['name'])
        replica_sets, pods = read('replicasets')['items'], read('pods')['items']
        result = inspect_rollout(expected, deployment, replica_sets, pods)
        check_owner()
        if monotonic() >= deadline:
            raise TimeoutError('Rollout result arrived too late')
        if result is not None:
            return result
        sleep(min(1, deadline - monotonic()))
    raise TimeoutError('Rollout did not converge')
