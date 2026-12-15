"""Explicit maintenance commands, never called by API startup."""
import argparse
from contextlib import contextmanager
import getpass
from pathlib import Path
import sys
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text, func, inspect
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from .config import DatabaseSettings, ConfigurationError
from .database import create_database
from .models import User, Role, RoleBinding, AuthorizationScope, Space, normalize_username
from .passwords import hash_password


class MaintenanceError(Exception):
    pass


@contextmanager
def maintenance_connection(engine, *, coordinated=False):
    if engine.dialect.name != "mysql":
        raise MaintenanceError("Maintenance requires MySQL")
    if getattr(engine, '_fp_maintenance', None) is not None and not coordinated:
        raise MaintenanceError('Enabled maintenance requires the coordinated migration path')
    with engine.connect() as connection:
        if coordinated:
            connection = connection.execution_options(fp_maintenance_control=True)
        acquired = connection.scalar(text("SELECT GET_LOCK('file-platform-schema-bootstrap', 0)")) == 1
        connection.commit()
        if not acquired:
            raise MaintenanceError("Another migration or bootstrap is running")
        try:
            if coordinated:
                assert_schema_lock(connection)
            yield connection
        finally:
            if connection.in_transaction():
                connection.rollback()
            released = connection.scalar(text("SELECT RELEASE_LOCK('file-platform-schema-bootstrap')"))
            connection.commit()
            if coordinated and released != 1:
                raise MaintenanceError('Schema lock release was not confirmed')


def assert_schema_lock(connection):
    if connection.scalar(text(
        "SELECT IS_USED_LOCK('file-platform-schema-bootstrap') = CONNECTION_ID()"
    )) != 1:
        raise MaintenanceError('Schema lock ownership was lost')
    connection.commit()


def migrate(engine, config_path):
    with maintenance_connection(engine) as connection:
        if inspect(connection).has_table('environment_controls'):
            if connection.scalar(text('SELECT COUNT(*) FROM environment_controls')):
                raise MaintenanceError('Registered environments require the coordinated migration path')
        connection.commit()
        config = Config(str(config_path))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def bootstrap_admin(engine, username: str, display_name: str, password: str) -> str:
    normalize_username(username)
    if not display_name.strip() or len(display_name) > 128:
        raise ValueError("Display name must contain 1-128 characters")
    password_hash = hash_password(password)
    with maintenance_connection(engine) as connection:
        with Session(bind=connection) as db, db.begin():
            if db.scalar(text("SELECT version_num FROM alembic_version")) != "0008_file_actions":
                raise MaintenanceError("Unexpected schema revision; review the bootstrap tool first")
            # This command is deliberately first-account-only, not a password-reset backdoor.
            if db.scalar(select(func.count()).select_from(User)) != 0:
                raise MaintenanceError("Users already exist; bootstrap refuses to change accounts")
            role = db.get(Role, "platform_admin")
            scope = db.scalar(select(AuthorizationScope).where(AuthorizationScope.platform_key == "platform"))
            if role is None or role.scope_type != "PLATFORM" or scope is None:
                raise MaintenanceError("Platform role or scope is missing")
            user = User(username=username, display_name=display_name.strip(), password_hash=password_hash)
            db.add(user); db.flush()
            db.add(RoleBinding(user_id=user.id, role_id=role.id, scope_id=scope.id,
                               scope_type="PLATFORM", granted_by=user.id))
            db.add(Space(name=user.display_name, kind="PERSONAL", owner_user_id=user.id))
            user_id = user.id
    return user_id


def main():
    parser = argparse.ArgumentParser(description="Explicit file-platform maintenance")
    commands = parser.add_subparsers(dest="action", required=True)
    upgrade = commands.add_parser("migrate")
    upgrade.add_argument("--config", default="alembic.ini")
    commands.add_parser("check-schema")
    bootstrap = commands.add_parser("bootstrap-admin")
    bootstrap.add_argument("--username", required=True)
    bootstrap.add_argument("--display-name", required=True)
    args = parser.parse_args()
    engine = None
    try:
        if args.action == "bootstrap-admin":
            if not sys.stdin.isatty():
                raise MaintenanceError("Use an interactive terminal; passwords are never accepted in arguments")
            password = getpass.getpass("Admin password (12-128 characters): ")
            if password != getpass.getpass("Repeat password: "):
                raise MaintenanceError("Passwords do not match")
        engine = create_database(DatabaseSettings.from_env())
        if args.action == "check-schema":
            with engine.connect().execution_options(fp_readiness_probe=True) as connection:
                if connection.scalar(text("SELECT version_num FROM alembic_version")) != "0008_file_actions":
                    raise MaintenanceError("Expected schema 0008_file_actions")
            print("SCHEMA_OK")
        elif args.action == "migrate":
            migrate(engine, Path(args.config).resolve())
            print("MIGRATION_OK")
        else:
            user_id = bootstrap_admin(engine, args.username, args.display_name, password)
            print(f"ADMIN_CREATED user_id={user_id} role=platform_admin scope=PLATFORM")
        return 0
    except (MaintenanceError, ConfigurationError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print("Database operation failed; inspect schema and connectivity without exposing credentials", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
