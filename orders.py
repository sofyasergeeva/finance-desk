"""Очередь печати, назначение сотрудников и обработка заказов"""

import re
from datetime import date, datetime, timedelta, timezone
from time import time

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import func, or_, select
from sqlalchemy.orm import joinedload, selectinload

from auth import AUTH_CSRF_KEY, csrf_token, lock_account, require_role, valid_csrf_token
from database import (
    ACTIVE, ADMIN, CUSTOMER, PRINT_KIND, WORKER, Order, OrderDocument, OrderEvent, OrderMessage, User, open_session,
)
from order_chat import (
    MESSAGE_LIMIT, can_read_chat, can_write_chat, clarification_replies, has_clarification_reply, mark_read,
    message_input, read_thread, unread_orders,
)
from pdf_files import send_pdf
from print_pricing import DEFAULT_SETTINGS, PRINT_OPTIONS
from tariffs import format_price

orders = Blueprint("orders", __name__, url_prefix="/cabinet/orders")
STAFF_ROLES = (WORKER, ADMIN)
ORDER_STATUSES = {
    "new": "Новый", "in_progress": "В работе", "waiting": "Ожидает уточнения", "ready": "Готов к выдаче",
    "issued": "Выдан", "cancelled": "Отменен",
}
TERMINAL = ("issued", "cancelled")
EVENT_LABELS = {
    "submitted": "Заказ оформлен", "assign": "Назначен ответственный", "accept": "Заказ принят в работу",
    "start": "Изготовление начато", "ready": "Заказ готов к выдаче",
    "issue": "Оплата подтверждена, заказ выдан", "cancel": "Заказ отменен",
    "ask": "Запрошено уточнение", "resume": "Обработка возобновлена",
}
NEXT_STEP = {
    "new": "Ожидайте, пока сотрудник проверит заказ",
    "in_progress": "Сотрудник готовит ваш заказ",
    "ready": "Заказ можно забрать в типографии",
}
LOCAL_TIME = timezone(timedelta(hours=5))
PAGE_SIZE = 30
PROGRESS_STEPS = ("Создан", "В работе", "Готов", "Выдан")
PROGRESS_INDEX = {"new": 0, "in_progress": 1, "waiting": 1, "ready": 2, "issued": 3}
LIST_KEYS = ("scope", "q", "status", "from_date", "to_date", "page")


def order_date(timestamp):
    """Показывает время события по Оренбургу"""
    return datetime.fromtimestamp(timestamp, LOCAL_TIME).strftime("%d.%m.%Y, %H:%M")


def document_prices(quote):
    """Форматирует стоимость каждого PDF из переданного расчета"""
    return {item["id"]: f"{format_price(item['total'])} ₽" for item in quote["documents"]} if quote else {}


def visible_orders(actor):
    """Возвращает оформленные заказы, доступные указанному пользователю"""
    query = select(Order).where(Order.kind == PRINT_KIND, Order.status != "draft")
    return query.where(Order.customer_id == actor.id) if actor.role == CUSTOMER else query


def order_page():
    """Возвращает номер доступной страницы списка заказов"""
    page = request.args.get("page", 1, type=int)
    if not 1 <= page <= 100_000:
        abort(404)
    return page


def list_args():
    """Возвращает параметры списка для возврата из карточки заказа"""
    return {key: request.args[key][:100] for key in LIST_KEYS if request.args.get(key)}


