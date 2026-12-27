"""security hardening: impersonation grants, hosted token revocations, form nonces

Revision ID: 0008
Revises: 0006
Create Date: 2026-12-27 10:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0008'
down_revision: Union[str, None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_impersonation_grant',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('grant_id', sa.String(length=64), nullable=False),
        sa.Column('token_hash', sa.String(length=128), nullable=False),
        sa.Column('operator_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('operator_username', sa.String(length=64), nullable=False),
        sa.Column('target_user_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('target_username', sa.String(length=64), nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('stopped_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['operator_id'], ['erik_console_user.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['target_user_id'], ['erik_console_user.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('grant_id', name='uq_impersonation_grant_id'),
        sa.UniqueConstraint('token_hash', name='uq_impersonation_grant_token'),
    )
    op.create_index('idx_impersonation_operator', 'erik_impersonation_grant',
                    ['operator_id', 'status'], unique=False)
    op.create_index('idx_impersonation_target', 'erik_impersonation_grant',
                    ['target_user_id'], unique=False)

    op.create_table(
        'erik_hosted_token_revocation',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('jti', sa.String(length=64), nullable=True),
        sa.Column('token_hash', sa.String(length=64), nullable=True),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('tenant_code', sa.String(length=64), nullable=True),
        sa.Column('user_id', sa.String(length=128), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('revoked_by', sa.String(length=128), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('jti', name='uq_hosted_token_revocation_jti'),
        sa.UniqueConstraint('token_hash', name='uq_hosted_token_revocation_hash'),
    )
    op.create_index('idx_hosted_token_revocation_tenant', 'erik_hosted_token_revocation',
                    ['tenant_id'], unique=False)
    op.create_index('idx_hosted_token_revocation_expires', 'erik_hosted_token_revocation',
                    ['expires_at'], unique=False)

    op.create_table(
        'erik_hosted_form_nonce',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('tenant_code', sa.String(length=64), nullable=True),
        sa.Column('user_id', sa.String(length=128), nullable=False),
        sa.Column('nonce', sa.String(length=128), nullable=False),
        sa.Column('jti', sa.String(length=64), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'user_id', 'nonce', name='uq_hosted_form_nonce_scope'),
    )
    op.create_index('idx_hosted_form_nonce_expires', 'erik_hosted_form_nonce',
                    ['expires_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_hosted_form_nonce_expires', table_name='erik_hosted_form_nonce')
    op.drop_table('erik_hosted_form_nonce')
    op.drop_index('idx_hosted_token_revocation_expires', table_name='erik_hosted_token_revocation')
    op.drop_index('idx_hosted_token_revocation_tenant', table_name='erik_hosted_token_revocation')
    op.drop_table('erik_hosted_token_revocation')
    op.drop_index('idx_impersonation_target', table_name='erik_impersonation_grant')
    op.drop_index('idx_impersonation_operator', table_name='erik_impersonation_grant')
    op.drop_table('erik_impersonation_grant')
