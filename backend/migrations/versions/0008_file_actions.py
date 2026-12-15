"""Explicit content actions; collaborator downloads, owner deletes.

Data-only migration. Existing independent custom grants are retained.
Downgrade is intentionally unsupported because preexisting grants cannot be
distinguished from grants inserted here without an ownership ledger.
"""
from alembic import op
import sqlalchemy as sa

revision = '0008_file_actions'
down_revision = '0007_maintenance'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    links = sa.table('role_permissions', sa.column('role_id'), sa.column('permission_key'))
    conn.execute(links.delete().where(sa.or_(
        sa.and_(links.c.role_id.in_(['team_reader', 'team_collaborator']),
                links.c.permission_key == 'file.delete'),
        sa.and_(links.c.role_id == 'team_reader', links.c.permission_key == 'file.download'))))
    for role, action in (('team_collaborator', 'file.download'),
                         ('team_owner', 'file.download'), ('team_owner', 'file.delete')):
        condition = sa.and_(links.c.role_id == role, links.c.permission_key == action)
        if conn.execute(sa.select(links.c.role_id).where(condition)).first() is None:
            conn.execute(links.insert().values(role_id=role, permission_key=action))


def downgrade():
    raise RuntimeError('File action grants require an explicit reviewed recovery plan')