def filter_orders(query, filters, staff):
    """Применяет поиск и фильтры к списку доступных заказов"""
    search = filters["q"].strip()
    if search:
        number = search.lstrip("#№").strip()
        match = re.fullmatch(r"[0-9]{1,19}", number) and 0 < int(number) < 2**63
        if search.startswith(("#", "№")) or not staff:
            if not match:
                return query, "Введите номер заказа"
            query = query.where(Order.id == int(number))
        else:
            matches = [
                Order.customer_name.icontains(search, autoescape=True),
                User.login.icontains(search, autoescape=True),
                Order.study_group.icontains(search, autoescape=True),
            ]
            if match:
                matches.append(Order.id == int(number))
            query = query.where(or_(*matches))
    if filters["status"]:
        if filters["status"] not in ORDER_STATUSES:
            return query, "Выберите статус из списка"
        query = query.where(Order.status == filters["status"])
    days = []
    for key in ("from_date", "to_date"):
        value = filters[key]
        if not value:
            days.append(None)
            continue
        try:
            day = date.fromisoformat(value)
            if day.isoformat() != value or day.year == 1:
                raise ValueError
            days.append(datetime(day.year, day.month, day.day, tzinfo=LOCAL_TIME).timestamp())
        except ValueError:
            return query, "Проверьте даты оформления"
    first, last = days
    if first is not None and last is not None and first > last:
        return query, "Дата начала должна быть раньше даты окончания или совпадать с ней"
    if first is not None:
        query = query.where(Order.submitted_at >= int(first))
    if last is not None:
        query = query.where(Order.submitted_at < int(last) + 86400)
    return query, None


def render_queue():
    """Показывает список заказов и доступные для роли фильтры"""
    actor = g.user
    staff = actor.role in STAFF_ROLES
    tabs = {"active": "Активные"}
    if staff:
        tabs.update(free="Свободные", mine="Мои")
        if actor.role == ADMIN:
            tabs["handoff"] = "Требуют передачи"
    tabs.update(history="История", all="Все")
    filters = {key: request.args.get(key, "")[:100] for key in LIST_KEYS if key != "page"}
    filters["q"] = filters["q"] or request.args.get("number", "")[:100]
    scope = filters["scope"] = filters["scope"] or "active"
    if scope not in tabs:
        abort(404)
    page = order_page()
    own = select(Order).where(Order.customer_id == actor.id, Order.kind == PRINT_KIND)
    query = visible_orders(actor)
    if staff:
        query = query.add_columns(User.login).join(User, Order.customer_id == User.id)
        query = query.options(joinedload(Order.assignee))
    else:
        document_count = select(func.count()).where(OrderDocument.order_id == Order.id).scalar_subquery()
        query = query.add_columns(document_count)
    if scope == "history":
        query = query.where(Order.status.in_(TERMINAL))
    elif scope != "all":
        query = query.where(Order.status.not_in(TERMINAL))
        if scope == "free":
            query = query.where(Order.assignee_id.is_(None))
        elif scope == "mine":
            query = query.where(Order.assignee_id == actor.id)
        elif scope == "handoff":
            query = query.where(Order.assignee.has((User.access_state != ACTIVE) | User.role.not_in(STAFF_ROLES)))
    query, error = filter_orders(query, filters, staff)
    if staff and scope not in ("history", "all"):
        query = query.order_by(Order.submitted_at, Order.id)
    else:
        query = query.order_by(Order.submitted_at.desc(), Order.id.desc())
    with open_session() as db:
        rows = db.execute(query.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)).all() if not error else []
        page_rows = [order for order, _ in rows[:PAGE_SIZE]]
        draft = None if staff else db.scalar(own.where(Order.status == "draft").options(selectinload(Order.documents)))
        return render_template(
            "order_queue.html", rows=rows[:PAGE_SIZE], tabs=tabs, filters=filters, scope=scope,
            unread=unread_orders(db, page_rows, actor), replies=clarification_replies(db, page_rows, actor),
            error=error, page=page, has_next=len(rows) > PAGE_SIZE, queue_url=request.endpoint,
            staff=staff, draft=draft, csrf_token=csrf_token(AUTH_CSRF_KEY),
            progress_steps=PROGRESS_STEPS, progress_index=PROGRESS_INDEX,
            search_active=any(value for key, value in filters.items() if key != "scope"),
        )


@orders.get("")
@require_role(ADMIN)
def queue():
    """Открывает общую очередь из кабинета администратора"""
    return render_queue()


