"""Кабинеты трех ролей и управление сотрудниками"""

from time import time

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select

from .accounts import change_worker_access, find_worker, login_error, save_worker
from .auth import AUTH_CSRF_KEY, csrf_token, lock_account, require_role, valid_csrf_token
from .database import ADMIN, CUSTOMER, WORKER, User, open_session
from .orders.views import render_queue
from .price_list import (
    IN_PERSON, PRICE_INPUT_LENGTH, PRINT_ADDONS, PRINT_ROWS, TARIFF_SPECS,
    PRICE_RUBLE_DIGITS, parse_price,
)
from .tariffs import read_tariffs, save_prices

cabinet = Blueprint("cabinet", __name__, url_prefix="/cabinet")


@cabinet.get("/customer")
@require_role(CUSTOMER)
def customer():
    """Показывает заказы и черновик заказчика"""
    return render_queue()


@cabinet.get("/worker")
@require_role(WORKER)
def worker():
    """Показывает рабочую очередь сотрудника"""
    return render_queue()


@cabinet.get("/admin")
@require_role(ADMIN)
def admin():
    """Показывает список сотрудников"""
    with open_session() as db:
        staff = db.scalars(
            select(User).where(User.role == WORKER).order_by(User.name, User.login)
        ).all()
    return render_template("staff.html", staff=staff, now=int(time()))


@cabinet.route("/admin/tariffs", methods=["GET", "POST"])
@require_role(ADMIN)
def tariffs():
    """Показывает прайс и сохраняет измененные цены одной операцией"""
    if request.method == "POST" and not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)
    drafts = {}
    errors = {}
    conflicts = []
    with open_session() as db:
        prices = read_tariffs(db)
        if not TARIFF_SPECS.keys() <= prices.keys():
            abort(503)
        if request.method == "POST":
            changes = {}
            for code in TARIFF_SPECS:
                value = request.form[code].strip()
                version = request.form.get(f"version_{code}", type=int)
                if version is None or not 0 <= version <= prices[code].version:
                    abort(400)
                original = request.form[f"original_{code}"][:PRICE_INPUT_LENGTH]
                if value == original:
                    continue
                price = parse_price(value)
                if price is None:
                    errors[code] = "Проверьте цену"
                elif price == prices[code].price_kopecks:
                    continue
                else:
                    changes[code] = price, version
                drafts[code] = value[:32], original, version

            if not errors:
                if changes:
                    lock_account(db)
                    conflicts = save_prices(db, changes)
                    if not conflicts:
                        db.commit()
                if not conflicts:
                    flash("Цены сохранены" if changes else "Изменений нет", "tariffs")
                    return redirect(url_for("cabinet.tariffs"), code=303)
                db.rollback()
                prices = read_tariffs(db)
                for code in conflicts:
                    del drafts[code]
                    errors[code] = "Цена обновилась"

    return render_template(
        "tariffs.html", public_prices=prices, csrf_token=csrf_token(AUTH_CSRF_KEY),
        print_rows=PRINT_ROWS, print_addons=PRINT_ADDONS, in_person=IN_PERSON,
        price_digits=PRICE_RUBLE_DIGITS, price_input_length=PRICE_INPUT_LENGTH,
        drafts=drafts, errors=errors, conflicts=conflicts,
        tariff_labels={code: item.name for code, item in TARIFF_SPECS.items()} if errors else {},
    ), 409 if conflicts else 422 if errors else 200


@cabinet.route("/admin/staff/new", methods=["GET", "POST"])
@cabinet.route("/admin/staff/<int:user_id>", methods=["GET", "POST"])
@require_role(ADMIN)
def staff_form(user_id=None):
    """Возвращает форму сотрудника с ID user_id и сохраняет ее, без ID создает сотрудника"""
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
            name = fields["name"]
            if not 1 <= len(name) <= 100 or not name.isprintable():
                errors["name"] = "Введите имя от 1 до 100 символов"
            if error := login_error(fields["login"]):
                errors["login"] = error
            if not errors:
                lock_account(db)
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
    """Меняет доступ сотрудника с ID user_id, отзывает сеансы и возвращает результат формы"""
    if not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)
    action = request.form.get("action")
    version = request.form.get("access_version", type=int)
    if action not in ("issue", "disable") or version is None:
        abort(400)

    with open_session() as db:
        lock_account(db)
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
