"""Read-only M4 post-release check; never use the historical M3 baseline here."""
import json
import ssl
import urllib.request
import urllib.error
from sqlalchemy import text
from file_platform import maintenance as m
from ops.deploy.scheduled_backup import private_file, validate_config, make_engine, preflight, CONFIG_PATH
from ops.deploy.opening_cli import CONFIG_PATH as OPENING_PATH, validate, check_schedules
from ops.deploy.opening_components import inspect_opening_components
from ops.deploy.initial_components import prepared_snapshot
from ops.deploy.entry_gate import gate_patch
from ops.deploy.initial_grants import database_identity


def opened_snapshots(snapshots):
    import copy
    result=copy.deepcopy(snapshots);web=result['web'];meta=web['metadata']
    result['web']=prepared_snapshot(web,gate_patch(web,meta['uid'],meta['resourceVersion'],close=False))
    return result


def check_registered_revision(manifest, revision):
    if (revision not in ('0007_maintenance', '0008_file_actions')
            or revision != manifest.get('migration_head')
            or revision not in manifest.get('db_schema_compatibility', [])):
        raise ValueError('Schema does not match the registered release')


def run():
    opening=json.loads(private_file(OPENING_PATH,limit=262144));validate(opening)
    schedule=json.loads(private_file(CONFIG_PATH,limit=262144));validate_config(schedule)
    if (opening['resources']!=schedule['resource_config'] or opening['binding']!=schedule['binding']
            or opening['manifest']['images']['api']!=schedule['release']):raise ValueError('Release target mismatch')
    engine=make_engine(schedule)
    def check():
        if database_identity(engine)!=(opening['mysql']['database'],opening['server_uuid']):raise ValueError('SQL identity drift')
        with engine.connect() as conn:
            check_registered_revision(opening['manifest'], conn.scalar(text('SELECT version_num FROM alembic_version')))
            row=m._control(conn,opening['resources']['JOBS_ENVIRONMENT_ID'],opening['binding'])
            if row['state']!='OPEN':raise ValueError('Business is not OPEN')
    try:
        check()
        components=inspect_opening_components(manifest=opening['manifest'],snapshots=opened_snapshots(opening['snapshots']),context=opening['context'],namespace=opening['resources']['POD_NAMESPACE'],cluster_uid=opening['cluster_uid'],namespace_uid=opening['namespace_uid'],check_owner=check)
        check_schedules(opening)
        preflight(engine,schedule)
        context=ssl.create_default_context(cadata=private_file('/etc/file-platform-maintenance/entry-ca.pem').decode())
        http={}
        for path,expected in (('/',200),('/api/v1/auth/me',401),('/healthz',200)):
            try:response=urllib.request.urlopen('https://localhost:18443'+path,context=context,timeout=10)
            except urllib.error.HTTPError as error:response=error
            with response:
                if response.status!=expected:raise ValueError('Private entry differs')
                http[path]=response.status
        check()
        return dict(status='M4_POST_RELEASE_OBSERVED',components=components['status'],http=http,business_manual_acceptance=False)
    finally:engine.dispose()

if __name__=='__main__':
    try:print(json.dumps(run()))
    except Exception as error:
        print(json.dumps(dict(status='M4_POST_RELEASE_FAILED',error_type=type(error).__name__)));raise SystemExit(1)
