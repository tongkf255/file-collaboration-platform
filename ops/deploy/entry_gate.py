"""First-activation HTTPS gate. Pure manifest/patch generation, no cluster I/O.

Opening this gate is an external maintenance step, never an automatic finally
action. A successful patch does not prove the new Pod is serving the config.
"""
import hashlib
import copy

from ops.deploy.workloads import identity


CONFIG = """worker_processes auto;
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events { worker_connections 256; }
http {
  access_log off;
  server_tokens off;
  client_body_temp_path /tmp/client;
  proxy_temp_path /tmp/proxy;
  fastcgi_temp_path /tmp/fastcgi;
  uwsgi_temp_path /tmp/uwsgi;
  scgi_temp_path /tmp/scgi;
  server {
    listen 8443 ssl;
    server_name localhost;
    ssl_certificate /run/web-tls/tls.crt;
    ssl_certificate_key /run/web-tls/tls.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    charset utf-8;
    add_header Cache-Control "no-store" always;
    add_header Retry-After "60" always;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    location = /healthz { return 200 'ready\\n'; }
    location = /api {
      default_type application/json;
      return 503 '{"code":"maintenance","message":"维护中，请稍后重试。"}';
    }
    location ^~ /api/ {
      default_type application/json;
      return 503 '{"code":"maintenance","message":"维护中，请稍后重试。"}';
    }
    location / {
      default_type text/html;
      return 503 '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>维护中</title><body><main><h1>维护中</h1><p>服务正在维护，请稍后重试。</p></main></body></html>';
    }
  }
}
"""
NAME = "file-platform-entry-gate-" + hashlib.sha256(CONFIG.encode()).hexdigest()[:16]
VOLUME = "maintenance-entry"
MOUNT = dict(name=VOLUME, mountPath="/etc/nginx/nginx.conf", subPath="nginx.conf", readOnly=True)
SOURCE = dict(name=VOLUME, configMap=dict(name=NAME, items=[dict(key="nginx.conf", path="nginx.conf")]))


def config_map(namespace):
    # Reuse the workload namespace boundary without accepting arbitrary targets.
    import re
    if namespace != "file-platform" and not re.fullmatch(r"auth-check-[a-f0-9]{8}", namespace):
        raise ValueError("Unsupported gate namespace")
    return dict(apiVersion="v1", kind="ConfigMap", metadata=dict(name=NAME, namespace=namespace),
                immutable=True, data={"nginx.conf": CONFIG})


def gate_patch(snapshot, uid, version, *, close):
    """Conditional add/remove of exactly this gate; never replace other mounts."""
    _, patch = identity(snapshot, uid, version)
    if snapshot["metadata"]["name"] != "file-platform-web" or type(close) is not bool:
        raise ValueError("Explicit web gate action required")
    spec = snapshot["spec"]
    strategy = spec.get('strategy', {})
    rolling = strategy in (
        dict(type='RollingUpdate', rollingUpdate=dict(maxSurge='25%', maxUnavailable='25%')),
        dict(type='RollingUpdate', rollingUpdate=dict(maxSurge=1, maxUnavailable=0)))
    if (strategy != {'type': 'Recreate'} and not (close and rolling)) or spec.get("replicas") != 1:
        raise ValueError("Single Recreate private entry required")
    pod = spec["template"]["spec"]
    containers = pod.get("containers", [])
    if len(containers) != 1 or containers[0].get("name") != "web":
        raise ValueError("Unexpected web container")
    if containers[0].get("command") or containers[0].get("args"):
        raise ValueError("Unreviewed web command could bypass maintenance config")
    if rolling:
        if pod.get('hostNetwork') or any(port.get('hostPort') for port in containers[0].get('ports', [])):
            raise ValueError('Rolling host-port entry requires separate reconciliation')
        # Stop the old serving Pod before installing the maintenance gate. The
        # original strategy is retained in the caller's durable snapshot.
        patch.append(dict(op='replace', path='/spec/strategy', value=dict(type='Recreate')))
    mounts = containers[0].get("volumeMounts", [])
    volumes = pod.get("volumes", [])
    if not isinstance(mounts, list) or not isinstance(volumes, list):
        raise ValueError("Unexpected web mounts")
    bound = [v for v in volumes if v.get("name") == VOLUME]
    mounted = [m for m in mounts if m.get("name") == VOLUME
               or m.get("mountPath") in ("/etc", "/etc/nginx", "/etc/nginx/nginx.conf")]
    if close:
        if bound or mounted:
            raise ValueError("Existing gate/config mount requires reconciliation")
        new_mounts, new_volumes = [*mounts, copy.deepcopy(MOUNT)], [*volumes, copy.deepcopy(SOURCE)]
    else:
        normalized = copy.deepcopy(bound)
        for volume in normalized:
            config = volume.get("configMap", {})
            # Kubernetes defaults omitted ConfigMap mode to decimal 420 (0644).
            # Accept only that known default; retain all other identity checks.
            if config.get("defaultMode") == 0o644:
                config.pop("defaultMode")
        if normalized != [SOURCE] or mounted != [MOUNT]:
            raise ValueError("Gate identity differs; retain maintenance")
        new_mounts = [m for m in mounts if m != MOUNT]
        new_volumes = [v for v in volumes if v.get("name") != VOLUME]
    for path, present, value in (
        ("/spec/template/spec/containers/0/volumeMounts", "volumeMounts" in containers[0], new_mounts),
        ("/spec/template/spec/volumes", "volumes" in pod, new_volumes),
    ):
        patch.append(dict(op="replace" if present else "add", path=path, value=value))
    return patch
