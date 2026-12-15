"""Read-only target identity check using a trusted, explicit kubectl context.

Expected UIDs come from trusted deployment configuration, never from the same
live query being verified. The kubeconfig must remain protected from mutation
for the duration of the calling operation.
"""
import json
import subprocess


def verify_target(*, context, namespace, cluster_uid, namespace_uid):
    if any(not isinstance(v, str) or not v.strip() or len(v) > 255
           for v in (context, namespace, cluster_uid, namespace_uid)):
        raise ValueError('Explicit cluster and namespace identities required')
    for name, uid in (('kube-system', cluster_uid), (namespace, namespace_uid)):
        result = subprocess.run(['kubectl', '--context', context, '--request-timeout=20s',
            'get', 'namespace', name, '--output=json'], shell=False,
            capture_output=True, text=True, timeout=30, check=False)
        if result.returncode or len(result.stdout) > 1024 * 1024:
            raise ValueError('Cluster target response unavailable')
        try:
            value = json.loads(result.stdout)
            meta = value['metadata']
            valid = value['kind'] == 'Namespace' and meta['name'] == name and meta['uid'] == uid
        except (ValueError, KeyError, TypeError):
            raise ValueError('Invalid cluster target response') from None
        if not valid:
            raise ValueError('Cluster or namespace identity mismatch')
