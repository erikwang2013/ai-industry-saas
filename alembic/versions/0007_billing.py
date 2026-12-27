"""billing plans, tenant subscriptions and usage events

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-27 14:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0007'
down_revision: Union[str, None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_billing_plan',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('monthly_price_usd', sa.Float(), nullable=False),
        sa.Column('limits', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code', name='uq_billing_plan_code'),
    )
    op.create_index('idx_billing_plan_status', 'erik_billing_plan', ['status'], unique=False)

    op.create_table(
        'erik_tenant_subscription',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('plan_code', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('period_start', sa.DateTime(timezone=True), nullable=True),
        sa.Column('period_end', sa.DateTime(timezone=True), nullable=True),
        sa.Column('quota_overrides', sa.JSON(), nullable=False),
        sa.Column('created_by', sa.String(length=128), nullable=True),
        sa.Column('updated_by', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['plan_code'], ['erik_billing_plan.code']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', name='uq_subscription_tenant'),
    )
    op.create_index('idx_subscription_status', 'erik_tenant_subscription', ['status'], unique=False)

    op.create_table(
        'erik_usage_event',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('metric', sa.String(length=32), nullable=False),
        sa.Column('quantity', sa.BigInteger(), nullable=False),
        sa.Column('cost_usd', sa.Float(), nullable=False),
        sa.Column('idempotency_key', sa.String(length=160), nullable=False),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('period_month', sa.String(length=7), nullable=False),
        sa.Column('metadata', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'idempotency_key', name='uq_usage_event_idempotency'),
    )
    op.create_index('idx_usage_event_tenant_month', 'erik_usage_event',
                    ['tenant_id', 'period_month', 'metric'], unique=False)
    op.create_index('idx_usage_event_occurred', 'erik_usage_event', ['occurred_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_usage_event_occurred', table_name='erik_usage_event')
    op.drop_index('idx_usage_event_tenant_month', table_name='erik_usage_event')
    op.drop_table('erik_usage_event')
    op.drop_index('idx_subscription_status', table_name='erik_tenant_subscription')
    op.drop_table('erik_tenant_subscription')
    op.drop_index('idx_billing_plan_status', table_name='erik_billing_plan')
    op.drop_table('erik_billing_plan')
