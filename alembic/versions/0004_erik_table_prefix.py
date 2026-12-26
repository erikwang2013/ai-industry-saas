"""erik table prefix

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-26 14:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    'tenants', 'pack_registry', 'tenant_pack_binding', 'pack_operation_record',
    'job_run_state', 'tenant_pack_override', 'pack_installed_asset', 'pack_snapshot',
    'platform_credential', 'llm_config', 'platform_capability',
    'pack_installed_definition', 'console_user', 'console_session',
    'runtime_audit_log', 'pack_archive',
)


def upgrade() -> None:
    for table in TABLES:
        op.rename_table(table, f'erik_{table}')


def downgrade() -> None:
    for table in reversed(TABLES):
        op.rename_table(f'erik_{table}', table)
