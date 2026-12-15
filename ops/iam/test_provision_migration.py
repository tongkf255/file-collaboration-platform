import base64
import json
import pytest
from ops.iam import provision_migration as p


def fake(monkeypatch, *, revision="0006_image_jobs",partial="0",bad_grant=None,
         exists=False,secret=None,login=True,partial_revokes="0"):
    calls=[]
    def execute(args,data=None):
        calls.append((args,data))
        assert args[:3]==["kubectl","--context","trusted"]
        if data and data.startswith(b"SELECT "):
            query=data.decode()
            if "version_num" in query:return revision.encode()
            if "information_schema.tables" in query:return partial.encode()
            if "@@GLOBAL.partial_revokes" in query:return partial_revokes.encode()
            if bad_grant and bad_grant in query:return b"1"
            if "FROM mysql.user" in query and "Host='%'" in query:return b"1" if exists else b"0"
            return b"0"
        if "get" in args:return b"" if secret is None else json.dumps(secret).encode()
        if data and data.startswith(b"MYSQL_PWD"):return b"1" if login else b""
        return b""
    monkeypatch.setattr(p,"run",execute)
    return calls


def managed_secret():
    return dict(type="Opaque",metadata=dict(labels={"file-platform/identity":"filemigrate"}),
                data=dict(password=base64.b64encode(b"a"*64).decode()))


def test_disposable_mysql_test_pod_keeps_scoped_grants(monkeypatch):
    calls=fake(monkeypatch)
    p.provision('trusted','auth-check-aabbccdd','test_auth','mysql-test')
    assert all(args[args.index('exec')+2]=='mysql-test' for args,_ in calls if 'exec' in args)
    assert any(data and b'ON `test\\_auth`.*' in data for _,data in calls)


def test_formal_namespace_cannot_use_test_pod(monkeypatch):
    calls=fake(monkeypatch)
    with pytest.raises(ValueError):p.provision('trusted','file-platform','file_platform','mysql-test')
    assert not calls


@pytest.mark.parametrize("revision,partial",[("0007_maintenance","0"),("0006_image_jobs","1")])
def test_wrong_schema_never_mutates(monkeypatch,revision,partial):
    calls=fake(monkeypatch,revision=revision,partial=partial)
    with pytest.raises(RuntimeError):p.provision("trusted")
    assert all(data.startswith(b"SELECT ") for _,data in calls)


@pytest.mark.parametrize("bad",["USER_PRIVILEGES","SCHEMA_PRIVILEGES","TABLE_PRIVILEGES",
    "COLUMN_PRIVILEGES","role_edges","procs_priv","proxies_priv","Host<>'%'"])
def test_broad_existing_identity_refused(monkeypatch,bad):
    calls=fake(monkeypatch,bad_grant=bad)
    with pytest.raises(RuntimeError,match="unreviewed"):p.provision("trusted")
    assert all(data.startswith(b"SELECT ") for _,data in calls)


def test_missing_managed_secret_never_resets_existing_user(monkeypatch):
    calls=fake(monkeypatch,exists=True)
    with pytest.raises(RuntimeError,match="reset forbidden"):p.provision("trusted")
    assert all(not data or data.startswith(b"SELECT ") for _,data in calls)


def test_secret_is_created_before_user_and_grants_are_database_scoped(monkeypatch):
    calls=fake(monkeypatch)
    assert p.provision("trusted")["migration_executed"] is False
    create_secret=next(i for i,(args,_) in enumerate(calls) if "create" in args)
    create_user=next(i for i,(_,data) in enumerate(calls) if data and data.startswith(b"CREATE USER"))
    grant=next(data for _,data in calls if data and data.startswith(b"GRANT"))
    assert create_secret<create_user
    assert b"ON `file\\_platform`.*" in grant
    assert all(x not in grant for x in (b"GRANT OPTION",b"DELETE",b"DROP",b"SUPER"))
    assert b"a"*64 not in " ".join(calls[-1][0]).encode()


def test_managed_existing_user_is_not_recreated_or_reset(monkeypatch):
    calls=fake(monkeypatch,exists=True,secret=managed_secret())
    p.provision("trusted")
    assert not any(data and data.startswith((b"CREATE USER",b"ALTER USER")) for _,data in calls)


def test_wrong_existing_secret_refused_before_grants(monkeypatch):
    secret=managed_secret();secret["metadata"]["labels"]={}
    calls=fake(monkeypatch,exists=True,secret=secret)
    with pytest.raises(RuntimeError,match="Unmanaged"):p.provision("trusted")
    assert not any(data and data.startswith(b"GRANT") for _,data in calls)


def test_failed_credential_check_does_not_retry_or_reset(monkeypatch):
    calls=fake(monkeypatch,exists=True,secret=managed_secret(),login=False)
    with pytest.raises(RuntimeError,match="verification failed"):p.provision("trusted")
    assert sum(bool(data and data.startswith(b"MYSQL_PWD")) for _,data in calls)==1
    assert not any(data and data.startswith(b"ALTER USER") for _,data in calls)


@pytest.mark.parametrize("namespace,database,pod",[("default","file_platform","mysql-0"),
    ("file-platform","mysql","mysql-0"),("auth-check-12345678","test_auth","other")])
def test_unreviewed_target_has_no_io(monkeypatch,namespace,database,pod):
    calls=fake(monkeypatch)
    with pytest.raises(ValueError):p.provision("trusted",namespace,database,pod)
    assert calls==[]

@pytest.mark.parametrize('mode,target', [('0', r'file\_platform'), ('1','file_platform')])
def test_database_grant_semantics_match_server_setting(monkeypatch,mode,target):
    calls=fake(monkeypatch,partial_revokes=mode)
    p.provision('trusted')
    grant=next(data.decode() for _,data in calls if data and data.startswith(b'GRANT'))
    assert 'ON `'+target+'`.*' in grant
    check=next(data.decode() for _,data in calls if data and b'SCHEMA_PRIVILEGES' in data)
    assert target.encode().hex() in check
    assert 'CAST(TABLE_SCHEMA AS BINARY)<>0x' in check


def test_unknown_semantics_prevents_mutations(monkeypatch):
    calls=fake(monkeypatch,partial_revokes='unknown')
    with pytest.raises(RuntimeError,match='semantics'):p.provision('trusted')
    assert all(data and data.startswith(b'SELECT ') for _,data in calls)
