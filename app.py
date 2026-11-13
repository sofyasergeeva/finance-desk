"""Подключение маршрутов и команд Flask"""

from os import getenv
from pathlib import Path
from secrets import token_hex

import click
from flask import Flask, current_app, render_template
from flask.cli import with_appcontext

from accounts import accounts, create_admin
from database import configure_database, create_tables

SECRET_KEY_FILE = "secret_key"


def index():
    """Возвращает HTML главной страницы"""
    return render_template("index.html")


def not_found(_error):
    """Возвращает страницу ошибки и статус 404

    _error: Ошибка от Flask
    """
    return render_template("404.html"), 404


@click.command("init-db", help="Подготовить локальную базу и ключ Flask")
@with_appcontext
def init_db():
    """Готовит таблицы SQLite и локальный ключ Flask"""
    create_tables()
    if not current_app.secret_key:
        directory = Path(current_app.instance_path)
        directory.mkdir(parents=True, exist_ok=True)
        key_file = directory / SECRET_KEY_FILE
        try:
            with key_file.open("x", encoding="ascii") as file:
                file.write(token_hex(32) + "\n")
        except FileExistsError:
            if not key_file.read_text(encoding="ascii").strip():
                raise click.ClickException("Файл instance/secret_key пуст")
    click.echo("База данных готова")


def create_app(config=None, *, instance_path=None):
    """Возвращает приложение Flask с маршрутами и командами

    config: Настройки с приоритетом над окружением
    instance_path: Абсолютный путь к локальным данным
    """
    app = Flask(__name__, instance_path=instance_path)
    app.config.from_mapping(
        DATABASE=Path(app.instance_path) / "printshop.sqlite3",
        SESSION_COOKIE_SAMESITE="Lax",
    )
    app.config.from_prefixed_env()
    app.secret_key = getenv("FLASK_SECRET_KEY", app.secret_key)
    if config is not None:
        app.config.update(config)
    if not app.secret_key:
        key_file = Path(app.instance_path) / SECRET_KEY_FILE
        if key_file.is_file():
            app.secret_key = key_file.read_text(encoding="ascii").strip()
    configure_database(app)
    app.add_url_rule("/", view_func=index)
    app.register_error_handler(404, not_found)
    app.register_blueprint(accounts)
    app.cli.add_command(init_db)
    app.cli.add_command(create_admin)
    return app
