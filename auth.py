"""Вход, выход и проверка прав пользователей"""

import re
import secrets
from functools import wraps
from hashlib import sha256
from time import time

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
from sqlalchemy import delete, select
from werkzeug.security import check_password_hash, generate_password_hash

from database import ADMIN, CUSTOMER, WORKER, LoginSession, User, open_session

auth = Blueprint("auth", __name__)
LOGIN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,31}")
PASSWORD_MAX_LENGTH = 128
AUTH_CSRF_KEY = "auth_csrf_token"
CABINET_ENDPOINTS = {
    CUSTOMER: "cabinet.customer",
    WORKER: "cabinet.worker",
    ADMIN: "cabinet.admin",
}
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


def _token_digest(token):
    """Возвращает хеш токена сеанса"""
    return sha256(token.encode()).hexdigest()


def csrf_token(key):
    """Возвращает токен формы по ключу и создает его при необходимости"""
    if key not in session:
        session[key] = secrets.token_urlsafe(32)
    return session[key]


def valid_csrf_token(key):
    """Сверяет токен формы с токеном по ключу в сессии Flask"""
    expected = session.get(key)
    submitted = request.form.get("csrf_token", "")
    return isinstance(expected, str) and secrets.compare_digest(
        expected.encode(), submitted.encode()
    )


def start_session(login, password):
    """Открывает сеанс по логину и паролю

    Возвращает токен и роль при входе или None при отказе
    """
    if not LOGIN_PATTERN.fullmatch(login) or not 0 < len(password) <= PASSWORD_MAX_LENGTH:
        return None

    with open_session() as db, db.begin():
        user = db.scalar(select(User).where(User.login == login.lower()))
        password_hash = user.password_hash if user else DUMMY_PASSWORD_HASH
        if not check_password_hash(password_hash, password) or not user:
            return None
        if user.role not in CABINET_ENDPOINTS:
            return None

        now = int(time())
        token = secrets.token_urlsafe(32)
        db.execute(delete(LoginSession).where(LoginSession.expires_at <= now))
        db.add(
            LoginSession(
                token_hash=_token_digest(token),
                user_id=user.id,
                expires_at=now + current_app.config["LOGIN_SESSION_LIFETIME"],
            )
        )
        return token, user.role


def resolve_session(token):
    """Находит пользователя по токену и удаляет просроченный сеанс"""
    token_hash = _token_digest(token)
    now = int(time())
    with open_session() as db:
        record = db.execute(
            select(User.id, User.login, User.role, LoginSession.expires_at)
            .join(LoginSession, LoginSession.user_id == User.id)
            .where(LoginSession.token_hash == token_hash)
        ).one_or_none()
        if record and record.expires_at > now and record.role in CABINET_ENDPOINTS:
            return record
        if record and record.expires_at <= now:
            db.execute(delete(LoginSession).where(LoginSession.token_hash == token_hash))
            db.commit()
    return None


def revoke_session(token):
    """Удаляет сеанс по токену"""
    with open_session() as db, db.begin():
        db.execute(delete(LoginSession).where(LoginSession.token_hash == _token_digest(token)))


@auth.before_app_request
def load_user():
    """Загружает пользователя для текущего запроса"""
    g.user = None
    if request.endpoint == "static":
        return

    token = session.get("login_token")
    if not isinstance(token, str) or not token:
        return

    g.user = resolve_session(token)
    if g.user is None:
        session.clear()
        flash("Сеанс завершен. Войдите снова", "auth")
    else:
        g.cabinet_url = url_for(CABINET_ENDPOINTS[g.user.role])
        g.logout_csrf_token = csrf_token(AUTH_CSRF_KEY)


def require_role(role):
    """Возвращает декоратор доступа для указанной роли"""

    def decorate(view):
        """Добавляет проверку роли к обработчику"""

        @wraps(view)
        def guarded(*args, **kwargs):
            """Проверяет роль и передает аргументы обработчику"""
            if g.user is None:
                return redirect(url_for("auth.login"))
            if g.user.role != role:
                abort(403)
            return view(*args, **kwargs)

        return guarded

    return decorate


@auth.route("/login", methods=["GET", "POST"])
def login():
    """Показывает форму входа и открывает кабинет после проверки"""
    if not current_app.secret_key:
        abort(503)
    if g.user is not None:
        return redirect(g.cabinet_url)

    login_value = ""
    error = None
    status = 200
    if request.method == "POST":
        login_value = request.form.get("login", "").strip()
        if not valid_csrf_token(AUTH_CSRF_KEY):
            error = "Не удалось подтвердить отправку формы. Попробуйте снова"
            status = 400
        else:
            password = request.form.get("password", "")
            authenticated = start_session(login_value, password)
            if authenticated:
                token, role = authenticated
                session.clear()
                session["login_token"] = token
                csrf_token(AUTH_CSRF_KEY)
                return redirect(url_for(CABINET_ENDPOINTS[role]), code=303)
            error = "Неверный логин или пароль"
            status = 422

    return render_template(
        "login.html",
        fields={"login": login_value[:32]},
        errors={},
        error=error,
        csrf_token=csrf_token(AUTH_CSRF_KEY),
    ), status


@auth.post("/logout")
def logout():
    """Завершает текущий сеанс и перенаправляет на главную"""
    if g.user is None:
        return redirect(url_for("auth.login"), code=303)
    if not valid_csrf_token(AUTH_CSRF_KEY):
        return render_template(
            "error.html",
            title="Выход не выполнен",
            message="Обновите страницу и попробуйте снова",
        ), 400

    revoke_session(session["login_token"])
    session.clear()
    return redirect(url_for("index"), code=303)


@auth.after_app_request
def protect_page_response(response):
    """Добавляет к ответу запрет на кеширование и встраивание страницы"""
    if request.endpoint != "static":
        response.cache_control.no_store = True
        response.headers["X-Frame-Options"] = "DENY"
    return response
