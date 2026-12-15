"""Read-only rollout check of reviewed release templates, never reopening.

Snapshots must be protected expectations from the reviewed deployment, not
uncritically copied live objects. Caller holds the operation lock and supplies
a live SQL identity/ownership check. HTTP, backup and schedules are separate.
"""
import copy
from ops.deploy.cluster_target import verify_target
from ops.deploy.release import validate_manifest, manifest_hash
from ops.deploy.rollout import wait_rollout


def inspect_opening_components(*,manifest,snapshots,context,namespace,cluster_uid,
                               namespace_uid,check_owner):
    manifest,snapshots=copy.deepcopy((manifest,snapshots))
    validate_manifest(manifest)
    if not callable(check_owner) or not isinstance(snapshots,dict) or set(snapshots)!={'api','worker','dispatcher','web'}:
        raise ValueError('Four reviewed component templates and live ownership check required')
    for role,obj in snapshots.items():
        meta=obj.get('metadata',{});spec=obj.get('spec',{})
        expected=manifest['images']['frontend' if role=='web' else 'api']
        containers=spec.get('template',{}).get('spec',{}).get('containers',[])
        if (meta.get('namespace')!=namespace or meta.get('name')!='file-platform-'+role
                or not isinstance(meta.get('uid'),str) or not meta['uid']
                or type(spec.get('replicas')) is not int or spec['replicas']!=(2 if role=='api' else 1)
                or len(containers)!=1 or containers[0].get('name')!=role or containers[0].get('image')!=expected):
            raise ValueError('Reviewed component does not match release')
        for container in spec.get('template',{}).get('spec',{}).get('initContainers',[]):
            if container.get('image')!=expected:raise ValueError('Initialization image differs from release')
    target=dict(context=context,namespace=namespace,cluster_uid=cluster_uid,namespace_uid=namespace_uid)
    check_owner();verify_target(**target)
    result={}
    for role,obj in snapshots.items():
        check_owner()
        result[role]=wait_rollout(obj,context=context,timeout=60,check_owner=check_owner)
    verify_target(**target);check_owner()
    return dict(status='OPENING_COMPONENTS_OBSERVED',manifest_sha256=manifest_hash(manifest),
                rollouts=result,business_verified=False,opening_authorized=False)
