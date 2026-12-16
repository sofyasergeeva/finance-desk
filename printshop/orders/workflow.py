"""Права, переходы и история оформленных заказов"""

from sqlalchemy import select

from ..database import ACTIVE, ADMIN, CUSTOMER, WORKER, OrderEvent, User

STAFF_ROLES = (WORKER, ADMIN)
TERMINAL = ("issued", "cancelled")
STATUS_AFTER_ACTION = {
    "accept": "in_progress", "ask": "waiting", "resume": "in_progress",
    "ready": "ready", "issue": "issued", "cancel": "cancelled",
}
ORDER_ACTIONS = {*STATUS_AFTER_ACTION, "assign", "start"}


class OrderActionError(ValueError):
    """Сообщает причину отказа и отличает конфликт от неверного ввода по признаку conflict"""

    def __init__(self, message, *, conflict=False):
        """Принимает текст message и признак конфликта conflict"""
        super().__init__(message)
        self.conflict = conflict


def available_actions(order, actor):
    """Возвращает действия пользователя actor для состояния заказа order"""
    if order.status == "draft" or order.status in TERMINAL:
        return ()
    if actor.role == CUSTOMER:
        return ("cancel",) if actor.id == order.customer_id and order.started_at is None else ()
    if actor.role not in STAFF_ROLES:
        return ()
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


def apply_action(db, order, actor, action, when, *, assignee_id=None, reason="", paid=False, replied=False):
    """Проверяет право на action, меняет заказ и пишет событие в транзакции db

    order уже заблокирован, actor выполняет действие в момент when
    assignee_id задает ответственного, reason причину отмены
    paid подтверждает оплату, replied наличие ответа на уточнение
    """
    if action not in available_actions(order, actor):
        raise PermissionError("Действие недоступно")
    if action == "resume" and not replied:
        raise OrderActionError("Дождитесь ответа заказчика", conflict=True)
    if action == "issue" and not paid:
        raise OrderActionError("Подтвердите получение оплаты перед выдачей")
    if action == "cancel" and (len(reason) > 500 or "\0" in reason or (not reason and actor.role in STAFF_ROLES)):
        raise OrderActionError("Укажите причину отмены до 500 символов")

    if action == "assign":
        assignee = None
        if assignee_id is not None and 1 <= assignee_id < 2**63 and assignee_id != order.assignee_id:
            assignee = db.scalar(select(User.id).where(
                User.id == assignee_id, User.role.in_(STAFF_ROLES), User.access_state == ACTIVE,
            ).with_for_update(read=True))
        if assignee is None:
            raise OrderActionError("Выберите другого сотрудника с активным доступом")
        order.assignee_id = assignee
    elif action == "start":
        order.started_at = when
    else:
        order.status = STATUS_AFTER_ACTION[action]
        if action == "accept":
            order.assignee_id = actor.id

    order.version += 1
    db.add(OrderEvent(
        order_id=order.id, actor_id=actor.id, action=action, occurred_at=when,
        assignee_id=order.assignee_id if action == "assign" else None,
        reason=(reason or None) if action == "cancel" else None,
    ))
