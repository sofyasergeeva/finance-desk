"""Регистрация заказчика и создание администратора"""

from sqlite3 import SQLITE_CONSTRAINT_UNIQUE

import click
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.cli import with_appcontext
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from auth import LOGIN_PATTERN, PASSWORD_MAX_LENGTH, csrf_token, valid_csrf_token
from database import ADMIN, CUSTOMER, User, open_session

accounts = Blueprint("accounts", __name__)

CUSTOMER_CATEGORIES = {
    "student": "Студент ОКЭИ",
    "teacher": "Преподаватель ОКЭИ",
    "staff": "Сотрудник ОКЭИ",
    "other": "Другое",
}
PASSWORD_MIN_LENGTH = 15
REGISTRATION_CSRF_KEY = "registration_token"


def validate_credentials(login, password):
    """Возвращает ошибки логина и пароля по полям

    Логин передается без пробелов по краям
    """
    errors = {}
    if not LOGIN_PATTERN.fullmatch(login):
        errors["login"] = "Введите логин в указанном формате"
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        errors["password"] = (
            f"Введите от {PASSWORD_MIN_LENGTH} "
            f"до {PASSWORD_MAX_LENGTH} символов"
        )
    return errors


def save_account(user, password):
    """Сохраняет учетную запись с хешем проверенного пароля

    Возвращает True при сохранении или False, если логин занят
    """
    user.password_hash = generate_password_hash(password)
    try:
        with open_session() as db, db.begin():
            db.add(user)
    except IntegrityError as error:
        if error.orig.sqlite_errorcode != SQLITE_CONSTRAINT_UNIQUE:
            raise
        return False
    return True


@accounts.route("/register", methods=["GET", "POST"])
def register():
    """Показывает форму и сохраняет учетную запись заказчика"""
    if not current_app.secret_key:
        return render_template("register.html", unavailable=True), 503

    fields = {}
    errors = {}
    if request.method == "POST":
        if not valid_csrf_token(REGISTRATION_CSRF_KEY):
            return render_template("register.html", invalid_token=True), 400

        fields = {
            "login": request.form.get("login", "").strip(),
            "customer_category": request.form.get("customer_category", ""),
            "study_group": "",
            "category_details": "",
        }
        category = fields["customer_category"]
        group = None
        password = request.form.get("password", "")
        password_repeat = request.form.get("password_repeat", "")
        errors = validate_credentials(fields["login"], password)
        if not password_repeat:
            errors["password_repeat"] = "Повторите пароль"
        elif password != password_repeat:
            errors["password_repeat"] = "Пароли не совпадают"
        if category not in CUSTOMER_CATEGORIES:
            errors["customer_category"] = "Выберите категорию"
        elif category == "student":
            fields["study_group"] = request.form.get("study_group", "")
            group = " ".join(fields["study_group"].split()).upper()
            if not any(char.isalnum() for char in group):
                errors["study_group"] = "Укажите учебную группу"
            elif len(group) > 32:
                errors["study_group"] = "Введите не более 32 символов"
        elif category == "other":
            details = request.form.get("category_details", "").strip()
            fields["category_details"] = details
            if len(details) > 120:
                errors["category_details"] = "Введите не более 120 символов"

        if not errors:
            user = User(
                login=fields["login"].lower(),
                role=CUSTOMER,
                customer_category=category,
                study_group=group,
                category_details=fields["category_details"] or None,
            )
            if save_account(user, password):
                session.pop(REGISTRATION_CSRF_KEY, None)
                flash("Учетная запись создана", "registration")
                return redirect(url_for("accounts.register"), code=303)
            errors["login"] = "Этот логин недоступен"

    return render_template(
        "register.html",
        categories=CUSTOMER_CATEGORIES,
        csrf_token=csrf_token(REGISTRATION_CSRF_KEY),
        fields=fields,
        errors=errors,
    ), 422 if errors else 200


@click.command("create-admin", help="Создать учетную запись администратора")
@click.option("--login", prompt="Логин")
@with_appcontext
def create_admin(login):
    """Создает администратора с указанным логином через консоль"""
    login = login.strip()
    click.echo("Символы пароля не отображаются. После ввода нажмите Enter")
    prompt = (
        f"Пароль (от {PASSWORD_MIN_LENGTH} до {PASSWORD_MAX_LENGTH} символов)"
    )
    while True:
        password = click.prompt(prompt, hide_input=True)
        errors = validate_credentials(login, password)
        if "login" in errors:
            raise click.ClickException(errors["login"])
        if "password" in errors:
            click.echo(f"{errors['password']}. Попробуйте снова", err=True)
            continue
        if click.prompt("Повторите пароль", hide_input=True) == password:
            break
        click.echo("Пароли не совпадают. Введите пароль заново", err=True)

    if not save_account(User(login=login.lower(), role=ADMIN), password):
        raise click.ClickException("Этот логин недоступен")
    click.echo("Учетная запись администратора создана")
