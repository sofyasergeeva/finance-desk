"""Учетные записи и смена пароля"""

import secrets
from time import time

import click
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.cli import with_appcontext
from psycopg.errors import UniqueViolation
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from .auth import (
    AUTH_CSRF_KEY,
    LOGIN_PATTERN,
    PASSWORD_MAX_LENGTH,
    csrf_token,
    lock_account,
    password_matches,
    release_password_attempt,
    require_role,
    reserve_password_attempt,
    revoke_user_sessions,
    valid_csrf_token,
)
from .database import ACTIVE, ADMIN, CUSTOMER, DISABLED, PENDING, WORKER, User, open_session

accounts = Blueprint("accounts", __name__)

CUSTOMER_CATEGORIES = {
    "student": "Студент ОКЭИ",
    "teacher": "Преподаватель ОКЭИ",
    "staff": "Сотрудник ОКЭИ",
    "other": "Другое",
}
PASSWORD_MIN_LENGTH = 12
TEMPORARY_PASSWORD_LIFETIME = 24 * 60 * 60
REGISTRATION_CSRF_KEY = "registration_token"
PASSWORD_HINT = f"От {PASSWORD_MIN_LENGTH} до {PASSWORD_MAX_LENGTH} символов"


def login_error(login):
    """Возвращает ошибку формата login или None для допустимого логина"""
    if not LOGIN_PATTERN.fullmatch(login):
        return "Введите логин в указанном формате"
    return None


def password_errors(password, repeat=None):
    """Возвращает ошибки длины password и совпадения с repeat, если повтор передан"""
    errors = {}
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        errors["password"] = (
            f"Введите от {PASSWORD_MIN_LENGTH} "
            f"до {PASSWORD_MAX_LENGTH} символов"
        )
    if repeat == "":
        errors["password_repeat"] = "Повторите пароль"
    elif repeat is not None and repeat != password:
        errors["password_repeat"] = "Пароли не совпадают"
    return errors


def validate_credentials(login, password, password_repeat=None):
    """Возвращает ошибки полей login, password и необязательного password_repeat"""
    errors = password_errors(password, password_repeat)
    if error := login_error(login):
        errors["login"] = error
    return errors


def customer_details(form):
    """Возвращает поля из form, нормализованную учебную группу и ошибки"""
    category = form.get("customer_category", "")
    fields = {"customer_category": category, "study_group": "", "category_details": ""}
    errors = {}
    group = None
    if category not in CUSTOMER_CATEGORIES:
        errors["customer_category"] = "Выберите категорию"
    elif category == "student":
        fields["study_group"] = form.get("study_group", "")
        group = " ".join(fields["study_group"].split()).upper()
        if "\0" in group or not any(char.isalnum() for char in group):
            errors["study_group"] = "Укажите учебную группу"
        elif len(group) > 32:
            errors["study_group"] = "Введите не более 32 символов"
    elif category == "other":
        details = form.get("category_details", "").strip()
        fields["category_details"] = details
        if "\0" in details:
            errors["category_details"] = "Проверьте введенные данные"
        elif len(details) > 120:
            errors["category_details"] = "Введите не более 120 символов"
    return fields, group, errors


def validate_name(value, *, required=True):
    """Возвращает нормализованное имя value и ошибку, required требует непустое имя"""
    name = " ".join(value.split())
    if len(name) > 100 or (name and not name.isprintable()) or (required and not name):
        return name, "Введите имя от 1 до 100 символов"
    return name, None


