"""Подключение PostgreSQL и модели приложения"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from flask import current_app
from sqlalchemy import (
    JSON, BigInteger, CheckConstraint, ForeignKey, Identity, Index, String,
    UniqueConstraint, create_engine, func, inspect, select, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from .price_list import PRICE_RUBLE_DIGITS

CUSTOMER = "customer"
WORKER = "worker"
ADMIN = "admin"
ACTIVE = "active"
PENDING = "pending"
DISABLED = "disabled"
DRAFT_ORDER = text("status = 'draft'")
PRINT_KIND = "print"
SCHEMA_LOCK = 2

ACCESS_STATES = "access_state IN ('active', 'pending', 'disabled')"
TEMPORARY_EXPIRY = "(access_state = 'pending') = (temporary_password_expires_at IS NOT NULL)"


class Base(DeclarativeBase):
    """Базовый класс моделей базы данных"""


class User(Base):
    """Хранит учетную запись, роль и состояние доступа"""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('customer', 'worker', 'admin')", name="user_role"
        ),
        UniqueConstraint("login", name="user_login"),
        CheckConstraint(ACCESS_STATES, name="user_access_state"),
        CheckConstraint(TEMPORARY_EXPIRY, name="user_temporary_expiry"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    login: Mapped[str] = mapped_column(String(32))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    customer_category: Mapped[str | None] = mapped_column(String(16))
    study_group: Mapped[str | None] = mapped_column(String(32))
    category_details: Mapped[str | None] = mapped_column(String(120))
    name: Mapped[str | None] = mapped_column(String(100))
    access_state: Mapped[str] = mapped_column(String(16), server_default=ACTIVE)
    access_version: Mapped[int] = mapped_column(server_default="0")
    temporary_password_expires_at: Mapped[int | None] = mapped_column(BigInteger)


class LoginSession(Base):
    """Хранит данные сеанса пользователя"""

    __tablename__ = "login_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)


class PasswordAttempt(Base):
    """Хранит число попыток и срок ограничения"""

    __tablename__ = "password_attempts"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int]
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)


class Tariff(Base):
    """Хранит цену услуги в копейках и версию цены"""

    __tablename__ = "tariffs"
    __table_args__ = (
        CheckConstraint(
            f"price_kopecks BETWEEN 1 AND {10 ** (PRICE_RUBLE_DIGITS + 2) - 1}",
            name="tariff_price",
        ),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    price_kopecks: Mapped[int | None] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(server_default="0")


class Order(Base):
    """Хранит черновик или оформленный заказ"""

    __tablename__ = "orders"
    __table_args__ = (
        Index("one_order_draft", "customer_id", "kind", unique=True, postgresql_where=DRAFT_ORDER),
        Index("order_queue", "kind", "status", "submitted_at", "id"),
        CheckConstraint("(status = 'draft') = (submitted_at IS NULL)", name="order_submission"),
        CheckConstraint(
            "status IN ('draft', 'new', 'in_progress', 'waiting', 'ready', 'issued', 'cancelled') "
            "AND (status NOT IN ('in_progress', 'waiting', 'ready', 'issued') OR assignee_id IS NOT NULL) "
            "AND ((status IN ('draft', 'new', 'cancelled') AND started_at IS NULL) "
            "OR status IN ('in_progress', 'waiting') OR (status IN ('ready', 'issued') AND started_at IS NOT NULL)) "
            "AND (status <> 'draft' OR assignee_id IS NULL)",
            name="order_processing",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), default="draft")
    version: Mapped[int] = mapped_column(default=0)
    customer_name: Mapped[str] = mapped_column(String(100), default="")
    study_group: Mapped[str | None] = mapped_column(String(32))
    comment: Mapped[str] = mapped_column(String(500), default="")
    price: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    submitted_at: Mapped[int | None] = mapped_column(BigInteger)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[int | None] = mapped_column(BigInteger)
    assignee: Mapped[User | None] = relationship(foreign_keys=[assignee_id])
    documents: Mapped[list["OrderDocument"]] = relationship(
        order_by="OrderDocument.id", cascade="all, delete-orphan"
    )


class OrderDocument(Base):
    """Хранит сведения о PDF и его настройки печати"""

    __tablename__ = "order_documents"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    file_key: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    size: Mapped[int]
    pages: Mapped[int]
    page_range: Mapped[str] = mapped_column(String(300), default="")
    settings: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class OrderEvent(Base):
    """Хранит действие по заказу, его автора и время"""

    __tablename__ = "order_events"
    __table_args__ = (Index("order_event_history", "order_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(24))
    occurred_at: Mapped[int] = mapped_column(BigInteger)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    reason: Mapped[str | None] = mapped_column(String(500))
    actor: Mapped[User] = relationship(foreign_keys=[actor_id])
    assignee: Mapped[User | None] = relationship(foreign_keys=[assignee_id])


class OrderMessage(Base):
    """Хранит сообщение заказчика или ответственного по заказу"""

    __tablename__ = "order_messages"
    __table_args__ = (
        Index("order_message_thread", "order_id", "id"),
        UniqueConstraint("order_id", "author_id", "request_key", name="order_message_request"),
        CheckConstraint("char_length(body) BETWEEN 1 AND 2000", name="order_message_body"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    request_key: Mapped[str] = mapped_column(String(32))
    body: Mapped[str] = mapped_column(String(2000))
    sent_at: Mapped[int] = mapped_column(BigInteger)
    is_question: Mapped[bool] = mapped_column(default=False)
    author: Mapped[User] = relationship()


class OrderRead(Base):
    """Запоминает последнее прочитанное сообщение пользователя"""

    __tablename__ = "order_reads"
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("order_messages.id", ondelete="CASCADE"))


def configure_database(app):
    """Подключает PostgreSQL к приложению app и ограничивает ожидание соединения"""
    app.extensions["database"] = create_engine(
        app.config["DATABASE_URL"], pool_pre_ping=True, pool_timeout=5, hide_parameters=True
    )


def open_session():
    """Возвращает сессию SQLAlchemy для текущего приложения"""
    return Session(current_app.extensions["database"])


def print_draft_id(db, customer_id):
    """Возвращает или создает в db черновик заказчика с ID customer_id после блокировки учетной записи"""
    order = db.scalar(select(Order).where(
        Order.customer_id == customer_id, Order.kind == PRINT_KIND, DRAFT_ORDER,
    ))
    if order is None:
        order = Order(customer_id=customer_id, kind=PRINT_KIND)
        db.add(order)
        db.flush()
    return order.id


def prepare_schema(connection):
    """Создает или обновляет схему в транзакции соединения connection"""
    connection.execute(select(func.pg_advisory_xact_lock(SCHEMA_LOCK)))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    config.attributes["connection"] = connection
    schema = inspect(connection)
    if schema.has_table("orders") or schema.has_table("alembic_version"):
        command.upgrade(config, "head")
        Base.metadata.create_all(connection)
    else:
        Base.metadata.create_all(connection)
        command.stamp(config, "head")
