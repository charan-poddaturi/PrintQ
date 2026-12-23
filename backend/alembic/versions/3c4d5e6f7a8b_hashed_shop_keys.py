"""hashed_shop_keys: store only a hash of each shop PC key, and give the UPI webhook its own secret

Revision ID: 3c4d5e6f7a8b
Revises: 0f1a2b3c4d5e
Create Date: 2026-12-22 15:00:00.000000

"""
import hashlib
import secrets
from datetime import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3c4d5e6f7a8b'
down_revision: Union[str, Sequence[str], None] = '0f1a2b3c4d5e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _shops():
    return sa.table(
        'shops',
        sa.column('id', sa.Integer),
        sa.column('created_at', sa.DateTime),
        sa.column('api_key', sa.String),
        sa.column('api_key_hash', sa.String),
        sa.column('api_key_prefix', sa.String),
        sa.column('api_key_set_at', sa.DateTime),
    )


def upgrade() -> None:
    """Hash every existing key (so shop PCs that are already running keep working), then remove the plain-text column.

    The webhook secret starts empty: until the owner makes one, the payment-SMS webhook accepts nothing. It used to
    share the PC key, and that sharing is what this change ends.
    """
    op.add_column('shops', sa.Column('api_key_hash', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('api_key_prefix', sa.String(length=8), nullable=True))
    op.add_column('shops', sa.Column('api_key_set_at', sa.DateTime(), nullable=True))
    op.add_column('shops', sa.Column('webhook_secret_hash', sa.String(), nullable=True))
    op.add_column('shops', sa.Column('webhook_secret_set_at', sa.DateTime(), nullable=True))

    bind = op.get_bind()
    shops = _shops()
    now = datetime.utcnow()
    for shop_id, created_at, key in bind.execute(sa.select(shops.c.id, shops.c.created_at, shops.c.api_key)).fetchall():
        bind.execute(
            shops.update().where(shops.c.id == shop_id).values(
                api_key_hash=hashlib.sha256(str(key).encode('utf-8')).hexdigest(),
                api_key_prefix=str(key)[:8],
                api_key_set_at=created_at or now,   # the old key was made with the shop and never changed
            )
        )

    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_shops_api_key'))
        batch_op.drop_column('api_key')
        batch_op.create_index(batch_op.f('ix_shops_api_key_hash'), ['api_key_hash'], unique=True)


def downgrade() -> None:
    """Bring the plain-text api_key column back, filled with NEW random keys.

    A hash cannot be turned back into the key, so after a downgrade every shop PC has the wrong key and must pair
    again (owner dashboard -> Connect, or download the shop PC app again). Webhook secrets are dropped.
    """
    op.add_column('shops', sa.Column('api_key', sa.String(), nullable=True))
    bind = op.get_bind()
    shops = _shops()
    for (shop_id,) in bind.execute(sa.select(shops.c.id)).fetchall():
        bind.execute(shops.update().where(shops.c.id == shop_id).values(api_key=secrets.token_hex(32)))

    with op.batch_alter_table('shops', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_shops_api_key_hash'))
        batch_op.alter_column('api_key', existing_type=sa.String(), nullable=False)
        batch_op.create_index(batch_op.f('ix_shops_api_key'), ['api_key'], unique=True)
        batch_op.drop_column('webhook_secret_set_at')
        batch_op.drop_column('webhook_secret_hash')
        batch_op.drop_column('api_key_set_at')
        batch_op.drop_column('api_key_prefix')
        batch_op.drop_column('api_key_hash')
