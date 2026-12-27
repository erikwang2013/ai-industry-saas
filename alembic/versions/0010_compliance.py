"""compliance retention policies, audit hash chain and external archive

Revision ID: 0010
Revises: 0008
Create Date: 2026-12-27 12:00:00.000000
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


revision: str = '0010'
down_revision: Union[str, None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BIGINT_PK = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
CHAIN_FIELDS = (
    'tenant_id', 'actor_type', 'actor_id', 'action', 'object_type', 'object_id',
    'before_json', 'after_json', 'request_id', 'pack_id', 'pack_version',
    'result', 'reason',
)


def _normalize_timestamp(value) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return '' if value is None else str(value)


def _parse_json(value):
    if value is None or isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode('utf-8')
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _entry_hash(row, prev_hash: str, chain_seq: int) -> str:
    payload = {
        field: (_parse_json(row[field]) if field in ('before_json', 'after_json') else row[field])
        for field in CHAIN_FIELDS
    }
    payload['prev_hash'] = prev_hash
    payload['chain_seq'] = int(chain_seq)
    payload['created_at'] = _normalize_timestamp(row['created_at'])
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str,
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _backfill_audit_chain(bind) -> None:
    """Hash-chain pre-existing audit rows per tenant (id order) so verification covers old data."""
    rows = bind.execute(sa.text(
        'SELECT id, tenant_id, actor_type, actor_id, action, object_type, object_id, '
        'before_json, after_json, request_id, pack_id, pack_version, result, reason, '
        'created_at FROM erik_runtime_audit_log ORDER BY id ASC'
    )).mappings().all()
    update_sql = sa.text(
        'UPDATE erik_runtime_audit_log SET prev_hash = :prev_hash, '
        'entry_hash = :entry_hash, chain_seq = :chain_seq WHERE id = :id'
    )
    state: dict = {}
    updates = []
    for row in rows:
        key = row['tenant_id']
        seq, prev_hash = state.get(key, (0, ''))
        seq += 1
        entry_hash = _entry_hash(row, prev_hash, seq)
        updates.append({
            'id': row['id'], 'prev_hash': prev_hash,
            'entry_hash': entry_hash, 'chain_seq': seq,
        })
        state[key] = (seq, entry_hash)
    for start in range(0, len(updates), 500):
        bind.execute(update_sql, updates[start:start + 500])


def upgrade() -> None:
    op.create_table(
        'erik_tenant_retention_policy',
        sa.Column('id', BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column('tenant_id', BIGINT_PK, nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('dry_run', sa.Boolean(), nullable=False),
        sa.Column('audit_log_retention_days', sa.Integer(), nullable=True),
        sa.Column('job_run_retention_days', sa.Integer(), nullable=True),
        sa.Column('session_retention_days', sa.Integer(), nullable=True),
        sa.Column('snapshot_retention_days', sa.Integer(), nullable=True),
        sa.Column('legal_hold', sa.Boolean(), nullable=False),
        sa.Column('legal_hold_reason', sa.Text(), nullable=True),
        sa.Column('legal_hold_by', sa.String(length=128), nullable=True),
        sa.Column('legal_hold_approval_ref', sa.String(length=128), nullable=True),
        sa.Column('legal_hold_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('legal_hold_set_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('updated_by', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tenant_id', name='uq_tenant_retention_policy_tenant'),
    )
    op.create_table(
        'erik_retention_run',
        sa.Column('id', BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column('actor', sa.String(length=128), nullable=True),
        sa.Column('trigger_source', sa.String(length=32), nullable=False),
        sa.Column('dry_run', sa.Boolean(), nullable=False),
        sa.Column('stats', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_retention_run_created', 'erik_retention_run', ['created_at'], unique=False)
    op.create_table(
        'erik_audit_archive',
        sa.Column('id', BIGINT_PK, autoincrement=True, nullable=False),
        sa.Column('archive_id', sa.String(length=64), nullable=False),
        sa.Column('archive_type', sa.String(length=32), nullable=False),
        sa.Column('tenant_id', BIGINT_PK, nullable=True),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('file_path', sa.String(length=512), nullable=False),
        sa.Column('manifest_path', sa.String(length=512), nullable=True),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=True),
        sa.Column('record_count', sa.Integer(), nullable=True),
        sa.Column('filters', sa.JSON(), nullable=True),
        sa.Column('created_by', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id'], ['erik_tenants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('archive_id', name='uq_audit_archive_id'),
    )
    op.create_index('idx_audit_archive_tenant', 'erik_audit_archive', ['tenant_id'], unique=False)
    op.create_index('idx_audit_archive_created', 'erik_audit_archive', ['created_at'], unique=False)

    op.add_column('erik_runtime_audit_log', sa.Column('prev_hash', sa.String(length=64), nullable=True))
    op.add_column('erik_runtime_audit_log', sa.Column('entry_hash', sa.String(length=64), nullable=True))
    op.add_column('erik_runtime_audit_log', sa.Column('chain_seq', sa.BigInteger(), nullable=True))
    op.create_index('idx_runtime_audit_chain_seq', 'erik_runtime_audit_log', ['chain_seq'], unique=False)
    if not context.is_offline_mode():
        _backfill_audit_chain(op.get_bind())


def downgrade() -> None:
    op.drop_index('idx_runtime_audit_chain_seq', table_name='erik_runtime_audit_log')
    with op.batch_alter_table('erik_runtime_audit_log', schema=None) as batch_op:
        batch_op.drop_column('chain_seq')
        batch_op.drop_column('entry_hash')
        batch_op.drop_column('prev_hash')
    op.drop_index('idx_audit_archive_created', table_name='erik_audit_archive')
    op.drop_index('idx_audit_archive_tenant', table_name='erik_audit_archive')
    op.drop_table('erik_audit_archive')
    op.drop_index('idx_retention_run_created', table_name='erik_retention_run')
    op.drop_table('erik_retention_run')
    op.drop_table('erik_tenant_retention_policy')
