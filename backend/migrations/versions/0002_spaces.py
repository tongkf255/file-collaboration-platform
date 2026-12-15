"""Personal/team spaces, password onboarding and persistent audit history."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
import uuid

revision = "0002_spaces"
down_revision = "0001_identity"
branch_labels = None
depends_on = None
OPTIONS = dict(mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_0900_as_cs")


def upgrade():
    op.add_column("users", sa.Column("must_change_password", sa.Boolean(), nullable=False, server_default="0"))
    op.create_table("spaces",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("owner_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), unique=True),
        sa.Column("team_id", sa.String(36), sa.ForeignKey("teams.id", ondelete="RESTRICT"), unique=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint("(kind = 'PERSONAL' AND owner_user_id IS NOT NULL AND team_id IS NULL) OR (kind = 'TEAM' AND owner_user_id IS NULL AND team_id IS NOT NULL)", name="shape"),
        sa.CheckConstraint("revision >= 1", name="revision"), **OPTIONS)
    op.create_table("audit_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False), **OPTIONS)
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])
    connection = op.get_bind()
    spaces = sa.table("spaces", sa.column("id"), sa.column("name"), sa.column("kind"), sa.column("owner_user_id"), sa.column("team_id"), sa.column("revision"))
    for row in connection.execute(sa.text("SELECT id, display_name FROM users")).mappings():
        connection.execute(spaces.insert().values(id=str(uuid.uuid4()), name=row['display_name'], kind="PERSONAL", owner_user_id=row['id'], revision=1))
    for row in connection.execute(sa.text("SELECT id, name FROM teams")).mappings():
        connection.execute(spaces.insert().values(id=str(uuid.uuid4()), name=row['name'], kind="TEAM", team_id=row['id'], revision=1))


def downgrade():
    # Explicit and destructive; only disposable test databases.
    op.drop_table("audit_events")
    op.drop_table("spaces")
    op.drop_column("users", "must_change_password")
