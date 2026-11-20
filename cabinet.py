"""Кабинеты заказчика, сотрудника и администратора"""

from flask import Blueprint, render_template

from auth import require_role
from database import ADMIN, CUSTOMER, WORKER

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
    """Показывает кабинет администратора"""
    return render_template("cabinet.html", title="Кабинет администратора")
