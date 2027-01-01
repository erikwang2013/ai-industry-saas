"""console user unique index (coalesce tenant_id, username)

Revision ID: 0014
Revises: 0013
Create Date: 2027-01-02 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0014'
down_revision: Union[str, None] = '0013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Keep the lowest id per (tenant, username) so the unique index can be built.
    op.execute(
        "DELETE FROM erik_console_user WHERE id NOT IN ("
        "SELECT MIN(id) FROM erik_console_user GROUP BY coalesce(tenant_id, 0), username)"
    )
    op.create_index(
        'uq_console_user_tenant_username',
        'erik_console_user',
        [sa.text('coalesce(tenant_id, 0)'), 'username'],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index('uq_console_user_tenant_username', table_name='erik_console_user')
