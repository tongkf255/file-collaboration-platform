"""One compatible application image transition under existing FROZEN ownership.

Trusted callers supply immutable manifests, verified compatibility reports,
protected kubeconfig/UID configuration and a private durable journal directory.
No migration, replica/strategy change, business probe or reopening is performed.
"""
import copy
import hashlib
import math
from pathlib import Path
import re

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.models import ImageJob
from file_platform.jobs import resource_binding
from ops.deploy.initial_action_lock import serialized
from ops.deploy.release import preflight, manifest_hash
from ops.deploy import workloads
from ops.deploy.workload_step import run_workload_step, _save, _check_running
from ops.deploy.rollout import wait_rollout

COMPONENTS = {'file-platform-api': 'api', 'file-platform-web': 'frontend',
              'file-platform-worker': 'worker', 'file-platform-dispatcher': 'worker'}


def database_state(owned):
    engine, environment, binding, operation, owner, epoch = owned
    with m._transaction(engine) as conn:
        control = m._owned(conn, environment, binding, operation, owner, epoch)
        if control['state'] != 'FROZEN':
            raise m.MaintenanceError('Release requires frozen environment')
        revisions = list(conn.execute(text('SELECT version_num FROM alembic_version')).scalars())
        if len(revisions) != 1:
            raise ValueError('Exactly one database revision required')
        # Terminal jobs can remain retryable; include every retained job format.
        formats = list(conn.execute(select(ImageJob.task_schema_version).where(
            ImageJob.environment_id == environment).distinct()).scalars())
        if any(type(v) is not int or v < 1 for v in formats):
            raise ValueError('Invalid retained task format')
        return dict(db_revision=revisions[0], retained_task_formats=sorted(str(v) for v in formats))


@serialized
def run_release_component(engine, environment_id, binding, operation_id, owner, epoch, *,
        request_id, directory, resource_config, context, cluster_uid, namespace_uid,
        snapshot, current, candidate, verified_pairs, rollback=False, rollout_timeout=300):
    """Patch once and confirm rollout; never claim business or release completion."""
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', request_id):
        raise ValueError('Bounded component request identity required')
    if (type(rollout_timeout) not in (int, float) or not math.isfinite(rollout_timeout)
            or not 0 < rollout_timeout <= 600):
        raise ValueError('Bounded rollout timeout required')
    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise ValueError('Existing durable private directory required')
    snapshot, current, candidate, verified_pairs = copy.deepcopy((snapshot, current, candidate, verified_pairs))
    meta = snapshot.get('metadata', {})
    component = COMPONENTS.get(meta.get('name'))
    if (component is None or resource_config.get('JOBS_ENVIRONMENT_ID') != environment_id
            or resource_config.get('POD_NAMESPACE') != meta.get('namespace')
            or resource_binding(resource_config) != binding):
        raise ValueError('Application component and matching resource binding required')
    replicas = snapshot.get('spec', {}).get('replicas')
    if type(replicas) is not int or not 1 <= replicas <= workloads.WORKLOADS[meta['name']][2]:
        raise ValueError('Running application required; bootstrap uses a separate procedure')
    owned = engine, environment_id, binding, operation_id, owner, epoch
    observed = database_state(owned)
    preflight(candidate, current, **observed, verified_pairs=verified_pairs, rollback=rollback)
    image = candidate['images'][component]
    patch = workloads.image_patch(snapshot, meta.get('uid'), meta.get('resourceVersion'), image)
    expected = copy.deepcopy(snapshot)
    for change in patch[2:]:
        parts = change['path'].strip('/').split('/')
        before, after = snapshot, expected
        for part in parts[:-1]:
            before = before[int(part)] if isinstance(before, list) else before[part]
            after = after[int(part)] if isinstance(after, list) else after[part]
        if before[parts[-1]] != current['images'][component]:
            raise ValueError('Observed component does not match current release')
        after[parts[-1]] = change['value']
    identity = dict(context=context, cluster_uid=cluster_uid, namespace_uid=namespace_uid)
    record = dict(environment_id=environment_id, binding=binding, operation_id=operation_id,
        owner=owner, maintenance_epoch=epoch, request_id=request_id, component=meta['name'],
        uid=meta['uid'], resource_version=meta['resourceVersion'], target=identity, rollback=rollback,
        from_manifest_sha256=manifest_hash(current), to_manifest_sha256=manifest_hash(candidate),
        compatibility_sha256=manifest_hash(verified_pairs), observed=observed, image=image)
    key = hashlib.sha256((operation_id + ':' + request_id).encode()).hexdigest()
    intent = directory / ('component-' + key + '-intent.json')
    if intent.exists():
        raise ValueError('Existing component intent requires reconciliation; no replay')
    # Exclusive durable intent covers the gap between the patch and rollout steps.
    _save(intent, record)
    try:
        kind = 'rollback' if rollback else 'publish'
        m.heartbeat(*owned)
        patched = run_workload_step(*owned, request_id=request_id+'-patch', directory=directory,
            resource_config=resource_config, **identity, snapshot=snapshot, uid=meta['uid'],
            version=meta['resourceVersion'], image=image, step_kind=kind)
        step = m.start_step(*owned, kind, request_id+'-rollout')
        m.heartbeat(*owned, ttl=900)
        result = wait_rollout(expected, context=context, timeout=rollout_timeout,
            check_owner=lambda: _check_running(owned, step))
        if database_state(owned) != observed:
            raise RuntimeError('Database or task format changed during rollout')
        summary = dict(record, patch_evidence=patched['evidence_ref'], rollout=result,
                       status='COMPONENT_ROLLOUT_CONFIRMED', business_verified=False)
        digest = _save(directory / ('component-' + key + '-result.json'), summary)
        evidence = 'component:' + step + ':sha256:' + digest
        m.finish_step(*owned, step, evidence)
        return dict(status='COMPONENT_ROLLOUT_CONFIRMED', component=meta['name'],
                    rollout_verified=True, business_verified=False, evidence_ref=evidence)
    except Exception:
        try:
            m.mark_reconcile(*owned, 'Component transition incomplete; reconcile retained intent, steps and live objects; no replay')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Component release requires reconciliation; no automatic retry or reopening') from None
