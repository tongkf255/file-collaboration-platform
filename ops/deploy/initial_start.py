"""Start one prepared writer under FROZEN ownership; never opens maintenance.

Trusted caller must first isolate legacy processes and install/verify privileges
and scheduling. This library does not do those steps, migrate, retry, open traffic
or attest business health. Use only protected target configuration and kubeconfig.
"""
import copy
import hashlib
import math
from pathlib import Path
import re

from sqlalchemy.exc import SQLAlchemyError
from file_platform import maintenance as m
from file_platform.jobs import resource_binding
from ops.deploy.initial_action_lock import serialized
from ops.deploy.release_component import database_state
from ops.deploy.workloads import activation_start_patch
from ops.deploy.workload_step import run_workload_step, _save, _check_running
from ops.deploy.rollout import wait_rollout


@serialized
def run_initial_start(engine, environment_id, binding, operation_id, owner, epoch, *,
        request_id, directory, resource_config, context, cluster_uid, namespace_uid,
        snapshot, image, rollout_timeout=300):
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', request_id):
        raise ValueError('Bounded startup request identity required')
    if (type(rollout_timeout) not in (int, float) or not math.isfinite(rollout_timeout)
            or not 0 < rollout_timeout <= 600):
        raise ValueError('Bounded rollout timeout required')
    directory = Path(directory).resolve()
    snapshot = copy.deepcopy(snapshot)
    meta = snapshot.get('metadata', {})
    if (not directory.is_dir() or resource_config.get('JOBS_ENVIRONMENT_ID') != environment_id
            or resource_config.get('POD_NAMESPACE') != meta.get('namespace')
            or resource_binding(resource_config) != binding):
        raise ValueError('Private durable directory and matching resource binding required')
    patch = activation_start_patch(snapshot, meta.get('uid'), meta.get('resourceVersion'),
                                   image, environment_id, binding)
    owned = engine, environment_id, binding, operation_id, owner, epoch
    observed = database_state(owned)
    # This first-start implementation targets the reviewed 0007 / task-format-1
    # candidate. Future formats require separate verification and code changes.
    if observed['db_revision'] != '0007_maintenance' or not set(observed['retained_task_formats']) <= {'1'}:
        raise ValueError('Initial M4 schema and retained task formats required')
    expected = copy.deepcopy(snapshot)
    replicas = patch[-1]['value']
    expected['spec']['replicas'] = replicas
    target = dict(context=context, cluster_uid=cluster_uid, namespace_uid=namespace_uid)
    record = dict(environment_id=environment_id, binding=binding, operation_id=operation_id,
        owner=owner, maintenance_epoch=epoch, request_id=request_id, component=meta['name'],
        uid=meta['uid'], resource_version=meta['resourceVersion'], image=image, replicas=replicas,
        target=target, observed=observed)
    key = hashlib.sha256((operation_id + ':' + request_id).encode()).hexdigest()
    intent = directory / ('initial-start-' + key + '-intent.json')
    if intent.exists():
        raise ValueError('Existing startup intent requires reconciliation; no replay')
    _save(intent, record)
    try:
        m.heartbeat(*owned)
        patched = run_workload_step(*owned, request_id=request_id+'-scale', directory=directory,
            resource_config=resource_config, **target, snapshot=snapshot, uid=meta['uid'],
            version=meta['resourceVersion'], replicas=replicas)
        step = m.start_step(*owned, 'publish', request_id+'-rollout')
        m.heartbeat(*owned, ttl=900)
        result = wait_rollout(expected, context=context, timeout=rollout_timeout,
            check_owner=lambda: _check_running(owned, step))
        if database_state(owned) != observed:
            raise RuntimeError('Database state changed during startup')
        summary = dict(record, patch_evidence=patched['evidence_ref'], rollout=result,
                       status='GUARDED_START_CONFIRMED', business_verified=False)
        digest = _save(directory / ('initial-start-' + key + '-result.json'), summary)
        evidence = 'initial-start:' + step + ':sha256:' + digest
        m.finish_step(*owned, step, evidence)
        return dict(status='GUARDED_START_CONFIRMED', component=meta['name'],
                    rollout_verified=True, business_verified=False, evidence_ref=evidence)
    except Exception:
        try:
            m.mark_reconcile(*owned, 'Initial startup incomplete; reconcile live objects and retained intent; no replay')
        except (m.MaintenanceError, SQLAlchemyError):
            pass
        raise RuntimeError('Initial startup requires reconciliation; keep maintenance closed') from None
