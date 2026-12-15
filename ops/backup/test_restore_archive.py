import pytest
from ops.backup.restore_archive import validate_snapshot
from ops.backup.backup import REQUIRED_TABLES


def sample():
    receipt=dict(environment_id='auth-check-aabbccdd',binding='binding',operation_id='op',owner='owner',maintenance_epoch=1,step_id='step')
    record=dict(status='READY',scope='test_auth database only',schema_revision='0007_maintenance',isolated_namespace=receipt['environment_id'],maintenance_receipt=receipt)
    tables=sorted(REQUIRED_TABLES['0007_maintenance'])
    snap=dict(revision='0007_maintenance',tables=tables,counts={t:0 for t in tables},event_scheduler='OFF',application_sql_accounts=0,
        controls=[dict({k:v for k,v in receipt.items() if k!='step_id'},state='FROZEN')],
        steps=[dict({k:receipt[k] for k in ('step_id','environment_id','operation_id','maintenance_epoch')},kind='backup',status='RUNNING')])
    snap['counts']['environment_controls']=1;snap['counts']['maintenance_steps']=1
    return record,snap


def test_archive_snapshot_is_not_live_recovery():
    result=validate_snapshot(*sample())
    assert result['source_comparison_performed'] is False and result['safe_to_reopen'] is False


@pytest.mark.parametrize('fault',['table','open','receipt','finished','events','accounts','count','namespace'])
def test_invalid_restore_refused(fault):
    r,s=sample()
    if fault=='table':s['tables'].remove('users')
    if fault=='open':s['controls'][0]['state']='OPEN'
    if fault=='receipt':s['controls'][0]['binding']='other'
    if fault=='finished':s['steps'][0]['status']='SUCCEEDED'
    if fault=='events':s['event_scheduler']='ON'
    if fault=='accounts':s['application_sql_accounts']=1
    if fault=='count':s['counts']['users']=-1
    if fault=='namespace':r['isolated_namespace']='file-platform'
    with pytest.raises(ValueError):validate_snapshot(r,s)


@pytest.mark.parametrize('restored_revision', ['0008_file_actions', '0007_maintenance', 'unreviewed'])
def test_0008_archive_revision_identity(restored_revision):
    record, snapshot = sample()
    record['schema_revision'] = '0008_file_actions'
    snapshot['revision'] = restored_revision
    if restored_revision == '0008_file_actions':
        assert validate_snapshot(record, snapshot)['schema_revision'] == restored_revision
    else:
        with pytest.raises(ValueError):
            validate_snapshot(record, snapshot)
