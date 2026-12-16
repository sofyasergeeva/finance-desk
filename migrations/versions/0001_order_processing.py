"""Добавляет обработку и историю заказов"""

import sqlalchemy as sa
from alembic import op

revision = "0001_order_processing"
down_revision = None


def upgrade():
    """Расширяет заказы и восстанавливает историю по времени оформления"""
    op.add_column("orders", sa.Column("assignee_id", sa.BigInteger(), sa.ForeignKey("users.id")))
    op.add_column("orders", sa.Column("started_at", sa.BigInteger()))
    op.create_index("order_queue", "orders", ["kind", "status", "submitted_at", "id"])
    op.create_check_constraint(
        "order_processing", "orders",
        "status IN ('draft', 'new', 'in_progress', 'ready', 'issued', 'cancelled') "
        "AND (status NOT IN ('in_progress', 'ready', 'issued') OR assignee_id IS NOT NULL) "
        "AND ((status IN ('draft', 'new', 'cancelled') AND started_at IS NULL) "
        "OR status = 'in_progress' OR (status IN ('ready', 'issued') AND started_at IS NOT NULL)) "
        "AND (status <> 'draft' OR assignee_id IS NULL)",
    )
    op.create_table(
        "order_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("occurred_at", sa.BigInteger(), nullable=False),
        sa.Column("assignee_id", sa.BigInteger(), sa.ForeignKey("users.id")),
        sa.Column("reason", sa.String(500)),
    )
    op.create_index("order_event_history", "order_events", ["order_id", "id"])
    op.execute(
        "INSERT INTO order_events (order_id, actor_id, action, occurred_at) "
        "SELECT id, customer_id, 'submitted', submitted_at FROM orders WHERE submitted_at IS NOT NULL"
    )
