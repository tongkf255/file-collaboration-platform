"""Offline consistency gate for the four reviewed configurations. No installation."""
import argparse
import hashlib
import json
from pathlib import Path
from ops.deploy.initial_activation_cli import validate_config as initial_validate
from ops.deploy.initial_release_cli import validate_config as release_validate
from ops.deploy.opening_cli import validate as opening_validate
from ops.deploy.scheduled_backup import validate_config as schedule_validate, private_file, CONFIG_PATH as SCHEDULE_PATH
from ops.deploy.release import validate_manifest

NAMES=('initial','release','opening','schedule')


def validate_set(configs):
    if set(configs)!=set(NAMES):raise ValueError('Exactly four configurations required')
    a,r,o,s=(configs[n] for n in NAMES)
    initial_validate(a);release_validate(r);opening_validate(o);schedule_validate(s)
    validate_manifest(o['manifest'])
    if o['manifest']['migration_head']!='0007_maintenance' or '0007_maintenance' not in o['manifest']['db_schema_compatibility']:
        raise ValueError('M4 schema compatibility required')
    if r['activation']!=a:raise ValueError('Initial and release activation differ')
    for key in ('resources','binding','operation_id','context','cluster_uid','namespace_uid','backup_bucket'):
        if o[key]!=a[key]:raise ValueError('Opening target differs: '+key)
    if o['server_uuid']!=r['server_uuid'] or o['epoch']!=1:raise ValueError('First-enable SQL identity/epoch mismatch')
    if o['password_file']!=r['maintenance_password_file']:raise ValueError('Opening maintenance identity differs')
    db={k:a['mysql'][k] for k in ('host','port','database')}
    if o['mysql']!=db or {k:s['mysql'][k] for k in db}!=db:raise ValueError('SQL endpoints differ')
    if s['mysql']['password_file']!=o['password_file']:raise ValueError('Schedule maintenance identity differs')
    if s['resource_config']!=a['resources'] or s['binding']!=a['binding'] or s['backup_bucket']!=a['backup_bucket']:raise ValueError('Schedule target differs')
    candidate=a['migration_job']['image']
    if o['manifest']['images']['api']!=candidate or s['release']!=candidate:raise ValueError('M4 candidate differs')
    if s['directory']!=o['backup_directory']:raise ValueError('Schedule must start from opening backup')
    directories=[a['journal_directory'],a['backup_directory'],r['runtime_directory'],r['runtime_backup_directory'],o['directory'],o['backup_directory']]
    resolved=[Path(p).resolve() for p in directories]
    if len(set(resolved))!=len(resolved) or any(x in y.parents for x in resolved for y in resolved if x!=y):raise ValueError('Stage directories must be distinct and not nested')
    if set(o['snapshots'])!={'api','web','worker','dispatcher'}:raise ValueError('Reviewed four-component templates required')
    return dict(status='CONFIG_SET_CONSISTENT',live_target_verified=False,installation_authorized=False)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--directory',required=True)
    args=parser.parse_args()
    try:
        raw={n:private_file(Path(args.directory)/(n+'.json'),limit=256*1024) for n in NAMES}
        configs={n:json.loads(b) for n,b in raw.items()}
        result=validate_set(configs)
        expected=configs['opening']['schedules']['files'].get(SCHEDULE_PATH)
        if expected!=hashlib.sha256(raw['schedule']).hexdigest():raise ValueError('Pinned schedule bytes differ')
        result['sha256']={n:hashlib.sha256(b).hexdigest() for n,b in raw.items()}
    except Exception as error:
        print(json.dumps(dict(status='CONFIG_SET_REJECTED',error_type=type(error).__name__)));return 1
    print(json.dumps(result));return 0

if __name__=='__main__':raise SystemExit(main())