@accounts.route("/cabinet/profile", methods=["GET", "POST"])
@require_role(CUSTOMER, WORKER, ADMIN)
def profile():
    """Показывает и сохраняет личные данные текущей учетной записи"""
    errors = {}
    user = g.user
    fields = {"name": user.name or "", "customer_category": user.customer_category or "",
              "study_group": user.study_group or "", "category_details": user.category_details or ""}
    if request.method == "POST":
        if not valid_csrf_token(AUTH_CSRF_KEY):
            abort(400)
        fields["name"], name_error = validate_name(request.form.get("name", ""))
        if name_error:
            errors["name"] = name_error
        if user.role == CUSTOMER:
            details, group, detail_errors = customer_details(request.form)
            fields.update(details)
            errors.update(detail_errors)
        if not errors:
            with open_session() as db, db.begin():
                account = lock_account(db, write=True)
                account.name = fields["name"]
                if user.role == CUSTOMER:
                    account.customer_category = fields["customer_category"]
                    account.study_group = group
                    account.category_details = fields["category_details"] or None
            flash("Профиль сохранен", "profile")
            return redirect(url_for("accounts.profile"), code=303)
    return render_template(
        "profile.html", fields=fields, errors=errors,
        categories=CUSTOMER_CATEGORIES, csrf_token=csrf_token(AUTH_CSRF_KEY),
    ), 422 if errors else 200


def commit_account(db):
    """Фиксирует изменения в db и возвращает False, если логин занят"""
    try:
        db.commit()
    except IntegrityError as error:
        if not isinstance(error.orig, UniqueViolation) or error.orig.diag.constraint_name != "user_login":
            raise
        db.rollback()
        return False
    return True


def save_account(user, password):
    """Сохраняет user с хешем проверенного password и возвращает признак успеха"""
    user.password_hash = generate_password_hash(password)
    with open_session() as db:
        db.add(user)
        return commit_account(db)


def _temporary_password():
    """Возвращает временный пароль и данные для его сохранения"""
    password = secrets.token_urlsafe(24)
    return password, {
        "password_hash": generate_password_hash(password),
        "access_state": PENDING,
        "temporary_password_expires_at": int(time()) + TEMPORARY_PASSWORD_LIFETIME,
    }


def find_worker(db, user_id):
    """Ищет сотрудника с ID user_id в db и возвращает его или None"""
    if not 1 <= user_id <= 2**63 - 1:
        return None
    return db.scalar(select(User).where(User.id == user_id, User.role == WORKER))


def save_worker(db, worker, name, login):
    """Сохраняет name и login сотрудника worker в db

    При worker равном None создает учетную запись и выдает временный пароль
    Возвращает ID и пароль, если он выдан, или None, если логин занят
    """
    password = None
    login = login.lower()
    if worker is None:
        password, access = _temporary_password()
        worker = User(role=WORKER, **access)
        db.add(worker)
    elif worker.login != login:
        worker.access_version = User.access_version + 1
    worker.name = name
    worker.login = login
    return (worker.id, password) if commit_account(db) else None


def change_worker_access(db, worker, *, issue):
    """Меняет доступ сотрудника worker в db и отзывает его сеансы

    При issue выдает пароль, иначе отключает доступ
    Возвращает логин и пароль, если он выдан, или None при устаревшей версии
    """
    if issue:
        password, values = _temporary_password()
    else:
        password = None
        values = {"access_state": DISABLED, "temporary_password_expires_at": None}
    login = db.scalar(
        update(User)
        .where(
            User.id == worker.id,
            User.role == WORKER,
            User.access_version == worker.access_version,
        )
        .values(**values, access_version=User.access_version + 1)
        .returning(User.login)
    )
    if login is None:
        return None
    revoke_user_sessions(db, worker.id)
    db.commit()
    return login, password


def replace_password(login, current_password, new_password, reservation, *, activation, user_id):
    """Заменяет current_password на new_password для login и отзывает сеансы

    При activation проверяет временный пароль, иначе сверяет user_id
    Возвращает признак успеха и при успехе снимает попытку reservation
    """
    with open_session() as db, db.begin():
        query = select(User).where(User.login == login.lower())
        if activation:
            query = query.where(
                User.role == WORKER,
                User.access_state == PENDING,
                User.temporary_password_expires_at > int(time()),
            )
        else:
            query = query.where(User.id == user_id, User.access_state == ACTIVE)
        user = db.scalar(query)
        if not password_matches(current_password, user.password_hash if user else None):
            return False

        password_hash = generate_password_hash(new_password)
        change = (
            update(User)
            .where(
                User.id == user.id,
                User.login == user.login,
                User.role == user.role,
                User.access_state == user.access_state,
                User.access_version == user.access_version,
            )
            .values(
                password_hash=password_hash,
                access_state=ACTIVE,
                temporary_password_expires_at=None,
                access_version=User.access_version + 1,
            )
        )
        if activation:
            change = change.where(User.temporary_password_expires_at > func.extract("epoch", func.clock_timestamp()))
        if db.execute(change).rowcount != 1:
            return False
        revoke_user_sessions(db, user.id)
        release_password_attempt(db, reservation)
        return True


