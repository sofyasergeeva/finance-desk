"""Настройка SQLite и модели приложения"""

from pathlib import Path

from flask import current_app
from sqlalchemy import URL, CheckConstraint, ForeignKey, String, create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

CUSTOMER = "customer"
WORKER = "worker"
ADMIN = "admin"
ACTIVE = "active"
PENDING = "pending"
DISABLED = "disabled"
PRICE_RUBLE_DIGITS = 9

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
        CheckConstraint(ACCESS_STATES, name="user_access_state"),
        CheckConstraint(TEMPORARY_EXPIRY, name="user_temporary_expiry"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(32), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    customer_category: Mapped[str | None] = mapped_column(String(16))
    study_group: Mapped[str | None] = mapped_column(String(32))
    category_details: Mapped[str | None] = mapped_column(String(120))
    name: Mapped[str | None] = mapped_column(String(100))
    access_state: Mapped[str] = mapped_column(String(16), server_default=ACTIVE)
    access_version: Mapped[int] = mapped_column(server_default="0")
    temporary_password_expires_at: Mapped[int | None]


class LoginSession(Base):
    """Хранит данные сеанса пользователя"""

    __tablename__ = "login_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[int] = mapped_column(index=True)


class PasswordAttempt(Base):
    """Хранит число попыток и срок ограничения"""

    __tablename__ = "password_attempts"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int]
    expires_at: Mapped[int] = mapped_column(index=True)


class Tariff(Base):
    """Хранит цену услуги в копейках и версию цены"""

    __tablename__ = "tariffs"
    __table_args__ = (
        CheckConstraint(
            "price_kopecks IS NULL OR "
            "(typeof(price_kopecks) = 'integer' AND "
            f"price_kopecks BETWEEN 1 AND {10 ** (PRICE_RUBLE_DIGITS + 2) - 1})",
            name="tariff_price",
        ),
    )

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    price_kopecks: Mapped[int | None]
    version: Mapped[int] = mapped_column(server_default="0")


def enable_foreign_keys(connection, _record):
    """Включает внешние ключи для соединения SQLite"""
    connection.execute("PRAGMA foreign_keys = ON").close()


def configure_database(app):
    """Подключает SQLite по пути из настроек приложения"""
    url = URL.create("sqlite", database=str(app.config["DATABASE"]))
    engine = create_engine(url, hide_parameters=True)
    event.listen(engine, "connect", enable_foreign_keys)
    app.extensions["database"] = engine


def open_session():
    """Возвращает сессию SQLAlchemy для текущего приложения"""
    return Session(current_app.extensions["database"])


def create_tables():
    """Создает таблицы и добавляет поля доступа в существующую базу"""
    directory = Path(current_app.config["DATABASE"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    fields = {
        "name": "VARCHAR(100)",
        "access_state": f"VARCHAR(16) NOT NULL DEFAULT '{ACTIVE}' CHECK ({ACCESS_STATES})",
        "access_version": "INTEGER NOT NULL DEFAULT 0",
        "temporary_password_expires_at": f"INTEGER CHECK ({TEMPORARY_EXPIRY})",
    }
    with current_app.extensions["database"].connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        Base.metadata.create_all(connection)
        columns = {column["name"] for column in inspect(connection).get_columns("users")}
        for name, definition in fields.items():
            if name not in columns:
                connection.exec_driver_sql(f"ALTER TABLE users ADD COLUMN {name} {definition}")
        connection.commit()
