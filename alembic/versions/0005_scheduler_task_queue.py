"""scheduler task queue

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-27 10:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_scheduler_task',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('task_type', sa.String(length=32), nullable=False),
        sa.Column('dedupe_key', sa.String(length=160), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('lock_owner', sa.String(length=64), nullable=True),
        sa.Column('lock_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('payload_summary', sa.JSON(), nullable=True),
        sa.Column('alert_flag', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('dedupe_key', name='uq_scheduler_task_dedupe'),
    )
    op.create_index('idx_scheduler_task_due', 'erik_scheduler_task', ['status', 'available_at'], unique=False)
    op.create_index('idx_scheduler_task_tenant_type', 'erik_scheduler_task',
                    ['tenant_id', 'task_type', 'created_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_scheduler_task_tenant_type', table_name='erik_scheduler_task')
    op.drop_index('idx_scheduler_task_due', table_name='erik_scheduler_task')
    op.drop_table('erik_scheduler_task')
