import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from sqlalchemy import select, delete, text, func
from sqlalchemy.orm import Session
from file_platform.config import DatabaseSettings
from file_platform.database import create_database
from file_platform.models import User, RoleBinding, Space
from file_platform.operations import bootstrap_admin, migrate, maintenance_connection, MaintenanceError
from file_platform.passwords import verify_password

pytestmark = pytest.mark.mysql


@pytest.fixture
def engine():
    if os.environ.get("RUN_MYSQL_INTEGRATION") != "1":
        pytest.skip("Disposable MySQL required")
    config = DatabaseSettings.from_env()
    assert config.database.startswith("test_")
    result = create_database(config)
    with Session(result) as db:
        assert db.scalar(select(func.count()).select_from(User)) == 0
    yield result
    with Session(result) as db, db.begin():
        db.execute(delete(RoleBinding))
        db.execute(delete(Space))
        db.execute(delete(User))
    result.dispose()


def test_bootstrap_atomic_role_and_refuse_repeat(engine):
    user_id = bootstrap_admin(engine, "initial_admin", "Initial Admin", "test-admin-password-only")
    with Session(engine) as db:
        user = db.get(User, user_id)
        assert verify_password(user.password_hash, "test-admin-password-only")[0]
        binding = db.scalar(select(RoleBinding).where(RoleBinding.user_id == user_id))
        assert binding.role_id == "platform_admin" and binding.scope_type == "PLATFORM"
        assert binding.granted_by == user_id
    with pytest.raises(MaintenanceError, match="already exist"):
        bootstrap_admin(engine, "second_admin", "Second", "another-test-password")


def test_bootstrap_race_only_creates_one_account(engine):
    def create(index):
        try:
            return bootstrap_admin(engine, f"initial_{index}", "Initial", "test-admin-password-only")
        except MaintenanceError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, [1, 2]))
    assert sum(result is not None for result in results) == 1
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(User)) == 1
        assert db.scalar(select(func.count()).select_from(RoleBinding)) == 1


def test_migration_uses_same_mutex_and_repeat_is_safe(engine):
    config = Path(__file__).parents[1]/"alembic.ini"
    with maintenance_connection(engine):
        with pytest.raises(MaintenanceError, match="Another"):
            migrate(engine, config)
    migrate(engine, config)
    migrate(engine, config)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0007_maintenance"


def test_invalid_bootstrap_input_does_not_create_user(engine):
    with pytest.raises(ValueError): bootstrap_admin(engine, "bad!", "Name", "test-admin-password-only")
    with pytest.raises(ValueError): bootstrap_admin(engine, "valid_admin", "Name", "short")
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(User)) == 0

def test_upgrade_existing_identity_preserves_password_and_backfills_spaces(engine):
    """Downgrade only this already-guarded disposable test database, never production."""
    import uuid
    from alembic import command
    from alembic.config import Config
    from file_platform.models import Team, AuthorizationScope
    config = Config(str(Path(__file__).parents[1] / 'alembic.ini'))
    user_id, team_id = str(uuid.uuid4()), str(uuid.uuid4())
    original_hash = 'existing-hash-must-remain-byte-for-byte'
    try:
        with maintenance_connection(engine) as connection:
            config.attributes['connection'] = connection
            # Reset only this empty, explicitly guarded disposable database:
            # M2 intentionally forbids production downgrade of retained files.
            assert DatabaseSettings.from_env().database.startswith('test_')
            assert connection.scalar(text('SELECT COUNT(*) FROM users')) == 0
            from sqlalchemy import inspect
            connection.execute(text('SET FOREIGN_KEY_CHECKS=0'))
            try:
                for table in inspect(connection).get_table_names():
                    connection.execute(text('DROP TABLE `'+table+'`'))
            finally:
                connection.execute(text('SET FOREIGN_KEY_CHECKS=1'))
            connection.commit()
            command.upgrade(config, '0001_identity')
            connection.execute(text("INSERT INTO users (id,username,username_key,display_name,password_hash,status,auth_version,created_at) VALUES (:id,'legacy_admin','legacy_admin','Legacy',:hash,'ACTIVE',7,UTC_TIMESTAMP(6))"), {'id':user_id,'hash':original_hash})
            connection.execute(text("INSERT INTO teams (id,name,status,created_at) VALUES (:id,'Legacy team','ACTIVE',UTC_TIMESTAMP(6))"), {'id':team_id})
            connection.execute(text("INSERT INTO role_bindings (user_id,role_id,scope_id,scope_type,granted_by,created_at) SELECT :id,'platform_admin',id,'PLATFORM',:id,UTC_TIMESTAMP(6) FROM authorization_scopes WHERE platform_key='platform'"), {'id':user_id})
            connection.commit()
            command.upgrade(config, 'head')
        with Session(engine) as db:
            user = db.get(User, user_id)
            assert user.password_hash == original_hash and user.auth_version == 7
            assert user.must_change_password is False
            assert db.get(Team, team_id).name == 'Legacy team'
            assert db.scalar(select(Space).where(Space.owner_user_id == user_id)).kind == 'PERSONAL'
            assert db.scalar(select(Space).where(Space.team_id == team_id)).kind == 'TEAM'
            assert db.scalar(select(RoleBinding).where(RoleBinding.user_id == user_id)).role_id == 'platform_admin'
    finally:
        # Restore head even on assertion failure so later tests can report independently.
        migrate(engine, Path(__file__).parents[1] / 'alembic.ini')
        with Session(engine) as db, db.begin():
            from file_platform.models import SpaceQuota
            db.execute(delete(SpaceQuota))
            db.execute(delete(Space).where(Space.team_id == team_id))
            db.execute(delete(Team).where(Team.id == team_id))