def available_actions(order, actor):
    """Возвращает действия пользователя для текущего состояния заказа"""
    if order.status in TERMINAL:
        return ()
    if actor.role == CUSTOMER:
        return ("cancel",) if order.started_at is None else ()
    actions = []
    own = order.assignee_id == actor.id
    available = own or order.assignee_id is None
    if order.status == "new" and available:
        actions.append("accept")
    if order.status == "in_progress" and own:
        actions.append("start" if order.started_at is None else "ready")
        actions.append("ask")
    if order.status == "waiting" and own:
        actions.append("resume")
    if order.status == "ready" and own:
        actions.append("issue")
    if available and order.started_at is None:
        actions.append("cancel")
    if actor.role == ADMIN:
        actions.append("assign")
    return tuple(actions)


def render_saved_order(db, order, *, error=None, status=200):
    """Показывает оформленный заказ, историю и доступные действия"""
    staff = g.user.role in STAFF_ROLES
    actions = available_actions(order, g.user)
    awaiting_reply = (
        order.status == "waiting" and can_read_chat(order, g.user)
        and not db.scalar(select(has_clarification_reply(order.id, order.customer_id)))
    )
    thread = read_thread(db, order, g.user)
    if awaiting_reply:
        actions = tuple(action for action in actions if action != "resume")
    next_step = NEXT_STEP.get(order.status)
    if order.status == "waiting":
        if staff:
            next_step = "Ждем ответ заказчика" if awaiting_reply else "Заказчик ответил"
            if thread is None:
                next_step = None
        else:
            next_step = "Ответьте на вопрос в переписке" if awaiting_reply else "Сотрудник проверит ваш ответ"
    events = db.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order.id)
        .options(joinedload(OrderEvent.actor), joinedload(OrderEvent.assignee))
        .order_by(OrderEvent.id.desc())
    ).all()
    people = []
    if "assign" in actions:
        people = db.scalars(
            select(User).where(User.role.in_(STAFF_ROLES), User.access_state == ACTIVE)
            .order_by(User.name, User.login)
        ).all()
    return render_template(
        "order_detail.html", order=order, actions=actions, events=events, event_labels=EVENT_LABELS,
        people=people, staff=staff, error=error, next_step=next_step, awaiting_reply=awaiting_reply,
        thread=thread, message_limit=MESSAGE_LIMIT,
        queue_url={ADMIN: "orders.queue", WORKER: "cabinet.worker", CUSTOMER: "cabinet.customer"}[g.user.role],
        options=PRINT_OPTIONS, settings={doc.id: doc.settings or DEFAULT_SETTINGS for doc in order.documents},
        prices=document_prices(order.price), quote=order.price, list_args=list_args(),
        progress_steps=PROGRESS_STEPS, progress_index=PROGRESS_INDEX,
        cancelled_step=int(any(event.action == "accept" for event in events)),
        csrf_token=csrf_token(AUTH_CSRF_KEY),
    ), status


def find_submitted(db, order_id, *, lock=False):
    """Находит доступный оформленный заказ и при lock защищает запись"""
    if not 1 <= order_id < 2**63:
        abort(404)
    query = visible_orders(g.user).where(Order.id == order_id)
    if lock:
        order = db.scalar(query.with_for_update())
    else:
        order = db.scalars(query.options(joinedload(Order.assignee), joinedload(Order.documents))).unique().one_or_none()
    if order is None:
        abort(404)
    return order


@orders.get("/<int:order_id>")
@require_role(*STAFF_ROLES)
def detail(order_id):
    """Открывает карточку оформленного заказа для сотрудника"""
    with open_session() as db:
        return render_saved_order(db, find_submitted(db, order_id))


@orders.get("/<int:order_id>/files/<int:document_id>")
@require_role(*STAFF_ROLES)
def download(order_id, document_id):
    """Отдает сотруднику PDF из оформленного заказа"""
    with open_session() as db:
        if not (1 <= order_id < 2**63 and 1 <= document_id < 2**63):
            abort(404)
        document = db.scalar(
            select(OrderDocument).join(Order)
            .where(Order.id == order_id, Order.kind == PRINT_KIND, Order.status != "draft", OrderDocument.id == document_id)
        )
        if document is None:
            abort(404)
        return send_pdf(document)


