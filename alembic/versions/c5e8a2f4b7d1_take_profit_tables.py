"""take_profit_tables: the take-profit layer's per-trade level rows and per-account settings (two NEW tables, no change to any existing table)

Revision ID: c5e8a2f4b7d1
Revises: a7d3e9f1c5b2
Create Date: 2026-11-28

Additive, idempotent and reversible. NOT run by Claude; the owner runs it after a backup (restart gate first). Two new tables only, so the existing trades and trading_accounts tables are untouched and the code is
safe to deploy before this runs while TAKE_PROFIT_MODE=off (the layer never reads these tables then). The mode must not be switched on before the migration has run: with the tables missing the layer does nothing
and says so. The downgrade drops both tables (the level history is lost).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c5e8a2f4b7d1"
down_revision: Union[str, Sequence[str], None] = "a7d3e9f1c5b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    have = _tables()
    if "trade_tp_levels" not in have:
        op.create_table(
            "trade_tp_levels",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("trade_id", sa.String(36), sa.ForeignKey("trades.id"), nullable=False),
            sa.Column("level", sa.Integer(), nullable=False),
            sa.Column("target_kind", sa.String(4), nullable=False),
            sa.Column("target_value", sa.Float(), nullable=False),
            sa.Column("target_price", sa.Float(), nullable=False),
            sa.Column("close_pct", sa.Float(), nullable=False),
            sa.Column("stop_action", sa.String(16), nullable=False),
            sa.Column("planned_qty", sa.Float(), nullable=False, server_default="0"),
            sa.Column("state", sa.String(10), nullable=False, server_default="pending"),
            sa.Column("reason", sa.String(60), nullable=True),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("client_order_id", sa.String(40), nullable=True),
            sa.Column("order_id", sa.String(64), nullable=True),
            sa.Column("filled_qty", sa.Float(), nullable=True),
            sa.Column("avg_price", sa.Float(), nullable=True),
            sa.Column("fee_quote", sa.Float(), nullable=True),
            sa.Column("fee_asset", sa.String(12), nullable=True),
            sa.Column("funding_alloc", sa.Float(), nullable=True),
            sa.Column("gross_pnl", sa.Float(), nullable=True),
            sa.Column("net_pnl", sa.Float(), nullable=True),
            sa.Column("late", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("stop_state", sa.String(12), nullable=False, server_default="pending"),
            sa.Column("stop_price", sa.Float(), nullable=True),
            sa.Column("funding_mark", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("trade_id", "level", name="uq_trade_tp_level"),
        )
        op.create_index("ix_trade_tp_levels_trade_id", "trade_tp_levels", ["trade_id"])
    if "take_profit_settings" not in have:
        op.create_table(
            "take_profit_settings",
            sa.Column("account_id", sa.String(36), sa.ForeignKey("trading_accounts.id"), primary_key=True),
            sa.Column("config", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    have = _tables()
    if "take_profit_settings" in have:
        op.drop_table("take_profit_settings")
    if "trade_tp_levels" in have:
        op.drop_index("ix_trade_tp_levels_trade_id", table_name="trade_tp_levels")
        op.drop_table("trade_tp_levels")
