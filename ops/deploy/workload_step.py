"""Single conditional patch under an existing FROZEN maintenance operation.

This confirms only API acceptance and requested fields, never rollout health.
The caller supplies trusted cluster identities and must isolate old processes
before takeover: a DB fence cannot retract an
already submitted Kubernetes request. No retries or automatic reopening.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy import workloads
from ops.deploy.cluster_target import verify_target


def _encoded(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    if len(data) > 16384:
        raise ValueError('Audit record exceeds size limit')
    return data


def _save(path, value):
    data = _encoded(value)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(data).hexdigest()


def _check_running(owned, step_id):
    engine, environment, binding, operation, owner, epoch = owned
    with m._transaction(engine) as conn:
        control = m._owned(conn, environment, binding, operation, owner, epoch)
        step = conn.execute(select(m.maintenance_steps).where(
            m.maintenance_steps.c.step_id == step_id)).mappings().one()
        if (control['state'] != 'FROZEN' or step['status'] != 'RUNNING'
                or step['environment_id'] != environment or step['operation_id'] != operation
                or step['maintenance_epoch'] != epoch or step['kind'] not in {'publish', 'rollback'}):
            raise m.MaintenanceError('Patch ownership or state mismatch')


def _field(obj, path):
    for part in path.strip('/').split('/'):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


def run_workload_step(engine, environment_id, binding, operation_id, owner, epoch, *,
                      request_id, directory, resource_config, context, cluster_uid, namespace_uid,
                      snapshot, uid, version, replicas=None, image=None, step_kind='publish',
                      enable_maintenance=False, prepare_api_scheduling=False):
    """Save intent, send exactly one patch, retain a safe response digest.

    Existing directory must be private and durable on the execution host. Use
    this library on the control node with trusted context/UID configuration and
    protected kubeconfig; it does not establish credentials or verify compatibility.
    """
    directory = Path(directory).resolve()
    if step_kind not in {'publish', 'rollback'}:
        raise ValueError('Expected publish or rollback step')
    if type(enable_maintenance) is not bool or (enable_maintenance and (image is None or step_kind != 'publish')):
        raise ValueError('Maintenance preparation requires a publish image action')
    if type(prepare_api_scheduling) is not bool or (prepare_api_scheduling and not enable_maintenance):
        raise ValueError('API scheduling requires guarded template preparation')
    if (resource_config.get('JOBS_ENVIRONMENT_ID') != environment_id
            or resource_config.get('POD_NAMESPACE') != snapshot.get('metadata', {}).get('namespace')
            or resource_binding(resource_config) != binding):
        raise ValueError('Workload resources do not match registered environment binding')
    if not directory.is_dir() or (replicas is None) == (image is None):
        raise ValueError('Existing audit directory and exactly one patch action required')
    patch = (workloads.scale_patch(snapshot, uid, version, replicas) if image is None
             else workloads.image_patch(snapshot, uid, version, image))
    if enable_maintenance:
        patch = workloads.activation_patch(snapshot, uid, version, image, environment_id, binding)
    if prepare_api_scheduling:
        patch += workloads.api_scheduling_patch(snapshot, uid, version)[2:]
    meta = snapshot['metadata']
    request = dict(kind=snapshot['kind'], namespace=meta['namespace'], name=meta['name'],
                   uid=uid, resource_version=version, patch=patch, context=context,
                   cluster_uid=cluster_uid, namespace_uid=namespace_uid,
                   enable_maintenance=enable_maintenance, prepare_api_scheduling=prepare_api_scheduling)
    request_hash = hashlib.sha256(_encoded(request)).hexdigest()
    owned = engine, environment_id, binding, operation_id, owner, epoch
    receipt = dict(environment_id=environment_id, binding=binding, operation_id=operation_id,
                   owner=owner, maintenance_epoch=epoch, request_id=request_id,
                   request=request, request_sha256=request_hash, step_kind=step_kind)
    _encoded(receipt)  # Reject oversized audit input before registering any intent.
    verify_target(context=context, namespace=meta['namespace'], cluster_uid=cluster_uid,
                  namespace_uid=namespace_uid)
    step_id = m.start_step(*owned, step_kind, request_id)
    receipt['step_id'] = step_id
    try:
        _save(directory / ('workload-' + step_id + '-request.json'), receipt)
        _check_running(owned, step_id)
        result = subprocess.run([
            'kubectl', '--context', context, '--namespace', request['namespace'], '--request-timeout=45s',
            'patch', request['kind'], request['name'], '--type=json',
            '--patch', json.dumps(patch, separators=(',', ':')), '--output=json',
        ], shell=False, capture_output=True, text=True, timeout=60, check=False)
        if result.returncode != 0 or len(result.stdout) > 2 * 1024 * 1024:
            raise RuntimeError('Patch response unavailable')
        obj = json.loads(result.stdout)
        observed = obj.get('metadata', {})
        if (obj.get('kind') != request['kind'] or observed.get('namespace') != request['namespace']
                or observed.get('name') != request['name'] or observed.get('uid') != uid
                or not isinstance(observed.get('resourceVersion'), str)
                or not observed['resourceVersion']):
            raise RuntimeError('Patch response identity mismatch')
        fields = {change['path']: _field(obj, change['path']) for change in patch[2:]}
        if any(type(fields[c['path']]) is not type(c['value']) or fields[c['path']] != c['value']
               for c in patch[2:]):
            raise RuntimeError('Patch response fields mismatch')
        # Keep no raw metadata, environment variables, pod spec, stdout or stderr.
        summary = dict(step_id=step_id, maintenance_epoch=epoch, request_sha256=request_hash,
                       kind=request['kind'], namespace=request['namespace'], name=request['name'],
                       uid=uid, resource_version=observed['resourceVersion'], fields=fields,
                       status='PATCH_CONFIRMED', rollout_verified=False)
        digest = _save(directory / ('workload-' + step_id + '-result.json'), summary)
        evidence = 'workload:' + step_id + ':sha256:' + digest
        m.finish_step(*owned, step_id, evidence)
        return dict(status='PATCH_CONFIRMED', step_id=step_id, evidence_ref=evidence,
                    request_sha256=request_hash, rollout_verified=False)
    except Exception:
        try:
            m.mark_reconcile(*owned, 'Conditional patch uncertain; inspect retained request and cluster; do not replay')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Workload step requires reconciliation; do not replay') from None
