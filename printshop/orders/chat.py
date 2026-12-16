"""Сообщения заказа и отметки о прочтении"""

import re
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import joinedload

from ..database import ADMIN, CUSTOMER, WORKER, Order, OrderMessage, OrderRead
from .workflow import TERMINAL

MESSAGE_LIMIT = 2000
THREAD_PAGE = 40


def can_read_chat(order, actor):
    """Проверяет право actor читать переписку заказа order"""
    return actor.role == ADMIN or (
        actor.id == (order.customer_id if actor.role == CUSTOMER else order.assignee_id)
    )


def can_write_chat(order, actor):
    """Проверяет право actor писать в назначенный незавершенный заказ order"""
    return order.status not in TERMINAL and order.assignee_id is not None and (
        actor.id == (order.customer_id if actor.role == CUSTOMER else order.assignee_id)
    )


def has_clarification_reply(order_id, customer_id):
    """Строит SQL-проверку ответа от customer_id на последний вопрос в заказе order_id"""
    question = select(func.max(OrderMessage.id)).where(
        OrderMessage.order_id == order_id, OrderMessage.is_question,
    ).correlate(Order).scalar_subquery()
    return select(OrderMessage.id).where(
        OrderMessage.order_id == order_id, OrderMessage.author_id == customer_id, OrderMessage.id > question,
    ).correlate(Order).exists()


def clarification_replies(db, rows, actor):
    """Возвращает из db признак ответа для каждого доступного actor заказа в rows"""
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
    """Возвращает из db номера заказов в rows с непрочитанными для actor сообщениями"""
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


def read_thread(db, order, actor, before=None):
    """Возвращает из db переписку заказа order для actor или None без доступа

    before задает верхнюю границу для старых сообщений
    """
    if not can_read_chat(order, actor):
        return None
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


def message_input(key, body):
    """Проверяет key и возвращает нормализованный текст body или None при ошибке текста"""
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("Неверный ключ сообщения")
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not 1 <= len(body) <= MESSAGE_LIMIT or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", body):
        return None
    return body


def message_exists(db, order, actor, key):
    """Проверяет в db, отправил ли actor в заказ order сообщение с ключом key"""
    return db.scalar(select(OrderMessage.id).where(
        OrderMessage.order_id == order.id, OrderMessage.author_id == actor.id, OrderMessage.request_key == key,
    )) is not None


def add_message(db, order, actor, key, body, sent_at, *, question):
    """Добавляет проверенное сообщение body с ключом key от actor в заказ order через db

    sent_at задает время отправки, question отмечает запрос уточнения
    """
    db.add(OrderMessage(
        order_id=order.id, author_id=actor.id, request_key=key, body=body,
        sent_at=sent_at, is_question=question,
    ))


def mark_read(db, order, actor, message_id):
    """Обновляет в db отметку actor и возвращает признак наличия message_id в заказе order"""
    if not db.scalar(select(OrderMessage.id).where(OrderMessage.id == message_id, OrderMessage.order_id == order.id)):
        return False
    receipt = insert(OrderRead).values(order_id=order.id, user_id=actor.id, message_id=message_id)
    db.execute(receipt.on_conflict_do_update(
        index_elements=[OrderRead.order_id, OrderRead.user_id],
        set_={"message_id": message_id}, where=OrderRead.message_id < message_id,
    ))
    return True
