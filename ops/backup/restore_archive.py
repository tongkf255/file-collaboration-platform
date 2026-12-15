"""Validate an isolated test_auth archive restore; no live-source comparison.

Caller authenticates manifest/dump hashes and confines SQL import to a new,
network-isolated instance. A backup captures its own RUNNING child step: it
must never be reattached as a ready or open production environment.
"""
import re
from ops.backup.backup import REQUIRED_TABLES


def validate_snapshot(record,snapshot):
    revision=record.get('schema_revision')
    receipt=record.get('maintenance_receipt',{})
    if (record.get('status')!='READY' or record.get('scope')!='test_auth database only'
            or revision not in ('0007_maintenance', '0008_file_actions')
            or not isinstance(record.get('isolated_namespace'),str)
            or not re.fullmatch(r'auth-check-[a-f0-9]{8}',record['isolated_namespace'])
            or snapshot.get('revision')!=revision
            or snapshot.get('event_scheduler')!='OFF' or snapshot.get('application_sql_accounts')!=0):
        raise ValueError('Expected isolated maintenance archive with disabled execution')
    tables=snapshot.get('tables',[]);counts=snapshot.get('counts',{})
    if (len(tables)!=len(set(tables)) or not REQUIRED_TABLES[revision].issubset(tables)
            or set(counts)!=set(tables) or any(type(v) is not int or v<0 for v in counts.values())):
        raise ValueError('Incomplete restored schema or row counts')
    controls=snapshot.get('controls',[]);steps=snapshot.get('steps',[])
    if (len(controls)!=1 or counts.get('environment_controls')!=len(controls)
            or counts.get('maintenance_steps')!=len(steps)
            or controls[0].get('state')!='FROZEN'
            or any(k not in receipt or controls[0].get(k)!=receipt[k] for k in
                ('environment_id','binding','operation_id','owner','maintenance_epoch'))):
        raise ValueError('Restored maintenance identity does not match the archive')
    current=[s for s in steps if s.get('step_id')==receipt.get('step_id')]
    if (len(current)!=1 or current[0].get('kind')!='backup' or current[0].get('status')!='RUNNING'
            or any(current[0].get(k)!=receipt[k] for k in ('environment_id','operation_id','maintenance_epoch'))):
        raise ValueError('Backup-time maintenance child mismatch')
    return dict(status='ISOLATED_ARCHIVE_IMPORTED',schema_revision=revision,tables_checked=len(tables),
        table_counts=counts,maintenance_state='FROZEN',backup_step_state='RUNNING',
        source_comparison_performed=False,safe_to_reopen=False)
