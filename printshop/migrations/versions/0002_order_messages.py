"""Добавляет переписку и ожидание уточнения"""

import sqlalchemy as sa
from alembic import op

revision = "0002_order_messages"
down_revision = "0001_order_processing"


def upgrade():
    """Расширяет состояния и создает таблицы переписки"""
    op.drop_constraint("order_processing", "orders", type_="check")
    op.create_check_constraint(
        "order_processing", "orders",
        "status IN ('draft', 'new', 'in_progress', 'waiting', 'ready', 'issued', 'cancelled') "
        "AND (status NOT IN ('in_progress', 'waiting', 'ready', 'issued') OR assignee_id IS NOT NULL) "
        "AND ((status IN ('draft', 'new', 'cancelled') AND started_at IS NULL) "
        "OR status IN ('in_progress', 'waiting') OR (status IN ('ready', 'issued') AND started_at IS NOT NULL)) "
        "AND (status <> 'draft' OR assignee_id IS NULL)",
    )
    op.create_table(
        "order_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("request_key", sa.String(32), nullable=False),
        sa.Column("body", sa.String(2000), nullable=False),
        sa.Column("sent_at", sa.BigInteger(), nullable=False),
        sa.Column("is_question", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("order_id", "author_id", "request_key", name="order_message_request"),
        sa.CheckConstraint("char_length(body) BETWEEN 1 AND 2000", name="order_message_body"),
    )
    op.create_index("order_message_thread", "order_messages", ["order_id", "id"])
    op.create_table(
        "order_reads",
        sa.Column("order_id", sa.BigInteger(), sa.ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), sa.ForeignKey("order_messages.id", ondelete="CASCADE"), nullable=False),
    )
