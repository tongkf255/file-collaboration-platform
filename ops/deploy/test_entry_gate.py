import copy
import pytest
from ops.deploy import entry_gate as g


def web():
    return dict(kind="Deployment", metadata=dict(name="file-platform-web",
        namespace="file-platform", uid="original", resourceVersion="7"),
        spec=dict(replicas=1, strategy=dict(type="Recreate"),
            template=dict(spec=dict(containers=[dict(name="web", image="unchanged",
                volumeMounts=[dict(name="tls", mountPath="/run/web-tls", readOnly=True)])],
                volumes=[dict(name="tls", secret=dict(secretName="web-tls"))]))))


def apply_lists(obj, patch):
    result = copy.deepcopy(obj)
    result["spec"]["template"]["spec"]["containers"][0]["volumeMounts"] = patch[-2]["value"]
    result["spec"]["template"]["spec"]["volumes"] = patch[-1]["value"]
    return result


def test_close_and_open_preserve_image_tls_and_fence_current_identity():
    original = web()
    patch = g.gate_patch(original, "original", "7", close=True)
    assert patch[:2] == [
        dict(op="test", path="/metadata/uid", value="original"),
        dict(op="test", path="/metadata/resourceVersion", value="7")]
    closed = apply_lists(original, patch)
    assert original == web()
    with pytest.raises(ValueError, match="reconciliation"):
        g.gate_patch(closed, "original", "7", close=True)
    opened = apply_lists(closed, g.gate_patch(closed, "original", "7", close=False))
    assert opened == original


def test_rolling_web_closes_with_temporary_recreate_in_same_patch():
    obj = web()
    obj['spec']['strategy'] = dict(type='RollingUpdate', rollingUpdate=dict(maxSurge='25%', maxUnavailable='25%'))
    patch = g.gate_patch(obj, 'original', '7', close=True)
    assert patch[2] == dict(op='replace', path='/spec/strategy', value=dict(type='Recreate'))
    assert obj['spec']['strategy']['type'] == 'RollingUpdate'


@pytest.mark.parametrize("field,value", [("uid","recreated"),("resourceVersion","8"),
    ("namespace","kube-system"),("name","file-platform-api")])
def test_wrong_identity_refuses_mutation(field, value):
    obj=web(); obj["metadata"][field]=value
    with pytest.raises(ValueError):
        g.gate_patch(obj,"original","7",close=True)


@pytest.mark.parametrize("change", ["replicas","strategy","container","mount","volume","parent-mount"])
def test_unreviewed_layout_refused(change):
    obj=web(); pod=obj["spec"]["template"]["spec"]
    if change=="replicas": obj["spec"]["replicas"]=2
    if change=="strategy": obj["spec"]["strategy"]["type"]="RollingUpdate"
    if change=="container": pod["containers"].append(dict(name="sidecar"))
    if change in ("mount","parent-mount"):
        pod["containers"][0]["volumeMounts"].append(dict(name="other",
            mountPath="/etc/nginx/nginx.conf" if change=="mount" else "/etc/nginx"))
    if change=="volume": pod["volumes"].append(dict(name=g.VOLUME,emptyDir={}))
    with pytest.raises(ValueError):
        g.gate_patch(obj,"original","7",close=True)


def test_open_refuses_absent_or_retargeted_gate():
    with pytest.raises(ValueError): g.gate_patch(web(),"original","7",close=False)
    closed=apply_lists(web(),g.gate_patch(web(),"original","7",close=True))
    closed["spec"]["template"]["spec"]["volumes"][-1]=dict(name=g.VOLUME,configMap=dict(name="other"))
    with pytest.raises(ValueError,match="identity"):
        g.gate_patch(closed,"original","7",close=False)


def test_namespace_and_immutable_content():
    assert g.config_map("auth-check-12345678")["immutable"] is True
    assert g.config_map("file-platform")["data"]["nginx.conf"] == g.CONFIG
    with pytest.raises(ValueError): g.config_map("default")


@pytest.mark.parametrize("mode,accepted", [(0o644,True),(0o600,False),(0o777,False)])
def test_api_default_mode_is_accepted_but_changes_are_not(mode, accepted):
    closed=apply_lists(web(),g.gate_patch(web(),"original","7",close=True))
    closed["spec"]["template"]["spec"]["volumes"][-1]["configMap"]["defaultMode"]=mode
    if accepted:
        assert apply_lists(closed,g.gate_patch(closed,"original","7",close=False))==web()
    else:
        with pytest.raises(ValueError): g.gate_patch(closed,"original","7",close=False)


@pytest.mark.parametrize("field,value", [("command",["sh","-c","nginx -c /tmp/other"]),
    ("args",["-c","/tmp/business.conf"])])
def test_command_override_cannot_bypass_gate(field,value):
    obj=web();obj["spec"]["template"]["spec"]["containers"][0][field]=value
    with pytest.raises(ValueError,match="bypass"):
        g.gate_patch(obj,"original","7",close=True)
