"""One-shot migration Job child. Requires a live attached parent before SQL.

Mounted as immutable reviewed source alongside initial_job_channel.py. It has
only the dedicated migration password, no Kubernetes/SSH/OBS credentials.
"""
import json
import os
from pathlib import Path
import sys
import stat

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from file_platform.config import DatabaseSettings
from file_platform.jobs import resource_binding
from file_platform.maintenance_activation import activate_initial
from initial_job_channel import ChildChannel,read_line,failure_summary


def run():
    journal=Path('/journal').lstat()
    if not stat.S_ISDIR(journal.st_mode) or journal.st_uid!=0 or stat.S_IMODE(journal.st_mode)!=0o700:
        raise ValueError('Durable root-owned private journal required')
    config=json.loads(Path('/migration/config.json').read_bytes())
    resources=config['resources']
    if (resources['POD_NAMESPACE']!=os.environ['POD_NAMESPACE']
            or resource_binding(resources)!=config['binding']):
        raise ValueError('Migration target mismatch')
    pod_uid=os.environ['POD_UID']
    # The parent pins the actual Pod UID before attaching. No SQL before START.
    start=json.loads(read_line(0,timeout=90))
    if start!=dict(kind='start',operation_id=config['operation_id'],pod_uid=pod_uid):
        raise ValueError('Unbound start request')
    def write(line):
        sys.stdout.write(line)
        sys.stdout.flush()
    channel=ChildChannel(config['operation_id'],pod_uid,read=lambda:read_line(0),write=write)
    # The installed Alembic env.py loads these even for a supplied connection.
    # Bind both paths to the same reviewed target; only a password file path is exported.
    os.environ.update({key:resources[key] for key in ('MYSQL_HOST','MYSQL_PORT','MYSQL_DATABASE')})
    os.environ.update(MYSQL_USER='filemigrate',MYSQL_PASSWORD_FILE='/migration-auth/password')
    settings=DatabaseSettings(resources['MYSQL_HOST'],int(resources['MYSQL_PORT']),
        resources['MYSQL_DATABASE'],'filemigrate',Path('/migration-auth/password').read_text().strip())
    engine=create_engine(settings.url(),poolclass=NullPool,hide_parameters=True,
        connect_args=dict(connect_timeout=5,read_timeout=60,write_timeout=60,
            init_command="SET time_zone = '+00:00'"))
    try:
        result=activate_initial(engine,resources['JOBS_ENVIRONMENT_ID'],config['binding'],
            config['operation_id'],config['owner'],config_path='/app/alembic.ini',
            journal_directory='/journal',verify_external=channel.verify,
            bind_migration_connection=channel.bind,expected_server_uuid=config['server_uuid'])
        write(json.dumps(dict(kind='result',operation_id=config['operation_id'],
            pod_uid=pod_uid,result=result))+'\n')
    finally:
        engine.dispose()


if __name__=='__main__':
    try:
        run()
    except Exception as error:
        # SQL exception strings can contain private parameters; never print them.
        print(json.dumps(dict(kind='stopped',diagnostic=failure_summary(error))),flush=True)
        raise SystemExit(1)
