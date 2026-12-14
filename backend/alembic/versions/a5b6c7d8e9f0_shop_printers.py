"""shop_printers: multiple printers per shop

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
Create Date: 2026-12-05 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a5b6c7d8e9f0'
down_revision: Union[str, Sequence[str], None] = 'f4a5b6c7d8e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add shop_printers plus per-file printer override (printer_id) and audit (printed_on)."""
    op.create_table(
        'shop_printers',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('os_name', sa.String(), nullable=False),
        sa.Column('display_name', sa.String(), nullable=True),
        sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('supports_color', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('supports_bw', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('paper_sizes', sa.String(), nullable=False, server_default='A4'),
        sa.Column('supports_duplex', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('is_default', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('is_virtual', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('online', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('faults', sa.Text(), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['shop_id'], ['shops.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('shop_id', 'os_name', name='uq_shop_printer_shop_os_name'),
    )
    op.create_index(op.f('ix_shop_printers_id'), 'shop_printers', ['id'], unique=False)
    op.create_index(op.f('ix_shop_printers_shop_id'), 'shop_printers', ['shop_id'], unique=False)

    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.add_column(sa.Column('printer_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('printed_on', sa.String(), nullable=True))
        batch_op.create_foreign_key('fk_job_files_printer_id_shop_printers', 'shop_printers', ['printer_id'], ['id'])


def downgrade() -> None:
    """Remove the per-file printer columns and the shop_printers table."""
    with op.batch_alter_table('job_files', schema=None) as batch_op:
        batch_op.drop_constraint('fk_job_files_printer_id_shop_printers', type_='foreignkey')
        batch_op.drop_column('printed_on')
        batch_op.drop_column('printer_id')

    op.drop_index(op.f('ix_shop_printers_shop_id'), table_name='shop_printers')
    op.drop_index(op.f('ix_shop_printers_id'), table_name='shop_printers')
    op.drop_table('shop_printers')
