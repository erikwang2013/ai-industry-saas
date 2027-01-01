"""persistent hosted idempotency records

Revision ID: 0015
Revises: 0014
Create Date: 2027-01-02 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0015'
down_revision: Union[str, None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_idempotency_record',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('key', sa.String(length=512), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='in_flight', nullable=False),
        sa.Column('result_json', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key', name='uq_idempotency_record_key'),
    )
    op.create_index('idx_idempotency_record_updated', 'erik_idempotency_record', ['updated_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_idempotency_record_updated', table_name='erik_idempotency_record')
    op.drop_table('erik_idempotency_record')
