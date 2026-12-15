"""Retained deletion records for users and teams; preserve audit references."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0003_directory_admin'
down_revision = '0002_spaces'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('users', 'teams'):
        op.add_column(table, sa.Column('deleted_at', sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql'), nullable=True))


def downgrade():
    # Disposable databases only: production deletion semantics must not be undone.
    op.drop_column('teams', 'deleted_at')
    op.drop_column('users', 'deleted_at')
