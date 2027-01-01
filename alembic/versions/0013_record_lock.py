"""record lock table

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-02 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0013'
down_revision: Union[str, None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_record_lock',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('entity_key', sa.String(length=128), nullable=False),
        sa.Column('record_id', sa.String(length=255), nullable=False),
        sa.Column('lock_type', sa.String(length=32), server_default='manual', nullable=False),
        sa.Column('lock_ref', sa.String(length=255), nullable=True),
        sa.Column('locked_by', sa.String(length=128), nullable=True),
        sa.Column('reason', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'entity_key', 'record_id', name='uq_record_lock_target'),
    )
    op.create_index('idx_record_lock_ref', 'erik_record_lock', ['lock_type', 'lock_ref'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_record_lock_ref', table_name='erik_record_lock')
    op.drop_table('erik_record_lock')
