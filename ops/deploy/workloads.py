"""Build conditional JSON patches only; caller must hold maintenance ownership.

No subprocesses or cluster writes. UID/resourceVersion tests are sent unchanged
to Kubernetes. A rejected or uncertain request must be reconciled, never retried
with a freshly read version automatically.
"""
import re


WORKLOADS = {
    'file-platform-api': ('Deployment', 'api', 2),
    'file-platform-web': ('Deployment', 'web', 1),
    'file-platform-worker': ('Deployment', 'worker', 1),
    'file-platform-dispatcher': ('Deployment', 'dispatcher', 1),
    'redis-jobs': ('Deployment', 'redis', 1),
    'mysql': ('StatefulSet', 'mysql', 1),
    'redis': ('StatefulSet', 'redis', 1),
}


def identity(snapshot, uid, version):
    metadata = snapshot.get('metadata', {})
    namespace = metadata.get('namespace', '')
    if namespace != 'file-platform' and not re.fullmatch(r'auth-check-[a-f0-9]{8}', namespace):
        raise ValueError('Unexpected workload namespace')
    definition = WORKLOADS.get(metadata.get('name'))
    if definition is None or snapshot.get('kind') != definition[0]:
        raise ValueError('Unexpected workload identity')
    if (not isinstance(uid, str) or not uid or not isinstance(version, str) or not version
            or metadata.get('uid') != uid or metadata.get('resourceVersion') != version):
        raise ValueError('Workload was recreated or changed; reconcile before proceeding')
    return definition, [
        {'op': 'test', 'path': '/metadata/uid', 'value': uid},
        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': version},
    ]


def scale_patch(snapshot, uid, version, replicas):
    definition, patch = identity(snapshot, uid, version)
    if type(replicas) is not int or not 0 <= replicas <= definition[2]:
        raise ValueError('Replica count violates component limits')
    if type(snapshot.get('spec', {}).get('replicas')) is not int:
        raise ValueError('Explicit observed replica count is required')
    return patch + [{'op': 'replace', 'path': '/spec/replicas', 'value': replicas}]


def image_patch(snapshot, uid, version, image):
    definition, patch = identity(snapshot, uid, version)
    if not isinstance(image, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}', image):
        raise ValueError('Expected digest-pinned image')
    spec = snapshot.get('spec', {})
    if definition[0] == 'StatefulSet' and spec.get('updateStrategy', {}).get('type') != 'OnDelete':
        raise ValueError('Stateful component upgrade requires reviewed OnDelete strategy')
    pod = spec.get('template', {}).get('spec', {})
    containers = pod.get('containers', [])
    if len(containers) != 1 or containers[0].get('name') != definition[1]:
        raise ValueError('Unexpected workload container layout')
    patch.append({'op': 'replace', 'path': '/spec/template/spec/containers/0/image', 'value': image})
    initializers = pod.get('initContainers', [])
    if snapshot['metadata']['name'] == 'file-platform-api':
        if len(initializers) != 1 or initializers[0].get('name') != 'check-schema':
            raise ValueError('API schema initializer must be upgraded with API')
        patch.append({'op': 'replace', 'path': '/spec/template/spec/initContainers/0/image', 'value': image})
    elif initializers:
        raise ValueError('Unreviewed initializer layout')
    return patch


def activation_start_patch(snapshot, uid, version, image, environment_id, binding):
    """Validate a prepared stopped writer and build only its scale-up patch.

    The caller must establish old-process isolation and current DB grants. This
    checks template configuration, not effective runtime privileges or business
    health. API starts at two replicas, background writers at one.
    """
    prepared = activation_patch(snapshot, uid, version, image, environment_id, binding)
    for change in prepared[2:]:
        value = snapshot
        try:
            for part in change['path'].strip('/').split('/'):
                value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError):
            raise ValueError('Guarded template must be prepared before startup') from None
        if value != change['value']:
            raise ValueError('Candidate image or explicit maintenance gate mismatch')
    pod = snapshot['spec']['template']['spec']
    if snapshot['metadata']['name'] == 'file-platform-api':
        required = {'nodeSelectorTerms': [{'matchExpressions': [
            {'key':'kubernetes.io/hostname','operator':'In','values':['node-02','node-03']}]}]}
        spread = [{'maxSkew':1,'minDomains':2,'topologyKey':'kubernetes.io/hostname',
            'whenUnsatisfiable':'DoNotSchedule','nodeAffinityPolicy':'Honor','nodeTaintsPolicy':'Honor',
            'labelSelector':{'matchLabels':{'app':'file-platform-api'}},'matchLabelKeys':['pod-template-hash']}]
        if (pod.get('nodeName') or pod.get('schedulerName', 'default-scheduler') != 'default-scheduler'
                or pod.get('affinity', {}).get('nodeAffinity', {}).get('requiredDuringSchedulingIgnoredDuringExecution') != required
                or pod.get('topologySpreadConstraints') != spread
                or snapshot['spec']['template'].get('metadata', {}).get('labels', {}).get('app') != 'file-platform-api'):
            raise ValueError('Reviewed two-node API scheduling required before startup')
    return scale_patch(snapshot, uid, version, WORKLOADS[snapshot['metadata']['name']][2])


