"""Grant the existing migration identity DELETE only on role_permissions for 0008."""
import argparse
import base64
import json
import re

from ops.iam.provision_database import run

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "CREATE", "ALTER", "INDEX", "REFERENCES")
USER = "filemigrate"
SECRET = "mysql-migration-auth"


def upgrade(context, namespace="file-platform", database="file_platform", pod="mysql-0"):
    if not isinstance(context,str) or not context.strip():
        raise ValueError("Explicit kubectl context required")
    if (namespace, database, pod) != ("file-platform","file_platform","mysql-0"):
        if (not re.fullmatch(r"auth-check-[a-f0-9]{8}",namespace)
                or not re.fullmatch(r"test_[a-z0-9_]+",database) or pod not in ("mysql-0", "mysql-test")):
            raise ValueError("Unsupported migration target")
    def kube(*args,data=None):
        return run(["kubectl","--context",context,"-n",namespace,*args],data)
    def sql(query):
        return kube("exec","-i",pod,"--","sh","-ec",
            'MYSQL_PWD="$(cat /run/mysql-auth/root-password)" exec mysql --protocol=SOCKET -u root -N',
            data=query.encode()).decode().strip()
    if sql(f"SELECT version_num FROM `{database}`.alembic_version;") not in (
            "0007_maintenance", "0008_file_actions"):
        raise RuntimeError("Upgrade grant requires 0007 or 0008 schema")
    # Reject broad/foreign grants rather than silently inheriting them.
    partial_revokes=sql("SELECT @@GLOBAL.partial_revokes;")
    if partial_revokes not in ("0","1"):
        raise RuntimeError("Unknown database grant semantics")
    grant_database=database if partial_revokes=="1" else database.replace("_",r"\_")
    # Hex avoids SQL string escape/sql_mode ambiguity when comparing stored grants.
    stored_database="0x"+grant_database.encode().hex()
    grantee="CONCAT(CHAR(39),'filemigrate',CHAR(39),'@',CHAR(39),'%',CHAR(39))"
    allowed=",".join("'"+p+"'" for p in PRIVILEGES)
    queries=[
        f"SELECT COUNT(*) FROM information_schema.USER_PRIVILEGES WHERE GRANTEE={grantee} AND (PRIVILEGE_TYPE<>'USAGE' OR IS_GRANTABLE<>'NO');",
        f"SELECT COUNT(*) FROM information_schema.SCHEMA_PRIVILEGES WHERE GRANTEE={grantee} AND (CAST(TABLE_SCHEMA AS BINARY)<>{stored_database} OR PRIVILEGE_TYPE NOT IN ({allowed}) OR IS_GRANTABLE<>'NO');",
        f"SELECT COUNT(*) FROM information_schema.TABLE_PRIVILEGES WHERE GRANTEE={grantee} AND (CAST(TABLE_SCHEMA AS BINARY)<>0x{database.encode().hex()} OR CAST(TABLE_NAME AS BINARY)<>0x{b'role_permissions'.hex()} OR PRIVILEGE_TYPE<>'DELETE' OR IS_GRANTABLE<>'NO');",
        f"SELECT COUNT(*) FROM information_schema.COLUMN_PRIVILEGES WHERE GRANTEE={grantee};",
        "SELECT COUNT(*) FROM mysql.role_edges WHERE TO_USER='filemigrate' AND TO_HOST='%';",
        "SELECT COUNT(*) FROM mysql.procs_priv WHERE User='filemigrate' AND Host='%';",
        "SELECT COUNT(*) FROM mysql.proxies_priv WHERE User='filemigrate' AND Host='%';",
        "SELECT COUNT(*) FROM mysql.user WHERE User='filemigrate' AND Host<>'%';",
    ]
    if any(sql(q)!="0" for q in queries):
        raise RuntimeError("Existing migration identity has unreviewed grants or hosts")
    exists=sql("SELECT COUNT(*) FROM mysql.user WHERE User='filemigrate' AND Host='%';")=="1"
    if not exists:
        raise RuntimeError("Existing migration identity required; creation forbidden")
    raw=kube("get","secret",SECRET,"--ignore-not-found","-o","json")
    if raw.strip():
        obj=json.loads(raw)
        if (obj.get("type")!="Opaque" or obj.get("metadata",{}).get("labels",{}).get(
                "file-platform/identity")!=USER or set(obj.get("data",{}))!={"password"}):
            raise RuntimeError("Unmanaged migration secret")
        password=base64.b64decode(obj["data"]["password"],validate=True).decode()
    else:
        raise RuntimeError("Existing identity lacks managed secret; password reset forbidden")
    if not re.fullmatch(r"[a-f0-9]{64}",password):
        raise RuntimeError("Unexpected managed password encoding")
    # Test the managed credential without exposing it in argv or a file.
    probe=f"MYSQL_PWD='{password}' mysql --protocol=TCP -h127.0.0.1 -u {USER} -N -e 'SELECT 1'\n"
    if kube("exec","-i",pod,"--","sh","-s",data=probe.encode()).decode().strip()!="1":
        raise RuntimeError("Migration credential verification failed; do not reset")
    if sql("SELECT @@GLOBAL.partial_revokes;")!=partial_revokes:
        raise RuntimeError("Database grant semantics changed; reconcile before proceeding")
    # Table-level database names are literal, unlike schema-level wildcard grants.
    sql(f"GRANT DELETE ON `{database}`.`role_permissions` TO '{USER}'@'%';")
    return dict(status="UPGRADE_GRANT_READY",identity=USER,secret=SECRET,database=database,
                migration_executed=False)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context",required=True)
    args=parser.parse_args()
    print(json.dumps(upgrade(args.context)))