@accounts.route("/activate", methods=["GET", "POST"], defaults={"activation": True}, endpoint="activate")
@accounts.route("/password", methods=["GET", "POST"], defaults={"activation": False}, endpoint="password")
def password_form(activation):
    """Возвращает форму активации при activation или смены пароля и обрабатывает ее отправку"""
    if not current_app.secret_key:
        abort(503)
    if activation and g.user is not None:
        return redirect(g.cabinet_url)
    if not activation and g.user is None:
        return redirect(url_for("auth.login"))

    login = "" if activation else g.user.login
    errors = {}
    if request.method == "POST":
        if not valid_csrf_token(AUTH_CSRF_KEY):
            abort(400)
        if activation:
            login = request.form.get("login", "").strip()
        current_password = request.form.get("current_password", "")
        password = request.form.get("password", "")
        errors = validate_credentials(login, password, request.form.get("password_repeat", ""))
        if current_password and password == current_password:
            errors.setdefault(
                "password",
                "Новый пароль должен отличаться от временного" if activation
                else "Новый пароль должен отличаться от текущего",
            )
        if not errors:
            reservation = reserve_password_attempt(login)
            if replace_password(
                login, current_password, password, reservation,
                activation=activation, user_id=None if activation else g.user.id,
            ):
                session.clear()
                flash("Пароль сохранен. Войдите с новым паролем", "auth")
                return redirect(url_for("auth.login"), code=303)
            errors["current_password"] = (
                "Проверьте логин, временный пароль и срок его действия" if activation
                else "Неверный текущий пароль"
            )

    return render_template(
        "password.html",
        activation=activation,
        csrf_token=csrf_token(AUTH_CSRF_KEY),
        fields={"login": login[:32]},
        errors=errors,
        password_hint=PASSWORD_HINT,
    ), 422 if errors else 200


@accounts.route("/register", methods=["GET", "POST"])
def register():
    """Показывает форму и сохраняет учетную запись заказчика"""
    purpose = "print" if request.args.get("purpose") == "print" else None
    if not current_app.secret_key:
        return render_template("register.html", unavailable=True), 503

    fields = {}
    errors = {}
    if request.method == "POST":
        if not valid_csrf_token(REGISTRATION_CSRF_KEY):
            return render_template("register.html", invalid_token=True, purpose=purpose), 400

        fields, group, errors = customer_details(request.form)
        fields["name"], name_error = validate_name(request.form.get("name", ""))
        if name_error:
            errors["name"] = name_error
        fields["login"] = request.form.get("login", "").strip()
        password = request.form.get("password", "")
        password_repeat = request.form.get("password_repeat", "")
        errors.update(validate_credentials(fields["login"], password, password_repeat))

        if not errors:
            user = User(
                login=fields["login"].lower(),
                name=fields["name"],
                role=CUSTOMER,
                customer_category=fields["customer_category"],
                study_group=group,
                category_details=fields["category_details"] or None,
            )
            if save_account(user, password):
                session.pop(REGISTRATION_CSRF_KEY, None)
                flash("Учетная запись создана", "registration")
                return redirect(url_for("accounts.register", purpose=purpose), code=303)
            errors["login"] = "Этот логин недоступен"

    return render_template(
        "register.html",
        categories=CUSTOMER_CATEGORIES,
        csrf_token=csrf_token(REGISTRATION_CSRF_KEY),
        fields=fields,
        errors=errors,
        password_hint=PASSWORD_HINT,
        purpose=purpose,
    ), 422 if errors else 200


@click.command("create-admin", help="Создать учетную запись администратора")
@click.option("--login", prompt="Логин")
@with_appcontext
def create_admin(login):
    """Создает администратора с логином login и паролем из консоли"""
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
