"""Install the first-activation DDL identity. No migration or password reset."""
import argparse
import base64
import json
import re
import secrets

from ops.iam.provision_database import run

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "CREATE", "ALTER", "INDEX", "REFERENCES")
USER = "filemigrate"
SECRET = "mysql-migration-auth"


def provision(context, namespace="file-platform", database="file_platform", pod="mysql-0"):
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
    if sql(f"SELECT version_num FROM `{database}`.alembic_version;")!="0006_image_jobs":
        raise RuntimeError("Initial migration identity requires 0006; reconcile current schema")
    tables="'environment_controls','maintenance_runs','environment_executions','maintenance_steps'"
    if sql(f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{database}' AND table_name IN ({tables});")!="0":
        raise RuntimeError("Partial maintenance schema; identity provisioning refused")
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
        f"SELECT COUNT(*) FROM information_schema.TABLE_PRIVILEGES WHERE GRANTEE={grantee};",
        f"SELECT COUNT(*) FROM information_schema.COLUMN_PRIVILEGES WHERE GRANTEE={grantee};",
        "SELECT COUNT(*) FROM mysql.role_edges WHERE TO_USER='filemigrate' AND TO_HOST='%';",
        "SELECT COUNT(*) FROM mysql.procs_priv WHERE User='filemigrate' AND Host='%';",
        "SELECT COUNT(*) FROM mysql.proxies_priv WHERE User='filemigrate' AND Host='%';",
        "SELECT COUNT(*) FROM mysql.user WHERE User='filemigrate' AND Host<>'%';",
    ]
    if any(sql(q)!="0" for q in queries):
        raise RuntimeError("Existing migration identity has unreviewed grants or hosts")
    exists=sql("SELECT COUNT(*) FROM mysql.user WHERE User='filemigrate' AND Host='%';")=="1"
    raw=kube("get","secret",SECRET,"--ignore-not-found","-o","json")
    if raw.strip():
        obj=json.loads(raw)
        if (obj.get("type")!="Opaque" or obj.get("metadata",{}).get("labels",{}).get(
                "file-platform/identity")!=USER or set(obj.get("data",{}))!={"password"}):
            raise RuntimeError("Unmanaged migration secret")
        password=base64.b64decode(obj["data"]["password"],validate=True).decode()
    elif exists:
        raise RuntimeError("Existing identity lacks managed secret; password reset forbidden")
    else:
        password=secrets.token_hex(32)
        kube("create","-f","-",data=json.dumps(dict(apiVersion="v1",kind="Secret",
            metadata=dict(name=SECRET,namespace=namespace,labels={"file-platform/identity":USER}),
            type="Opaque",stringData=dict(password=password))).encode())
    if not re.fullmatch(r"[a-f0-9]{64}",password):
        raise RuntimeError("Unexpected managed password encoding")
    if not exists:
        sql(f"CREATE USER '{USER}'@'%' IDENTIFIED BY '{password}';")
    if sql("SELECT @@GLOBAL.partial_revokes;")!=partial_revokes:
        raise RuntimeError("Database grant semantics changed; reconcile before proceeding")
    sql(f"GRANT {','.join(PRIVILEGES)} ON `{grant_database}`.* TO '{USER}'@'%';")
    # Test the managed credential without exposing it in argv or a file.
    probe=f"MYSQL_PWD='{password}' mysql --protocol=TCP -h127.0.0.1 -u {USER} -N -e 'SELECT 1'\n"
    if kube("exec","-i",pod,"--","sh","-s",data=probe.encode()).decode().strip()!="1":
        raise RuntimeError("Migration credential verification failed; do not reset")
    return dict(status="PROVISIONED",identity=USER,secret=SECRET,database=database,
                migration_executed=False)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context",required=True)
    args=parser.parse_args()
    print(json.dumps(provision(args.context)))
