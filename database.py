"""Настройка SQLite и модель учетной записи"""

from pathlib import Path

from flask import current_app
from sqlalchemy import URL, CheckConstraint, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

CUSTOMER = "customer"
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


def configure_database(app):
    """Подключает SQLite к приложению

    app: Приложение Flask с путем к базе в настройках
    """
    url = URL.create("sqlite", database=str(app.config["DATABASE"]))
    app.extensions["database"] = create_engine(url, hide_parameters=True)


def open_session():
    """Возвращает сессию SQLAlchemy для текущего приложения"""
    return Session(current_app.extensions["database"])


def create_tables():
    """Создает отсутствующие таблицы в локальной базе"""
    directory = Path(current_app.config["DATABASE"]).parent
    directory.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(current_app.extensions["database"])
