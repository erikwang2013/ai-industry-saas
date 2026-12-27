"""ai governance: prompt templates, eval cases/runs and feedback

Revision ID: 0011
Revises: 0008
Create Date: 2026-12-27 16:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'erik_prompt_template',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('agent_code', sa.String(length=64), nullable=False),
        sa.Column('version_no', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('checksum', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('change_note', sa.String(length=255), nullable=True),
        sa.Column('created_by', sa.String(length=128), nullable=True),
        sa.Column('published_by', sa.String(length=128), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('agent_code', 'version_no', name='uq_prompt_template_version'),
    )
    op.create_index('idx_prompt_template_agent_status', 'erik_prompt_template',
                    ['agent_code', 'status'], unique=False)

    op.create_table(
        'erik_ai_eval_case',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('agent_code', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=128), nullable=False),
        sa.Column('input_json', sa.JSON(), nullable=False),
        sa.Column('expected_json', sa.JSON(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('created_by', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('agent_code', 'name', name='uq_ai_eval_case_name'),
    )
    op.create_index('idx_ai_eval_case_agent', 'erik_ai_eval_case',
                    ['agent_code'], unique=False)

    op.create_table(
        'erik_ai_eval_run',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('agent_code', sa.String(length=64), nullable=False),
        sa.Column('prompt_version_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('prompt_version', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('total', sa.Integer(), nullable=False),
        sa.Column('passed', sa.Integer(), nullable=False),
        sa.Column('failed', sa.Integer(), nullable=False),
        sa.Column('case_results', sa.JSON(), nullable=False),
        sa.Column('created_by', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['prompt_version_id'], ['erik_prompt_template.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_ai_eval_run_agent_created', 'erik_ai_eval_run',
                    ['agent_code', 'created_at'], unique=False)

    op.create_table(
        'erik_ai_feedback',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), autoincrement=True, nullable=False),
        sa.Column('tenant_id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'), nullable=True),
        sa.Column('run_id', sa.String(length=128), nullable=False),
        sa.Column('agent_code', sa.String(length=64), nullable=True),
        sa.Column('prompt_version', sa.String(length=64), nullable=True),
        sa.Column('model', sa.String(length=128), nullable=True),
        sa.Column('feedback_type', sa.String(length=16), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('actor_id', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', 'run_id', name='uq_ai_feedback_run'),
    )
    op.create_index('idx_ai_feedback_agent_type', 'erik_ai_feedback',
                    ['agent_code', 'feedback_type'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_ai_feedback_agent_type', table_name='erik_ai_feedback')
    op.drop_table('erik_ai_feedback')
    op.drop_index('idx_ai_eval_run_agent_created', table_name='erik_ai_eval_run')
    op.drop_table('erik_ai_eval_run')
    op.drop_index('idx_ai_eval_case_agent', table_name='erik_ai_eval_case')
    op.drop_table('erik_ai_eval_case')
    op.drop_index('idx_prompt_template_agent_status', table_name='erik_prompt_template')
    op.drop_table('erik_prompt_template')
