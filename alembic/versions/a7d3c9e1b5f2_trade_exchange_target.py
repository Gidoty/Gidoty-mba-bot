"""trade_exchange_target: the plan of the exchange-held 1R take-profit, four nullable columns on trades

Revision ID: a7d3c9e1b5f2
Revises: f6c1d8a3b9e2
Create Date: 2026-12-02

Additive, idempotent and reversible. NOT run by Claude; the owner runs it after a backup (restart gate first), and only after the bot is flat if he wants no open trade to see the new columns. Four nullable columns on `trades`, no
default, no backfill: every existing trade has NULL, which means "owns no target" (the bot never adds a target to an open trade). create_all() does NOT add a column to an existing table, so the migration must run BEFORE the new
code starts. The downgrade drops the columns (the plans recorded so far are lost; an order already resting at Binance would then no longer be known to the bot, so cancel it first).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7d3c9e1b5f2"
down_revision: Union[str, Sequence[str], None] = "f6c1d8a3b9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    ("target_price", sa.Float()),
    ("target_seq", sa.Integer()),
    ("target_fails", sa.Integer()),
    ("target_state", sa.String(24)),
)


def _present() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("trades")}


def upgrade() -> None:
    have = _present()
    with op.batch_alter_table("trades") as batch:
        for name, kind in _COLUMNS:
            if name not in have:
                batch.add_column(sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    have = _present()
    with op.batch_alter_table("trades") as batch:
        for name, _ in _COLUMNS:
            if name in have:
                batch.drop_column(name)
