"""Team seven-day recovery and irreversible personal deletion."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
revision = '0005_file_deletion'
down_revision = '0004_files'
branch_labels = None
depends_on = None

def upgrade():
    stamp = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql')
    for name in ('deleted_at', 'purge_after', 'purged_at'):
        op.add_column('files', sa.Column(name, stamp, nullable=True))
    op.add_column('files', sa.Column('deleted_by', sa.String(36), nullable=True))
    op.create_foreign_key('fk_files_deleted_by_users', 'files', 'users', ['deleted_by'], ['id'], ondelete='RESTRICT')
    op.alter_column('files', 'name_key', existing_type=sa.String(255), nullable=True)

def downgrade():
    raise RuntimeError('File deletion cannot safely be reversed by a schema downgrade')
