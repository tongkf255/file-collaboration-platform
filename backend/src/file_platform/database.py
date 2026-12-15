from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase
from .config import DatabaseSettings


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={
        "ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })


def create_database(settings: DatabaseSettings):
    engine = create_engine(settings.url(), pool_pre_ping=True, pool_size=5,
                         max_overflow=5, pool_timeout=2, hide_parameters=True,
                         connect_args={"connect_timeout": 3, "read_timeout": 3,
                                       "write_timeout": 3,
                                       "init_command": "SET time_zone = '+00:00'"})
    from .maintenance_gate import configuration, install_guard
    maintenance = configuration()
    if maintenance is not None:
        install_guard(engine, *maintenance)
    return engine
