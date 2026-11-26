"""Кабинеты трех ролей и управление сотрудниками"""

from time import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import select

from accounts import change_worker_access, find_worker, login_error, save_worker
from auth import AUTH_CSRF_KEY, csrf_token, require_role, valid_csrf_token
from database import ADMIN, CUSTOMER, WORKER, User, open_session

cabinet = Blueprint("cabinet", __name__, url_prefix="/cabinet")


@cabinet.get("/customer")
@require_role(CUSTOMER)
def customer():
    """Показывает кабинет заказчика"""
    return render_template("cabinet.html", title="Кабинет заказчика")


@cabinet.get("/worker")
@require_role(WORKER)
def worker():
    """Показывает кабинет сотрудника"""
    return render_template("cabinet.html", title="Кабинет сотрудника")


@cabinet.get("/admin")
@require_role(ADMIN)
def admin():
    """Показывает список сотрудников"""
    with open_session() as db:
        staff = db.scalars(
            select(User).where(User.role == WORKER).order_by(User.name, User.login)
        ).all()
    return render_template("staff.html", staff=staff, now=int(time()))


@cabinet.route("/admin/staff/new", methods=["GET", "POST"])
@cabinet.route("/admin/staff/<int:user_id>", methods=["GET", "POST"])
@require_role(ADMIN)
def staff_form(user_id=None):
    """Создает сотрудника или редактирует сотрудника с указанным ID"""
    with open_session() as db:
        worker = None
        if user_id is not None:
            worker = find_worker(db, user_id)
            if worker is None:
                abort(404)

        fields = {"name": worker.name or "", "login": worker.login} if worker else {}
        errors = {}
        if request.method == "POST":
            if not valid_csrf_token(AUTH_CSRF_KEY):
                abort(400)
            fields = {
                "name": request.form.get("name", "").strip(),
                "login": request.form.get("login", "").strip(),
            }
            if not fields["name"] or len(fields["name"]) > 100:
                errors["name"] = "Введите имя от 1 до 100 символов"
            if error := login_error(fields["login"]):
                errors["login"] = error
            if not errors:
                saved = save_worker(db, worker, **fields)
                if saved is not None:
                    saved_id, password = saved
                    if password is not None:
                        return render_template(
                            "staff_access.html", login=fields["login"].lower(), password=password,
                            user_id=saved_id,
                        ), 201
                    flash("Данные сотрудника сохранены", "staff")
                    return redirect(url_for("cabinet.staff_form", user_id=saved_id), code=303)
                errors["login"] = "Этот логин недоступен"

        return render_template(
            "staff_form.html", worker=worker, fields=fields, errors=errors,
            csrf_token=csrf_token(AUTH_CSRF_KEY), now=int(time()),
        ), 422 if errors else 200


@cabinet.post("/admin/staff/<int:user_id>/access")
@require_role(ADMIN)
def staff_access(user_id):
    """Меняет доступ сотрудника с указанным ID и завершает его сеансы"""
    if not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)
    action = request.form.get("action")
    version = request.form.get("access_version", type=int)
    if action not in ("issue", "disable") or version is None:
        abort(400)

    with open_session() as db:
        worker = find_worker(db, user_id)
        if worker is None:
            abort(404)
        if version != worker.access_version:
            abort(409)
        access = change_worker_access(db, worker, issue=action == "issue")
        if access is None:
            abort(409)
        login, password = access
    if password is not None:
        return render_template("staff_access.html", login=login, password=password, user_id=user_id)
    flash("Доступ сотрудника отключен", "staff")
    return redirect(url_for("cabinet.staff_form", user_id=user_id), code=303)
