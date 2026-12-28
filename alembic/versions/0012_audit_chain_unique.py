"""audit chain unique sequence per tenant

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-28 21:30:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0012'
down_revision: Union[str, None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        'uq_runtime_audit_tenant_chain_seq',
        'erik_runtime_audit_log',
        [sa.text('coalesce(tenant_id, 0)'), 'chain_seq'],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index('uq_runtime_audit_tenant_chain_seq', table_name='erik_runtime_audit_log')
