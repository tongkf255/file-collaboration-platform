import pytest
from ops.iam import upgrade_migration as p
from ops.iam.test_provision_migration import fake, managed_secret


def setup(monkeypatch, **kw):
    # Reuse the initial provisioner's transport fake against this module.
    from ops.iam import provision_migration as initial
    calls = fake(monkeypatch, revision=kw.pop('revision', '0007_maintenance'),
                 exists=kw.pop('exists', True), secret=kw.pop('secret', managed_secret()), **kw)
    monkeypatch.setattr(p, 'run', initial.run)
    return calls


@pytest.mark.parametrize('revision', ['0007_maintenance', '0008_file_actions'])
def test_only_exact_table_granted_and_repeat_safe(monkeypatch, revision):
    calls = setup(monkeypatch, revision=revision)
    for _ in range(2):
        assert p.upgrade('trusted')['migration_executed'] is False
    writes = [data for _, data in calls if data and not data.startswith((b'SELECT ', b'MYSQL_PWD'))]
    assert writes == [b"GRANT DELETE ON `file_platform`.`role_permissions` TO 'filemigrate'@'%';"] * 2
    audit = next(data for _,data in calls if data and b'TABLE_PRIVILEGES' in data)
    assert b"PRIVILEGE_TYPE<>'DELETE'" in audit
    assert b"IS_GRANTABLE<>'NO'" in audit
    assert b'role_permissions'.hex().encode() in audit


@pytest.mark.parametrize('bad', ['USER_PRIVILEGES', 'SCHEMA_PRIVILEGES', 'TABLE_PRIVILEGES',
    'COLUMN_PRIVILEGES', 'role_edges', 'procs_priv', 'proxies_priv', "Host<>'%'"])
def test_broad_grants_refused(monkeypatch, bad):
    calls = setup(monkeypatch, bad_grant=bad)
    with pytest.raises(RuntimeError, match='unreviewed'):
        p.upgrade('trusted')
    assert not any(data and data.startswith(b'GRANT') for _, data in calls)


@pytest.mark.parametrize('kwargs', [dict(revision='0006_image_jobs'), dict(exists=False),
    dict(secret=None), dict(login=False)])
def test_invalid_preconditions_never_mutate(monkeypatch, kwargs):
    calls = setup(monkeypatch, **kwargs)
    with pytest.raises(RuntimeError):
        p.upgrade('trusted')
    assert not any(data and data.startswith(b'GRANT') for _, data in calls)


def test_isolated_target_is_literal_table_scope(monkeypatch):
    calls = setup(monkeypatch)
    p.upgrade('trusted', 'auth-check-aabbccdd', 'test_auth', 'mysql-test')
    assert any(data == b"GRANT DELETE ON `test_auth`.`role_permissions` TO 'filemigrate'@'%';" for _,data in calls)


def test_invalid_target_has_no_io(monkeypatch):
    calls = setup(monkeypatch)
    with pytest.raises(ValueError):
        p.upgrade('trusted', 'file-platform', 'mysql', 'mysql-0')
    assert not calls

@pytest.mark.parametrize('change', ['label', 'encoding', 'type'])
def test_unmanaged_secret_never_mutates(monkeypatch, change):
    secret = managed_secret()
    if change == 'label':
        secret['metadata']['labels'] = {}
    elif change == 'encoding':
        secret['data']['password'] = 'YQ=='
    else:
        secret['type'] = 'other'
    calls = setup(monkeypatch, secret=secret)
    with pytest.raises(RuntimeError):
        p.upgrade('trusted')
    assert not any(data and data.startswith(b'GRANT') for _, data in calls)
