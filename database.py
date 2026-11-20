"""Настройка SQLite, учетные записи и сеансы"""

from pathlib import Path

from flask import current_app
from sqlalchemy import URL, CheckConstraint, ForeignKey, String, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

CUSTOMER = "customer"
WORKER = "worker"
ADMIN = "admin"


class Base(DeclarativeBase):
    """Базовый класс моделей базы данных"""


class User(Base):
    """Учетная запись с ролью и данными заказчика"""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('customer', 'worker', 'admin')", name="user_role"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(32), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    customer_category: Mapped[str | None] = mapped_column(String(16))
    study_group: Mapped[str | None] = mapped_column(String(32))
    category_details: Mapped[str | None] = mapped_column(String(120))


class LoginSession(Base):
    """Хранит данные сеанса пользователя"""

    __tablename__ = "login_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[int] = mapped_column(index=True)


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
    """Создает недостающие таблицы"""
    directory = Path(current_app.config["DATABASE"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(current_app.extensions["database"])
