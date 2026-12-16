"""Подключение маршрутов и команд Flask"""

from os import getenv
from pathlib import Path
from secrets import token_hex

import click
from flask import Flask, current_app, render_template
from flask.cli import with_appcontext
from psycopg.errors import UndefinedTable
from sqlalchemy import URL
from sqlalchemy.exc import OperationalError, ProgrammingError, TimeoutError as PoolTimeout
from werkzeug.exceptions import SecurityError, ServiceUnavailable

from .accounts import accounts, create_admin
from .auth import auth
from .cabinet import cabinet
from .database import configure_database, open_session, prepare_schema
from .orders.drafts import clean_print_files, printing
from .orders.views import ORDER_STATUSES, order_date, orders
from .price_list import TARIFF_GROUPS, format_price
from .reports import reports
from .tariffs import public_price_list, seed_tariffs

SECRET_KEY_FILE = "secret_key"
ERROR_PAGES = {
    400: ("Запрос не выполнен", "Обновите страницу и попробуйте снова"),
    403: ("Доступ закрыт", "У вашей учетной записи нет доступа к этой странице"),
    404: ("Страница не найдена", "Проверьте адрес или вернитесь на главную"),
    405: ("Действие недоступно", "Вернитесь на страницу и повторите действие"),
    409: ("Доступ уже изменен", "Откройте карточку сотрудника заново"),
    413: ("Запрос слишком большой", "Сократите введенные данные и попробуйте снова"),
    429: ("Слишком много попыток", "Подождите несколько минут и попробуйте снова"),
    500: ("Запрос не выполнен", "Попробуйте снова немного позже"),
    503: ("Сервис временно недоступен", "Попробуйте снова немного позже"),
}


def index():
    """Возвращает главную страницу"""
    return render_template("index.html")


def about():
    """Возвращает страницу с темой проекта и фамилией исполнителя"""
    return render_template("about.html")


def render_http_error(error):
    """Возвращает страницу ошибки с кодом и заголовками HTTP из error"""
    if isinstance(error, SecurityError):
        return "Недопустимый адрес сайта", 400
    title, message = ERROR_PAGES[error.code]
    response = error.get_response()
    context = {"public_prices": None} if error.code >= 500 else {}
    response.set_data(render_template("error.html", title=title, message=message, **context))
    return response


def database_unavailable(error):
    """Записывает ошибку подключения или ожидания error и возвращает ответ 503"""
    if isinstance(error, ProgrammingError) and not isinstance(error.orig, UndefinedTable):
        raise error
    current_app.logger.error("База данных недоступна", exc_info=error)
    return render_http_error(ServiceUnavailable())


@click.command("init-db", help="Подготовить базу и ключ Flask")
@with_appcontext
def init_db():
    """Обновляет схему, наполняет прайс и сохраняет ключ Flask"""
    with open_session() as db, db.begin():
        prepare_schema(db.connection())
        seed_tariffs(db)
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
    """Создает и возвращает приложение Flask

    config переопределяет настройки окружения
    instance_path задает абсолютный путь к данным
    """
    if instance_path is None:
        instance_path = str(Path(__file__).resolve().parents[1] / "instance")
    app = Flask(__name__, instance_path=instance_path)
    app.config.from_mapping(
        DATABASE_URL=URL.create(
            "postgresql+psycopg", username="printshop", password=getenv("PRINTSHOP_DB_PASSWORD"),
            host="db", database="printshop",
            query={"connect_timeout": "5", "options": "-c lock_timeout=5000 -c statement_timeout=15000"},
        ),
        LOGIN_SESSION_LIFETIME=8 * 60 * 60,
        MAX_CONTENT_LENGTH=16_384,
        SESSION_COOKIE_SAMESITE="Lax",
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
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
    app.add_template_global(public_price_list, "get_public_prices")
    app.add_template_global(TARIFF_GROUPS, "tariff_groups")
    app.add_template_filter(format_price, "rubles")
    app.add_template_filter(order_date, "order_date")
    app.add_template_global(ORDER_STATUSES, "order_statuses")
    app.add_url_rule("/", view_func=index)
    app.add_url_rule("/about", view_func=about)
    for status in ERROR_PAGES:
        app.register_error_handler(status, render_http_error)
    app.register_error_handler(OperationalError, database_unavailable)
    app.register_error_handler(ProgrammingError, database_unavailable)
    app.register_error_handler(PoolTimeout, database_unavailable)
    app.register_blueprint(accounts)
    app.register_blueprint(auth)
    app.register_blueprint(cabinet)
    app.register_blueprint(printing)
    app.register_blueprint(orders)
    app.register_blueprint(reports)
    app.cli.add_command(init_db)
    app.cli.add_command(create_admin)
    app.cli.add_command(clean_print_files)
    return app
