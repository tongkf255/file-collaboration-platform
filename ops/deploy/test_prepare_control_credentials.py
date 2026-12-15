import pytest
from ops.deploy.prepare_control_credentials import bootstrap_reference

def pod(items=None):
 s={'secretName':'mysql-auth'}
 if items is not None:s['items']=items
 return {'spec':{'containers':[{'name':'mysql','volumeMounts':[{'name':'auth','mountPath':'/run/mysql-auth'}]}],'volumes':[{'name':'auth','secret':s}]}}

def test_default_key():assert bootstrap_reference(pod())==('mysql-auth','root-password')
def test_explicit_key():assert bootstrap_reference(pod([{'key':'root','path':'root-password'}]))==('mysql-auth','root')
@pytest.mark.parametrize('items',[[],[{'key':'app','path':'app-password'}],[{'key':'a','path':'root-password'},{'key':'b','path':'root-password'}]])
def test_ambiguous_or_missing_key(items):
 with pytest.raises(ValueError):bootstrap_reference(pod(items))
def test_subpath_refused():
 p=pod();p['spec']['containers'][0]['volumeMounts'][0]['subPath']='other'
 with pytest.raises(ValueError):bootstrap_reference(p)
