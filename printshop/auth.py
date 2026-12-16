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
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from werkzeug.exceptions import SecurityError, TooManyRequests
from werkzeug.security import check_password_hash, generate_password_hash

from .database import (
    ACTIVE, ADMIN, CUSTOMER, WORKER, LoginSession, PasswordAttempt, User, open_session, print_draft_id,
)

auth = Blueprint("auth", __name__)
LOGIN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,31}")
PASSWORD_MAX_LENGTH = 128
PASSWORD_ATTEMPT_WINDOW = 5 * 60
PASSWORD_ATTEMPT_LIMIT = 8
PASSWORD_ADDRESS_LIMIT = 30
AUTH_CSRF_KEY = "auth_csrf_token"
CABINET_ENDPOINTS = {
    CUSTOMER: "cabinet.customer",
    WORKER: "cabinet.worker",
    ADMIN: "cabinet.admin",
}
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


def _digest(value):
    """Возвращает SHA-256 строки value в шестнадцатеричном виде"""
    return sha256(value.encode()).hexdigest()


def csrf_token(key):
    """Возвращает токен формы из сессии по key и создает его при необходимости"""
    if key not in session:
        session[key] = secrets.token_urlsafe(32)
    return session[key]


def valid_csrf_token(key):
    """Возвращает признак совпадения токена формы с токеном по key в сессии"""
    expected = session.get(key)
    submitted = request.form.get("csrf_token", "")
    return isinstance(expected, str) and secrets.compare_digest(
        expected.encode(), submitted.encode()
    )


def reserve_password_attempt(login):
    """Учитывает попытку по адресу и login, возвращает ключ и срок счетчика для допустимого логина"""
    now = int(time())
    expires_at = now + PASSWORD_ATTEMPT_WINDOW
    checks = [
        ("address", request.remote_addr or "", PASSWORD_ADDRESS_LIMIT),
    ]
    if LOGIN_PATTERN.fullmatch(login):
        checks.append(("login", login.lower(), PASSWORD_ATTEMPT_LIMIT))

    retry_after = None
    reservation = None
    with open_session() as db, db.begin():
        db.execute(delete(PasswordAttempt).where(PasswordAttempt.expires_at <= now))
        for kind, value, limit in checks:
            key = _digest(f"{request.endpoint}:{kind}:{value}")
            attempt = insert(PasswordAttempt).values(
                key=key, count=1, expires_at=expires_at
            )
            attempt = attempt.on_conflict_do_update(
                index_elements=[PasswordAttempt.key],
                set_={"count": PasswordAttempt.count + 1},
                where=PasswordAttempt.count < limit,
            ).returning(PasswordAttempt.expires_at)
            window_end = db.scalar(attempt)
            if window_end is None:
                retry_after = db.get(PasswordAttempt, key).expires_at - now
                break
            if kind == "login":
                reservation = key, window_end
    if retry_after is not None:
        raise TooManyRequests(retry_after=retry_after)
    return reservation


def release_password_attempt(db, reservation):
    """Убирает в db успешную попытку reservation из счетчика за тот же период"""
    key, window_end = reservation
    db.execute(
        update(PasswordAttempt)
        .where(PasswordAttempt.key == key, PasswordAttempt.expires_at == window_end)
        .values(count=PasswordAttempt.count - 1)
    )


def password_matches(password, password_hash):
    """Возвращает признак совпадения password с password_hash, для None проверяет запасной хеш"""
    if not 0 < len(password) <= PASSWORD_MAX_LENGTH:
        return False
    matches = check_password_hash(password_hash or DUMMY_PASSWORD_HASH, password)
    return matches and password_hash is not None


def start_session(login, password, *, for_print=False):
    """Проверяет лимит и открывает сеанс по login и password

    Возвращает токен, роль и номер черновика при for_print или None при отказе
    """
    reservation = reserve_password_attempt(login)
    if not LOGIN_PATTERN.fullmatch(login):
        return None

    with open_session() as db, db.begin():
        user = db.scalar(
            select(User).where(User.login == login.lower(), User.access_state == ACTIVE)
        )
        if not password_matches(password, user.password_hash if user else None):
            return None
        if user.role not in CABINET_ENDPOINTS:
            return None

        user_id = db.scalar(
            select(User.id).where(
                User.id == user.id, User.access_state == ACTIVE,
                User.access_version == user.access_version, User.role == user.role,
                User.login == user.login, User.password_hash == user.password_hash,
            ).with_for_update()
        )
        if user_id is None:
            return None
        now = int(time())
        token = secrets.token_urlsafe(32)
        db.add(LoginSession(
            token_hash=_digest(token), user_id=user_id,
            expires_at=now + current_app.config["LOGIN_SESSION_LIFETIME"],
        ))
        release_password_attempt(db, reservation)
        db.execute(delete(LoginSession).where(LoginSession.expires_at <= now))
        draft_id = print_draft_id(db, user_id) if for_print and user.role == CUSTOMER else None
        return token, user.role, draft_id