@orders.post("/<int:order_id>/actions")
@require_role(CUSTOMER, *STAFF_ROLES)
def change(order_id):
    """Проверяет действие и сохраняет заказ вместе с событием"""
    if not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)
    action = request.form.get("action")
    if action == "submitted" or (action not in EVENT_LABELS and action != "send"):
        abort(400)
    endpoint = "printing.detail" if g.user.role == CUSTOMER else "orders.detail"
    target = url_for(endpoint, order_id=order_id, **list_args())
    sending = action in ("send", "ask")
    with open_session() as db, db.begin():
        order = find_submitted(db, order_id, lock=True)
        actor = lock_account(db)
        if sending:
            if not can_write_chat(order, actor):
                abort(403)
            key, body = message_input()
            if db.scalar(select(OrderMessage.id).where(
                OrderMessage.order_id == order.id, OrderMessage.author_id == actor.id, OrderMessage.request_key == key,
            )):
                return redirect(target + "#order-chat", code=303)
            if body is None:
                return render_saved_order(db, order, error=f"Введите сообщение до {MESSAGE_LIMIT} символов", status=422)
        if action != "send" and request.form.get("version", type=int) != order.version:
            return render_saved_order(db, order, error="Заказ уже изменился. Проверьте его состояние", status=409)
        if action != "send" and action not in available_actions(order, actor):
            abort(403)
        reason = None
        assignee = None
        now = int(time())
        if sending:
            db.add(OrderMessage(
                order_id=order.id, author_id=actor.id, request_key=key, body=body,
                sent_at=now, is_question=action == "ask",
            ))
            if action == "send":
                return redirect(target + "#order-chat", code=303)
            order.status = "waiting"
        elif action == "resume":
            if not db.scalar(select(has_clarification_reply(order.id, order.customer_id))):
                return render_saved_order(db, order, error="Дождитесь ответа заказчика", status=409)
            order.status = "in_progress"
        elif action == "assign":
            assignee_id = request.form.get("assignee_id", type=int)
            if assignee_id is not None and 1 <= assignee_id < 2**63:
                assignee = db.scalar(
                    select(User).where(User.id == assignee_id, User.role.in_(STAFF_ROLES), User.access_state == ACTIVE)
                    .with_for_update(read=True)
                )
            if assignee is None or assignee.id == order.assignee_id:
                return render_saved_order(db, order, error="Выберите другого сотрудника с активным доступом", status=422)
            order.assignee_id = assignee.id
        elif action == "accept":
            order.assignee_id, order.status = actor.id, "in_progress"
        elif action == "start":
            order.started_at = now
        elif action == "ready":
            order.status = "ready"
        elif action == "issue":
            if request.form.get("paid") != "yes":
                return render_saved_order(db, order, error="Подтвердите получение оплаты перед выдачей", status=422)
            order.status = "issued"
        elif action == "cancel":
            reason = request.form.get("reason", "").strip()
            if len(reason) > 500 or "\0" in reason or (not reason and actor.role in STAFF_ROLES):
                return render_saved_order(db, order, error="Укажите причину отмены до 500 символов", status=422)
            order.status = "cancelled"
        order.version += 1
        db.add(OrderEvent(
            order_id=order.id, actor_id=actor.id, action=action, occurred_at=now,
            assignee_id=assignee.id if assignee else None, reason=reason or None,
        ))
    flash(EVENT_LABELS[action], "order-saved")
    return redirect(target + ("#order-chat" if sending else ""), code=303)


@orders.post("/<int:order_id>/read")
@require_role(CUSTOMER, *STAFF_ROLES)
def read(order_id):
    """Отмечает доступное сообщение прочитанным для текущего пользователя"""
    if not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)
    with open_session() as db, db.begin():
        order = find_submitted(db, order_id, lock=True)
        actor = lock_account(db)
        if not can_read_chat(order, actor):
            abort(403)
        mark_read(db, order, actor, request.form.get("message_id", type=int))
    return "", 204
