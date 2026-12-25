"""pack archive table

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26 10:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('pack_archive',
    sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
    sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=False),
    sa.Column('binding_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
    sa.Column('operation_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
    sa.Column('pack_id', sa.String(length=32), nullable=False),
    sa.Column('pack_version', sa.String(length=20), nullable=False),
    sa.Column('archive_namespace', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('snapshot_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
    sa.Column('retention_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('requested_by', sa.String(length=128), nullable=True),
    sa.Column('first_approver', sa.String(length=128), nullable=True),
    sa.Column('second_approver', sa.String(length=128), nullable=True),
    sa.Column('cleaned_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('proof_json', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['binding_id'], ['tenant_pack_binding.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['operation_id'], ['pack_operation_record.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['snapshot_id'], ['pack_snapshot.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('pack_archive', schema=None) as batch_op:
        batch_op.create_index('idx_archive_tenant_status', ['tenant_id', 'status'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('pack_archive', schema=None) as batch_op:
        batch_op.drop_index('idx_archive_tenant_status')
    op.drop_table('pack_archive')