def resolve_session(token):
    """Возвращает пользователя по token или None, просроченный сеанс удаляет"""
    token_hash = _digest(token)
    now = int(time())
    with open_session() as db:
        record = db.execute(
            select(
                User.id, User.login, User.role, User.access_state, User.name, User.customer_category,
                User.study_group, User.category_details, LoginSession.expires_at,
            )
            .join(LoginSession, LoginSession.user_id == User.id)
            .where(LoginSession.token_hash == token_hash)
        ).one_or_none()
        if (
            record and record.expires_at > now and record.access_state == ACTIVE
            and record.role in CABINET_ENDPOINTS
        ):
            return record
        if record and record.expires_at <= now:
            db.execute(delete(LoginSession).where(LoginSession.token_hash == token_hash))
            db.commit()
    return None


def revoke_session(token):
    """Удаляет серверный сеанс по token"""
    with open_session() as db, db.begin():
        db.execute(delete(LoginSession).where(LoginSession.token_hash == _digest(token)))


def revoke_user_sessions(db, user_id):
    """Удаляет в db все сеансы пользователя с ID user_id"""
    db.execute(delete(LoginSession).where(LoginSession.user_id == user_id))


@auth.before_app_request
def load_user():
    """Загружает пользователя для текущего запроса"""
    g.user = None
    if request.endpoint == "static" or isinstance(request.routing_exception, SecurityError):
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
        g.auth_csrf_token = csrf_token(AUTH_CSRF_KEY)


def lock_account(db, *, write=False):
    """Возвращает учетную запись с действующим сеансом и блокирует ее в db

    write запрашивает исключительную блокировку для изменения записи
    """
    user = db.scalar(
        select(User).where(User.id == g.user.id, User.role == g.user.role, User.access_state == ACTIVE)
        .with_for_update(read=not write)
    )
    token = db.scalar(
        select(LoginSession.token_hash).where(
            LoginSession.token_hash == _digest(session["login_token"]),
            LoginSession.user_id == g.user.id, LoginSession.expires_at > int(time()),
        ).with_for_update(read=True)
    )
    if user is None or token is None:
        abort(403)
    return user


def require_role(*roles):
    """Возвращает декоратор доступа для ролей roles"""

    def decorate(view):
        """Возвращает обработчик view с проверкой роли"""

        @wraps(view)
        def guarded(*args, **kwargs):
            """Проверяет роль и возвращает результат обработчика с args и kwargs маршрута"""
            if g.user is None:
                return redirect(url_for("auth.login"))
            if g.user.role not in roles:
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
    for_print = request.args.get("purpose") == "print"
    error = None
    status = 200
    if request.method == "POST":
        login_value = request.form.get("login", "").strip()
        if not valid_csrf_token(AUTH_CSRF_KEY):
            error = "Не удалось подтвердить отправку формы. Попробуйте снова"
            status = 400
        else:
            password = request.form.get("password", "")
            authenticated = start_session(login_value, password, for_print=for_print)
            if authenticated:
                token, role, draft_id = authenticated
                session.clear()
                session["login_token"] = token
                csrf_token(AUTH_CSRF_KEY)
                target = url_for("printing.documents", order_id=draft_id) if draft_id else url_for(CABINET_ENDPOINTS[role])
                return redirect(target, code=303)
            error = "Неверный логин или пароль"
            status = 422

    return render_template(
        "login.html",
        fields={"login": login_value[:32]},
        errors={},
        error=error,
        purpose="print" if for_print else None,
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
    """Возвращает HTTP-ответ response с заголовками защиты страниц и файлов"""
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.endpoint != "static":
        response.cache_control.no_store = True
        response.headers["X-Frame-Options"] = "DENY"
    return response
