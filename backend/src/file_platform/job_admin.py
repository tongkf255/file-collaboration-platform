"""Explicit environment registration. Restored databases cannot silently start work."""
import argparse
from .jobs import JobSettings, transaction
from .models import JobEnvironment
from .config import DatabaseSettings, ConfigurationError
from .database import create_database


def register_environment(engine, config):
    with transaction(engine) as db:
        row=db.get(JobEnvironment,config.environment_id)
        if row is None:
            db.add(JobEnvironment(id=config.environment_id,binding=config.binding,recovery_mode=True))
        elif row.binding!=config.binding:
            raise ConfigurationError('Environment binding mismatch; refusing to overwrite registry')


def set_recovery(engine,config,enabled):
    with transaction(engine) as db:
        row=db.get(JobEnvironment,config.environment_id)
        if row is None or row.binding!=config.binding:
            raise ConfigurationError('Environment binding mismatch')
        row.recovery_mode=enabled


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['register','enable','recovery'])
    args=parser.parse_args()
    config=JobSettings.from_env()
    if config is None:raise ConfigurationError('Job environment settings required')
    engine=create_database(DatabaseSettings.from_env())
    try:
        if args.action=='register':register_environment(engine,config)
        else:set_recovery(engine,config,args.action=='recovery')
        print('JOB_ENVIRONMENT_'+args.action.upper()+'_OK')
    finally:engine.dispose()


if __name__=='__main__':main()
