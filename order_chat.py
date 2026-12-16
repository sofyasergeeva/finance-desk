"""Сообщения заказа и отметки о прочтении"""

import re
from uuid import uuid4

from flask import abort, request
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import joinedload

from database import ADMIN, CUSTOMER, WORKER, Order, OrderMessage, OrderRead

MESSAGE_LIMIT = 2000
THREAD_PAGE = 40


def can_read_chat(order, actor):
    """Разрешает чтение заказчику, ответственному и администратору"""
    return actor.role == ADMIN or (
        actor.id == (order.customer_id if actor.role == CUSTOMER else order.assignee_id)
    )


def can_write_chat(order, actor):
    """Разрешает писать участникам назначенного незавершенного заказа"""
    return order.status not in ("issued", "cancelled") and order.assignee_id is not None and (
        actor.id == (order.customer_id if actor.role == CUSTOMER else order.assignee_id)
    )


def has_clarification_reply(order_id, customer_id):
    """Строит проверку ответа заказчика на последний запрос в заказе"""
    question = select(func.max(OrderMessage.id)).where(
        OrderMessage.order_id == order_id, OrderMessage.is_question,
    ).correlate(Order).scalar_subquery()
    return select(OrderMessage.id).where(
        OrderMessage.order_id == order_id, OrderMessage.author_id == customer_id, OrderMessage.id > question,
    ).correlate(Order).exists()


def clarification_replies(db, rows, actor):
    """Возвращает наличие ответа для доступных заказов в ожидании"""
    waiting = [order.id for order in rows if order.status == "waiting" and can_read_chat(order, actor)]
    if not waiting:
        return {}
    query = select(Order.id, has_clarification_reply(Order.id, Order.customer_id)).where(
        Order.id.in_(waiting), Order.status == "waiting",
    )
    if actor.role == WORKER:
        query = query.where(Order.assignee_id == actor.id)
    return dict(db.execute(query).all())


def unread_orders(db, rows, actor):
    """Возвращает номера доступных заказов с непрочитанными сообщениями"""
    if not rows:
        return set()
    query = (
        select(OrderMessage.order_id).join(Order)
        .outerjoin(OrderRead, (OrderRead.order_id == Order.id) & (OrderRead.user_id == actor.id))
        .where(
            Order.id.in_([order.id for order in rows]), Order.status != "draft",
            OrderMessage.author_id != actor.id, OrderMessage.id > func.coalesce(OrderRead.message_id, 0),
        ).distinct()
    )
    if actor.role == WORKER:
        query = query.where(Order.assignee_id == actor.id)
    elif actor.role == CUSTOMER:
        query = query.where(Order.customer_id == actor.id)
    return set(db.scalars(query))


def read_thread(db, order, actor):
    """Загружает страницу переписки и отметку о прочтении пользователя"""
    if not can_read_chat(order, actor):
        return None
    before = request.args.get("before", type=int)
    if before is not None and not 1 <= before < 2**63:
        abort(404)
    query = select(OrderMessage).where(OrderMessage.order_id == order.id)
    if actor.role == WORKER:
        query = query.join(Order).where(Order.assignee_id == actor.id)
    if before is not None:
        query = query.where(OrderMessage.id < before)
    rows = db.scalars(query.options(joinedload(OrderMessage.author)).order_by(OrderMessage.id.desc())
                      .limit(THREAD_PAGE + 1)).all()
    receipt = db.get(OrderRead, (order.id, actor.id))
    return {
        "rows": list(reversed(rows[:THREAD_PAGE])),
        "older": rows[THREAD_PAGE - 1].id if len(rows) > THREAD_PAGE else None,
        "before": before, "read_through": receipt.message_id if receipt else 0,
        "key": uuid4().hex, "can_write": can_write_chat(order, actor) and before is None,
    }


def message_input():
    """Возвращает проверенный текст формы и ключ повторной отправки"""
    key = request.form.get("message_key", "")
    body = request.form.get("body", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        abort(400)
    if not 1 <= len(body) <= MESSAGE_LIMIT or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", body):
        return key, None
    return key, body


def mark_read(db, order, actor, message_id):
    """Сохраняет отметку пользователя, если сообщение относится к заказу"""
    if message_id is None or not 1 <= message_id < 2**63:
        abort(400)
    if not db.scalar(select(OrderMessage.id).where(OrderMessage.id == message_id, OrderMessage.order_id == order.id)):
        abort(404)
    receipt = insert(OrderRead).values(order_id=order.id, user_id=actor.id, message_id=message_id)
    db.execute(receipt.on_conflict_do_update(
        index_elements=[OrderRead.order_id, OrderRead.user_id],
        set_={"message_id": message_id}, where=OrderRead.message_id < message_id,
    ))
