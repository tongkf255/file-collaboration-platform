"""Control-node bootstrap isolation. No migration, automatic retry or reopening.

The caller must announce the maintenance window first. This only establishes
the external boundary; initial activation still independently verifies it.
"""
import json
from pathlib import Path
import ssl
import subprocess
import time
import urllib.error
import urllib.request

from file_platform.maintenance_activation import _save
from ops.deploy.activation_collector import ActivationCollector
from ops.deploy.initial_activation_cli import private_directory
from ops.deploy import entry_gate, workloads
from ops.deploy.initial_action_lock import serialized


def _command(args):
    result=subprocess.run(args,capture_output=True,text=True,timeout=180,check=False)
    if result.returncode:
        raise RuntimeError("Isolation action uncertain; retain intent and inspect current state")
    return result.stdout


def _entry_probe(certificate):
    return _retry_transport(_entry_probe_once, certificate)


def _retry_transport(probe, certificate):
    # The managed private forward reconnects after its old Pod exits. Retry only
    # read-only transport failures; an unexpected HTTP response still fails.
    deadline = time.monotonic() + 30
    while True:
        try:
            return probe(certificate)
        except urllib.error.URLError as error:
            if isinstance(error.reason, ssl.SSLCertVerificationError) or time.monotonic() >= deadline:
                raise
            time.sleep(1)


def _entry_probe_once(certificate):
    context=ssl.create_default_context(cadata=certificate)
    for path,expected in (("/",503),("/api/v1/auth/me",503),("/healthz",200)):
        try:
            response=urllib.request.urlopen("https://localhost:18443"+path,context=context,timeout=10)
        except urllib.error.HTTPError as error:
            response=error
        with response:
            body=response.read(8192)
            if response.status!=expected:
                raise RuntimeError("Maintenance entry not confirmed")
            if expected==503 and response.headers.get("Retry-After")!="60":
                raise RuntimeError("Maintenance response missing")
            if path.startswith("/api/") and json.loads(body).get("code")!="maintenance":
                raise RuntimeError("Maintenance API response mismatch")


@serialized
def isolate(collector, *, journal_directory, certificate):
    if not isinstance(collector,ActivationCollector) or collector.namespace!="file-platform":
        raise ValueError("Live formal activation collector required")
    directory=Path(journal_directory)
    private_directory(directory)
    environment=collector.resources["JOBS_ENVIRONMENT_ID"]
    import re
    if not re.fullmatch(r"[a-z0-9-]{1,64}",environment):
        raise ValueError("Invalid environment")
    intent=directory/("initial-isolation-"+environment+".json")
    if intent.exists():
        raise ValueError("Existing isolation intent requires reconciliation")
    # Validate PEM before any mutation, then collect fresh target observations.
    ssl.create_default_context(cadata=certificate)
    report=collector.collect()
    db=report["database"]
    if (report["cluster_namespace_uid"]!=collector.cluster_uid
            or db["schema_revision"]!="0006_image_jobs"
            or db["environments"]!=[dict(id=environment,binding=collector.binding,recovery_mode=0)]):
        raise ValueError("Initial isolation target mismatch")
    if any(db[k]!=0 for k in ("transactions","uploads","objects","running_jobs",
            "uncertain_attempts","downloads","cleanup_history")):
        raise ValueError("Legacy activity must finish before maintenance")
    units=[dict(line.split("=",1) for line in block.splitlines() if "=" in line)
           for block in report["backup_units"].strip().split("\n\n")]
    service=[u for u in units if u.get("Id")=="file-platform-backup.service"]
    if len(service)!=1 or service[0].get("ActiveState")!="inactive" or service[0].get("MainPID")!="0":
        raise ValueError("Wait for the running backup; do not terminate it")
    objects={x["metadata"]["name"]:x for x in report["cluster"]["deployments"]["items"]}
    cleaner=next(x for x in report["cluster"]["cronjobs"]["items"] if x["metadata"]["name"]=="file-platform-cleaner")
    if any(j.get("status",{}).get("active",0) or not (j.get("status",{}).get("succeeded",0)
            or j.get("status",{}).get("failed",0)) for j in report["cluster"]["jobs"]["items"]):
        raise ValueError("Wait for active Jobs; do not delete them")
    web=objects["file-platform-web"]
    gate=entry_gate.gate_patch(web,web["metadata"]["uid"],web["metadata"]["resourceVersion"],close=True)
    scales=[]
    for name in ("file-platform-api","file-platform-dispatcher","file-platform-worker"):
        obj=objects[name];meta=obj["metadata"]
        scales.append((name,workloads.scale_patch(obj,meta["uid"],meta["resourceVersion"],0)))
    meta=cleaner["metadata"]
    suspend=[dict(op="test",path="/metadata/uid",value=meta["uid"]),
        dict(op="test",path="/metadata/resourceVersion",value=meta["resourceVersion"]),
        dict(op="add",path="/spec/suspend",value=True)]
    _save(intent,dict(status="INTENT",environment=environment,operation=collector.operation_id,
        namespace_uid=collector.namespace_uid,cluster_uid=collector.cluster_uid,
        captured_at=report["captured_at"],workloads=objects,cleaner=cleaner))
    base=["kubectl","--context",collector.context,"--namespace",collector.namespace]
    def patch(kind,name,changes):
        _command([*base,"patch",kind,name,"--type=json","-p",json.dumps(changes)])
    # No service kill: an in-flight backup is allowed to finish, and the final
    # collector refuses activation if one appeared after the preflight.
    _command(["systemctl","stop","file-platform-backup.timer"])
    manifest=directory/("entry-gate-"+environment+".json")
    _save(manifest,entry_gate.config_map(collector.namespace))
    _command([*base,"create","-f",str(manifest)])
    patch("deployment","file-platform-web",gate)
    _command([*base,"rollout","status","deployment/file-platform-web","--timeout=150s"])
    _entry_probe(certificate)
    patch("cronjob","file-platform-cleaner",suspend)
    for name,changes in scales:
        patch("deployment",name,changes)
        _command([*base,"rollout","status","deployment/"+name,"--timeout=150s"])
    final=collector.collect()
    collector.quiesced_at=final["captured_at"]
    collector._isolation(final)
    _entry_probe(certificate)
    result=dict(status="ISOLATED_ONLY",operation_id=collector.operation_id,
        captured_at=final["captured_at"],activation_executed=False)
    _save(directory/("initial-isolation-"+environment+"-result.json"),result)
    return result
