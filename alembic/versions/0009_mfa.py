"""MFA: console user TOTP fields, recovery codes and login challenges

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-27 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0009'
down_revision: Union[str, None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'erik_console_user',
        sa.Column('mfa_enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        'erik_console_user',
        sa.Column('mfa_secret', sa.String(length=64), nullable=True),
    )
    op.add_column(
        'erik_console_user',
        sa.Column('mfa_pending_secret', sa.String(length=64), nullable=True),
    )
    op.add_column(
        'erik_console_user',
        sa.Column(
            'mfa_last_used_step',
            sa.BigInteger().with_variant(sa.Integer(), 'sqlite'),
            nullable=True,
        ),
    )

    op.create_table(
        'erik_mfa_recovery_code',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('code_hash', sa.String(length=128), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['erik_console_user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'code_hash', name='uq_mfa_recovery_user_code'),
    )
    op.create_index('idx_mfa_recovery_user', 'erik_mfa_recovery_code',
                    ['user_id'], unique=False)

    op.create_table(
        'erik_mfa_challenge',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
        sa.Column('token_hash', sa.String(length=128), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('max_attempts', sa.Integer(), server_default=sa.text('5'), nullable=False),
        sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_ip', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['erik_console_user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash', name='uq_mfa_challenge_token'),
    )
    op.create_index('idx_mfa_challenge_user', 'erik_mfa_challenge',
                    ['user_id'], unique=False)
    op.create_index('idx_mfa_challenge_expires', 'erik_mfa_challenge',
                    ['expires_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_mfa_challenge_expires', table_name='erik_mfa_challenge')
    op.drop_index('idx_mfa_challenge_user', table_name='erik_mfa_challenge')
    op.drop_table('erik_mfa_challenge')
    op.drop_index('idx_mfa_recovery_user', table_name='erik_mfa_recovery_code')
    op.drop_table('erik_mfa_recovery_code')
    op.drop_column('erik_console_user', 'mfa_last_used_step')
    op.drop_column('erik_console_user', 'mfa_pending_secret')
    op.drop_column('erik_console_user', 'mfa_secret')
    op.drop_column('erik_console_user', 'mfa_enabled')