def _stopped_writer(snapshot):
    meta, spec, status = snapshot.get('metadata', {}), snapshot.get('spec', {}), snapshot.get('status', {})
    generation = meta.get('generation')
    observed = status.get('observedGeneration')
    if (meta.get('name') not in {'file-platform-api','file-platform-worker','file-platform-dispatcher'}
            or meta.get('deletionTimestamp') or type(spec.get('replicas')) is not int or spec['replicas'] != 0
            or type(generation) is not int or type(observed) is not int or observed < generation
            or any(type(status.get(key,0)) is not int or status.get(key,0) != 0
                   for key in ('replicas','readyReplicas','availableReplicas','updatedReplicas'))):
        raise ValueError('Observed stopped application writer required')


def api_scheduling_patch(snapshot, uid, version):
    """Install reviewed API placement only while stopped; never starts pods."""
    _, patch = identity(snapshot, uid, version)
    _stopped_writer(snapshot)
    pod = snapshot['spec']['template']['spec']
    if (snapshot['metadata']['name'] != 'file-platform-api'
            or snapshot['spec']['template'].get('metadata', {}).get('labels', {}).get('app') != 'file-platform-api'
            or pod.get('nodeName') or pod.get('nodeSelector')
            or pod.get('schedulerName', 'default-scheduler') != 'default-scheduler'
            or not isinstance(pod.get('affinity', {}), dict)
            or set(pod.get('affinity', {})) - {'nodeAffinity'}):
        raise ValueError('Unreviewed API placement; inspect before preparing')
    values = dict(affinity={'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {
        'nodeSelectorTerms': [{'matchExpressions': [
            {'key':'kubernetes.io/hostname','operator':'In','values':['node-02','node-03']}]}]}}},
        topologySpreadConstraints=[{'maxSkew':1,'minDomains':2,'topologyKey':'kubernetes.io/hostname',
            'whenUnsatisfiable':'DoNotSchedule','nodeAffinityPolicy':'Honor','nodeTaintsPolicy':'Honor',
            'labelSelector':{'matchLabels':{'app':'file-platform-api'}},'matchLabelKeys':['pod-template-hash']}])
    return patch + [dict(op='add', path='/spec/template/spec/'+key, value=value) for key,value in values.items()]


def activation_patch(snapshot, uid, version, image, environment_id, binding):
    """Prepare guarded images while keeping writers stopped; never starts pods.

    This is only one first-enable substep. The trusted caller must separately
    confirm node/process isolation, schema 0007 and privileges before use.
    """
    if (not isinstance(environment_id, str) or not re.fullmatch(r'[a-z0-9-]{1,64}', environment_id)
            or not isinstance(binding, str) or not re.fullmatch(r'[a-f0-9]{64}', binding)):
        raise ValueError('Explicit maintenance binding required')
    _stopped_writer(snapshot)
    spec = snapshot['spec']
    patch = image_patch(snapshot, uid, version, image)
    values = dict(MAINTENANCE_ENABLED='1', JOBS_ENVIRONMENT_ID=environment_id, JOBS_ENVIRONMENT_BINDING=binding)
    pod = spec['template']['spec']
    for section in ('containers', 'initContainers'):
        for index, container in enumerate(pod.get(section, [])):
            env = container.get('env', [])
            if (not isinstance(env, list) or any(not isinstance(v, dict) or not isinstance(v.get('name'),str) for v in env)
                    or len({v['name'] for v in env}) != len(env)):
                raise ValueError('Ambiguous explicit container environment')
            path = f'/spec/template/spec/{section}/{index}/env'
            if 'env' not in container:
                patch.append(dict(op='add', path=path,
                    value=[dict(name=key,value=value) for key,value in values.items()]))
                continue
            names = [v['name'] for v in env]
            for key, value in values.items():
                exists = key in names
                position = names.index(key) if exists else len(names)
                patch.append(dict(op='replace' if exists else 'add',
                    path=path+'/'+str(position), value=dict(name=key,value=value)))
                if not exists:
                    names.append(key)
    return patch
