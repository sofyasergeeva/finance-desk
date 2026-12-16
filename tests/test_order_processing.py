"""Проверки очереди, назначения и выдачи заказов"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from printshop.app import create_app
from printshop.database import ADMIN, CUSTOMER, WORKER, Order, OrderDocument, OrderEvent, OrderMessage, OrderRead, User, open_session
from printshop.orders.workflow import apply_action
from database_support import test_database
from test_print_orders import input_value, pdf

PASSWORD = "print processing test"
PASSWORD_HASH = generate_password_hash(PASSWORD)


class WorkflowTests(unittest.TestCase):
    """Проверяет правила переходов без маршрутов Flask"""

    def test_issue_requires_current_assignee(self):
        """Проверяет запрет выдачи чужого заказа при прямом вызове операции"""
        order = SimpleNamespace(id=1, status="ready", assignee_id=7, started_at=100, version=2)
        actor = SimpleNamespace(id=8, role=WORKER)
        db = Mock(spec=["add", "scalar"])

        with self.assertRaises(PermissionError):
            apply_action(db, order, actor, "issue", 200, paid=True)
        self.assertEqual((order.status, order.version), ("ready", 2))
        self.assertEqual(db.mock_calls, [])


class OrderProcessingTests(unittest.TestCase):
    """Проверяет права и переходы на PostgreSQL"""

    def setUp(self):
        """Создает пользователей, оформленный заказ и черновик с PDF"""
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.app = create_app(
            {"TESTING": True, "SECRET_KEY": "processing-test", "DATABASE_URL": test_database(self)},
            instance_path=str(self.directory),
        )
        self.addCleanup(self.app.extensions["database"].dispose)
        result = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)
        documents = self.directory / "uploads"
        documents.mkdir()
        content = pdf(1).getvalue()
        quote = {"total": 400, "sides": 1, "sheets": 1, "documents": []}
        with self.app.app_context(), open_session() as db, db.begin():
            customer = User(login="owner", password_hash=PASSWORD_HASH, role=CUSTOMER)
            db.add_all([
                customer, User(login="another", password_hash=PASSWORD_HASH, role=CUSTOMER),
                User(login="printer", name="Иван", password_hash=PASSWORD_HASH, role=WORKER),
                User(login="assistant", name="Анна", password_hash=PASSWORD_HASH, role=WORKER),
                User(login="manager", password_hash=PASSWORD_HASH, role=ADMIN),
            ])
            db.flush()
            order = Order(customer_id=customer.id, kind="print", status="new", submitted_at=int(time()), price=quote)
            draft = Order(customer_id=customer.id, kind="print", status="draft")
            for record, key in ((order, "a" * 32), (draft, "b" * 32)):
                record.documents.append(OrderDocument(file_key=key, name="Страницы.pdf", size=len(content), pages=1))
                (documents / f"{key}.pdf").write_bytes(content)
            db.add_all([order, draft])
            db.flush()
            db.add(OrderEvent(order_id=order.id, actor_id=customer.id, action="submitted", occurred_at=order.submitted_at))
            self.order_id = order.id
            self.draft_id = draft.id
            self.file_id = order.documents[0].id
            self.draft_file = draft.documents[0].id
        self.url = f"/cabinet/orders/{self.order_id}"
        self.customer_url = f"/cabinet/customer/print/{self.order_id}"

    def login(self, login):
        """Входит под указанной учетной записью"""
        client = self.app.test_client()
        token = input_value(client.get("/login"), "csrf_token")
        response = client.post("/login", data={"login": login, "password": PASSWORD, "csrf_token": token})
        self.assertEqual(response.status_code, 303)
        return client

    def post(self, client, action, *, customer=False, **fields):
        """Отправляет действие с актуальной версией заказа"""
        response = client.get(self.customer_url if customer else self.url)
        self.assertEqual(response.status_code, 200)
        data = {"action": action, "version": self.state()[2], "csrf_token": input_value(response, "csrf_token")}
        return client.post(self.url + "/actions", data=data | fields)

    def state(self):
        """Возвращает состояние, начало изготовления, версию и события"""
        with self.app.app_context(), open_session() as db:
            order = db.get(Order, self.order_id)
            events = list(db.scalars(
                select(OrderEvent.action).where(OrderEvent.order_id == order.id).order_by(OrderEvent.id)
            ))
            return order.status, order.started_at, order.version, events

    def test_processing_and_issue(self):
        """Проверяет полный цикл, оплату и запрет повторной выдачи"""
        worker = self.login("printer")
        owner = self.login("owner")
        self.assertEqual(self.post(worker, "accept").status_code, 303)
        self.assertEqual(self.post(worker, "ready").status_code, 403)
        self.assertEqual(self.post(worker, "start").status_code, 303)
        self.assertEqual(self.post(owner, "cancel", customer=True).status_code, 403)
        self.assertEqual(self.post(worker, "ready").status_code, 303)
        self.assertIn("Заказ можно забрать", owner.get(self.customer_url).get_data(as_text=True))
        self.assertEqual(self.post(worker, "issue").status_code, 422)
        version = self.state()[2]
        self.assertEqual(self.post(worker, "issue", paid="yes").status_code, 303)
        self.assertEqual(self.post(worker, "issue", version=version, paid="yes").status_code, 409)
        self.assertEqual(self.state()[3], ["submitted", "accept", "start", "ready", "issue"])
        self.assertIn(f"Печать PDF № {self.order_id}", worker.get("/cabinet/worker?scope=history").get_data(as_text=True))

    def test_repeat_copies_pdf_and_preserves_existing_draft(self):
        """Проверяет доступ, сохранность черновика и независимость скопированного PDF"""
        owner = self.login("owner")
        stranger = self.login("another")
        worker = self.login("printer")
        endpoint = self.customer_url + "/repeat"
        csrf = input_value(owner.get(self.customer_url), "csrf_token")
        self.assertEqual(owner.post(endpoint).status_code, 400)
        self.assertEqual(worker.post(endpoint).status_code, 403)
        self.assertEqual(stranger.post(endpoint, data={
            "csrf_token": input_value(stranger.get("/cabinet/customer"), "csrf_token"),
        }).status_code, 404)
        self.assertEqual(owner.post(endpoint, data={"csrf_token": csrf}).location, self.customer_url)
        self.assertEqual(self.post(owner, "cancel", customer=True).status_code, 303)
        self.assertNotIn("Повторить заказ".encode(), stranger.get(self.customer_url).data)
        self.assertIn("Повторить заказ".encode(), owner.get(self.customer_url).data)
        self.assertEqual(owner.post(endpoint, data={"csrf_token": csrf}).location,
                         f"/cabinet/customer/print/{self.draft_id}/documents")
        with self.app.app_context(), open_session() as db, db.begin():
            db.delete(db.get(Order, self.draft_id))
            source = db.get(Order, self.order_id).documents[0]
            source.settings = {"format": "a3", "mode": "bw", "sides": "both", "finishing": "none", "copies": 2}
            source.page_range = "1"
        clients = [self.login("owner"), owner]
        tokens = [input_value(client.get(self.customer_url), "csrf_token") for client in clients]
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(client.post, endpoint, data={"csrf_token": token})
                        for client, token in zip(clients, tokens, strict=True)]
            first, second = [attempt.result(timeout=10) for attempt in attempts]
        self.assertEqual(first.status_code, 303)
        self.assertEqual(first.location, second.location)
        with self.app.app_context(), open_session() as db:
            draft = db.scalars(select(Order).where(Order.status == "draft")).one()
            source = db.get(Order, self.order_id)
            original, copied = source.documents[0], draft.documents[0]
            self.assertNotEqual(copied.file_key, original.file_key)
            self.assertEqual((copied.settings, copied.page_range), (original.settings, original.page_range))
            self.assertIsNone(draft.price)
            self.assertEqual(source.status, "cancelled")
            store = self.directory / "uploads"
            self.assertEqual((store / f"{copied.file_key}.pdf").read_bytes(),
                             (store / f"{original.file_key}.pdf").read_bytes())
        review = owner.get(first.location.replace("/documents", "/review"))
        self.assertEqual(review.status_code, 200)
        self.assertIn("20 ₽".encode(), review.data)

    def test_repeat_marks_missing_file_and_allows_replacement(self):
        """Проверяет повтор с утраченным PDF и его замену до оформления"""
        owner = self.login("owner")
        self.assertEqual(self.post(owner, "cancel", customer=True).status_code, 303)
        csrf = input_value(owner.get(self.customer_url), "csrf_token")
        with self.app.app_context(), open_session() as db, db.begin():
            db.delete(db.get(Order, self.draft_id))
            document = db.get(Order, self.order_id).documents[0]
            (self.directory / "uploads" / f"{document.file_key}.pdf").unlink()
        response = owner.post(self.customer_url + "/repeat", data={"csrf_token": csrf})
        page = owner.get(response.location)
        self.assertIn("PDF недоступен".encode(), page.data)
        self.assertNotIn("К параметрам".encode(), page.data)
        path = response.location.removesuffix("/documents")
        self.assertEqual(owner.get(path + "/review").location, response.location)
        self.assertEqual(owner.get(path + "/parameters").location, response.location)
        with self.app.app_context(), open_session() as db:
            copied = db.scalars(select(Order).where(Order.status == "draft")).one().documents[0]
            document_id = copied.id
        self.assertEqual(owner.get(f"{path}/files/{document_id}").status_code, 404)
        upload = owner.post(f"{path}/upload/{document_id}", data={
            "csrf_token": csrf, "version": input_value(page, "version"), "pdf": (pdf(2), "Новый.pdf"),
        })
        self.assertEqual(upload.status_code, 303)
        self.assertIn("К параметрам".encode(), owner.get(response.location).data)

    def test_assignment_transfer_and_revocation(self):
        """Проверяет назначение, передачу и отзыв доступа после начала работы"""
        admin = self.login("manager")
        worker = self.login("printer")
        colleague = self.login("assistant")
        with self.app.app_context(), open_session() as db:
            first = db.scalar(select(User.id).where(User.login == "printer"))
            second = db.scalar(select(User.id).where(User.login == "assistant"))
        self.assertEqual(self.post(admin, "assign", assignee_id=first).status_code, 303)
        self.assertEqual(self.state()[0], "new")
        self.assertEqual(self.post(colleague, "accept").status_code, 403)
        self.assertEqual(self.post(worker, "accept").status_code, 303)
        self.assertEqual(self.post(worker, "start").status_code, 303)
        started = self.state()[1]
        profile = f"/cabinet/admin/staff/{first}"
        page = admin.get(profile)
        response = admin.post(profile + "/access", data={
            "action": "disable", "csrf_token": input_value(page, "csrf_token"),
            "access_version": input_value(page, "access_version"),
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(worker.get(self.url).location, "/login")
        self.assertIn("Требуется передача", admin.get("/cabinet/orders?scope=handoff").get_data(as_text=True))
        self.assertEqual(self.post(admin, "assign", assignee_id=first).status_code, 422)
        self.assertEqual(self.post(admin, "assign", assignee_id=second).status_code, 303)
        self.assertEqual(self.state()[:2], ("in_progress", started))
        self.assertEqual(self.post(colleague, "ready").status_code, 303)

    def test_permissions_for_drafts_files_and_cancel(self):
        """Исключает доступ к чужим и неоформленным заказам"""
        admin = self.login("manager")
        worker = self.login("printer")
        other = self.login("another")
        owner = self.login("owner")
        for client in (admin, worker):
            self.assertEqual(client.get(f"/cabinet/orders/{self.draft_id}").status_code, 404)
            self.assertEqual(client.get(f"/cabinet/orders/{self.draft_id}/files/{self.draft_file}").status_code, 404)
            download = client.get(f"{self.url}/files/{self.file_id}")
            self.addCleanup(download.close)
            self.assertEqual(download.status_code, 200)
            self.assertIn("attachment", download.headers["Content-Disposition"])
        self.assertEqual(other.get(self.customer_url).status_code, 404)
        self.assertEqual(other.get(f"{self.customer_url}/files/{self.file_id}").status_code, 404)
        self.assertEqual(worker.post(self.url + "/actions", data={"action": "accept"}).status_code, 400)
        self.assertEqual(self.post(worker, "cancel").status_code, 422)
        self.assertEqual(self.post(worker, "cancel", reason="Файл требует замены").status_code, 303)
        self.assertIn("Файл требует замены", owner.get(self.customer_url).get_data(as_text=True))
        self.assertEqual(self.state()[0], "cancelled")

    def test_competing_accept_and_cancel(self):
        """Сохраняет одного исполнителя и один итог гонки отмены с изготовлением"""
        first = self.login("printer")
        second = self.login("assistant")
        owner = self.login("owner")
        ready = Barrier(2, timeout=5)

        def send(client, action, page):
            """Дожидается второго запроса после чтения общей версии"""
            version = self.state()[2]
            token = input_value(client.get(page), "csrf_token")
            ready.wait()
            return client.post(self.url + "/actions", data={
                "action": action, "csrf_token": token, "version": version,
            }).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            others = pool.submit(send, second, "accept", self.url)
            result = send(first, "accept", self.url)
            self.assertCountEqual([result, others.result()], [303, 409])
            winner = first if result == 303 else second
            cancelling = pool.submit(send, owner, "cancel", self.customer_url)
            starting = send(winner, "start", self.url)
            self.assertCountEqual([starting, cancelling.result()], [303, 409])
        self.assertEqual(self.state()[3], ["submitted", "accept", "start" if starting == 303 else "cancel"])

    def test_upgrade_preserves_order_and_backfills_history_once(self):
        """Проверяет обновление схемы восьмого этапа с имеющимися заказами"""
        with self.app.extensions["database"].begin() as connection:
            for statement in (
                "DROP TABLE alembic_version", "DROP TABLE order_reads", "DROP TABLE order_messages",
                "DROP TABLE order_events", "DROP INDEX order_queue",
                "ALTER TABLE orders DROP CONSTRAINT order_processing, DROP COLUMN assignee_id, DROP COLUMN started_at",
            ):
                connection.exec_driver_sql(statement)
        for _ in range(2):
            result = self.app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.state(), ("new", None, 0, ["submitted"]))
        self.assertEqual(len(list((self.directory / "uploads").glob("*.pdf"))), 2)

    def test_clarification_pause_keeps_production_and_requires_reply(self):
        """Проверяет запрос, ответ и ручное возобновление после начала печати"""
        worker = self.login("printer")
        owner = self.login("owner")
        self.assertEqual(self.post(worker, "accept").status_code, 303)
        self.assertEqual(self.post(worker, "start").status_code, 303)
        started = self.state()[1]
        request_key = uuid4().hex
        version = self.state()[2]
        fields = {"message_key": request_key, "body": "Уточните цвет", "version": version}
        self.assertEqual(self.post(worker, "ask", **fields).status_code, 303)
        self.assertEqual(self.post(worker, "ask", **fields).status_code, 303)
        self.assertEqual(self.state()[:2], ("waiting", started))
        self.assertEqual(self.post(worker, "resume").status_code, 409)
        self.assertEqual(self.post(owner, "cancel", customer=True).status_code, 403)
        self.assertIn('href="#message">Ответить на вопрос', owner.get(self.customer_url).get_data(as_text=True))
        self.assertEqual(self.post(owner, "send", customer=True, body="Цветной", message_key=uuid4().hex).status_code, 303)
        self.assertEqual(self.state()[0], "waiting")
        self.assertEqual(self.post(worker, "resume").status_code, 303)
        self.assertEqual(self.state()[:2], ("in_progress", started))
        self.assertEqual(self.state()[3].count("ask"), 1)
        self.assertEqual(self.post(worker, "ready").status_code, 303)

    def test_chat_isolation_unread_and_handoff(self):
        """Ограничивает запись участниками и передает историю новому сотруднику"""
        worker = self.login("printer")
        owner = self.login("owner")
        admin = self.login("manager")
        colleague = self.login("assistant")
        foreign = self.login("another")
        self.assertEqual(self.post(worker, "accept").status_code, 303)
        key = uuid4().hex
        self.assertEqual(self.post(worker, "send", body=" \0 ", message_key=key).status_code, 422)
        text = "<b>Сверьте поля</b>"
        self.assertEqual(self.post(worker, "send", body=text, message_key=key).status_code, 303)
        self.assertEqual(self.post(worker, "send", body=text, message_key=key).status_code, 303)
        self.assertEqual(self.post(colleague, "send", body="Чужой ответ", message_key=key).status_code, 403)
        self.assertEqual(self.post(admin, "send", body="Служебное сообщение", message_key=key).status_code, 403)
        self.assertEqual(foreign.get(self.customer_url).status_code, 404)
        escaped = "&lt;b&gt;Сверьте поля&lt;/b&gt;"
        self.assertIn(escaped, admin.get(self.url).get_data(as_text=True))
        self.assertNotIn(escaped, colleague.get(self.url).get_data(as_text=True))
        self.assertIn("Новые сообщения", owner.get("/cabinet/customer").get_data(as_text=True))
        page = owner.get(self.customer_url)
        self.assertIn(escaped, page.get_data(as_text=True))
        with self.app.app_context(), open_session() as db:
            message_id, = db.scalars(select(OrderMessage.id)).all()
            second = db.scalar(select(User.id).where(User.login == "assistant"))
            self.assertIsNone(db.scalar(select(OrderRead)))
        token = input_value(page, "csrf_token")
        self.assertEqual(owner.post(self.url + "/read", data={"message_id": message_id}).status_code, 400)
        self.assertEqual(owner.post(self.url + "/read", data={
            "message_id": message_id + 80, "csrf_token": token,
        }).status_code, 404)
        self.assertEqual(owner.post(self.url + "/read", data={
            "message_id": message_id, "csrf_token": token,
        }).status_code, 204)
        self.assertNotIn("Новые сообщения", owner.get("/cabinet/customer").get_data(as_text=True))
        self.assertEqual(self.post(admin, "assign", assignee_id=second).status_code, 303)
        self.assertIn(escaped, colleague.get(self.url).get_data(as_text=True))
        self.assertNotIn(escaped, worker.get(self.url).get_data(as_text=True))
        self.assertIn("Новые сообщения", colleague.get("/cabinet/worker").get_data(as_text=True))
        self.assertEqual(self.post(worker, "send", body="Позднее сообщение", message_key=uuid4().hex).status_code, 403)
        self.assertEqual(worker.post(self.url + "/read", data={
            "message_id": message_id, "csrf_token": input_value(worker.get(self.url), "csrf_token"),
        }).status_code, 403)

    def test_competing_question_and_ready_write_one_outcome(self):
        """Сохраняет уточнение только если его переход победил при гонке"""
        first = self.login("printer")
        second = self.login("printer")
        self.assertEqual(self.post(first, "accept").status_code, 303)
        self.assertEqual(self.post(first, "start").status_code, 303)
        version = self.state()[2]
        barrier = Barrier(2, timeout=5)

        def send(client, action):
            """Отправляет действие с общей версией после встречи запросов"""
            token = input_value(client.get(self.url), "csrf_token")
            barrier.wait()
            return client.post(self.url + "/actions", data={
                "action": action, "version": version, "csrf_token": token,
                "body": "Вопрос", "message_key": uuid4().hex,
            }).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            question = pool.submit(send, first, "ask")
            ready = send(second, "ready")
            self.assertCountEqual([question.result(), ready], [303, 409])
        self.assertEqual(self.state()[0], "ready" if ready == 303 else "waiting")
        with self.app.app_context(), open_session() as db:
            self.assertEqual(len(db.scalars(select(OrderMessage)).all()), int(ready == 409))

    def test_waiting_flag_survives_read_and_clears_after_reply(self):
        """Показывает запрос ответа в списке до ответа заказчика"""
        worker = self.login("printer")
        owner = self.login("owner")
        self.assertEqual(self.post(worker, "accept").status_code, 303)
        self.assertEqual(self.post(owner, "send", customer=True, body="До вопроса", message_key=uuid4().hex).status_code, 303)
        self.assertEqual(self.post(worker, "ask", body="Вопрос", message_key=uuid4().hex).status_code, 303)
        with self.app.app_context(), open_session() as db:
            question = db.scalar(select(OrderMessage.id).where(OrderMessage.is_question))
        page = owner.get(self.customer_url)
        self.assertEqual(owner.post(self.url + "/read", data={
            "message_id": question, "csrf_token": input_value(page, "csrf_token"),
        }).status_code, 204)
        self.assertIn("Нужен ваш ответ", owner.get("/cabinet/customer").get_data(as_text=True))
        self.assertEqual(self.post(owner, "send", customer=True, body="После вопроса", message_key=uuid4().hex).status_code, 303)
        self.assertNotIn("Нужен ваш ответ", owner.get("/cabinet/customer").get_data(as_text=True))
        self.assertIn("Можно продолжить", worker.get("/cabinet/worker?scope=mine").get_data(as_text=True))
        self.assertNotIn("Можно продолжить", self.login("assistant").get("/cabinet/worker").get_data(as_text=True))
        self.assertIn("Возобновить обработку", worker.get(self.url).get_data(as_text=True))

    def test_customer_orders_are_paginated(self):
        """Делит список заказчика на страницы и оставляет доступ к черновику"""
        owner = self.login("owner")
        with self.app.app_context(), open_session() as db, db.begin():
            order = db.get(Order, self.order_id)
            db.add_all(
                Order(customer_id=order.customer_id, kind=order.kind, status=order.status,
                      submitted_at=order.submitted_at, price=order.price)
                for _ in range(30)
            )
        first = owner.get("/cabinet/customer").get_data(as_text=True)
        second = owner.get("/cabinet/customer?page=2").get_data(as_text=True)
        self.assertIn("Следующая страница", first)
        self.assertNotIn(f'href="{self.customer_url}?', first)
        self.assertIn(f'href="{self.customer_url}?', second)
        self.assertIn("Продолжить оформление", second)

    def test_order_filters_apply_only_within_role(self):
        """Находит заказ по реквизитам и сохраняет ограничение по владельцу"""
        worker = self.login("printer")
        owner = self.login("owner")
        other = self.login("another")
        with self.app.app_context(), open_session() as db, db.begin():
            order = db.get(Order, self.order_id)
            order.customer_name = "Анна Петрова"
            order.study_group = "3ПК1"
            order.submitted_at = 1767213000  # 1 января 2026 года по Оренбургу
        marker = f'data-order-id="{self.order_id}"'
        for search in (str(self.order_id), "ПЕТРОВА", "Owner", "3пк"):
            result = worker.get("/cabinet/worker", query_string={"q": search, "status": "new",
                                "from_date": "2026-01-01", "to_date": "2026-01-01"})
            self.assertIn(marker, result.get_data(as_text=True))
        for args in ({"q": "%"}, {"from_date": "2026-01-02"}, {"status": "ready"}):
            self.assertNotIn(marker, worker.get("/cabinet/worker", query_string=args).get_data(as_text=True))
        self.assertNotIn(marker, other.get("/cabinet/customer", query_string={"q": self.order_id}).get_data(as_text=True))
        self.assertIn(marker, owner.get("/cabinet/customer", query_string={"q": self.order_id}).get_data(as_text=True))
        self.assertIn("Дата начала", owner.get("/cabinet/customer?from_date=2026-12-17&to_date=2026-12-16").get_data(as_text=True))

    def test_profile_changes_leave_submitted_order_intact(self):
        """Проверяет изоляцию профиля и снимок данных оформленного заказа"""
        owner = self.login("owner")
        worker = self.login("printer")
        admin = self.login("manager")
        foreign = self.login("another")
        page = "/cabinet/profile"
        self.assertEqual(self.app.test_client().get(page).status_code, 302)
        self.assertEqual(owner.post(page, data={"name": "Чужое имя"}).status_code, 400)
        with self.app.app_context(), open_session() as db, db.begin():
            order = db.get(Order, self.order_id)
            order.customer_name, order.study_group = "Старое имя", "1ПК"
        token = input_value(owner.get(page), "csrf_token")
        self.assertEqual(owner.post(page, data={"csrf_token": token, "name": "", "customer_category": "student"}).status_code, 422)
        self.assertEqual(owner.post(page, data={
            "csrf_token": token, "name": " Новое имя ", "customer_category": "student", "study_group": "2пк",
            "user_id": 2, "role": ADMIN, "login": "manager",
        }).status_code, 303)
        self.assertIn("Новое имя", owner.get(page).get_data(as_text=True))
        self.assertNotIn("Новое имя", foreign.get(page).get_data(as_text=True))
        self.assertIn("Старое имя", owner.get(self.customer_url).get_data(as_text=True))
        self.assertIn("1ПК", owner.get(self.customer_url).get_data(as_text=True))
        for client, name in ((worker, "Имя сотрудника"), (admin, "Имя администратора")):
            response = client.get(page)
            self.assertNotIn('name="customer_category"', response.get_data(as_text=True))
            self.assertEqual(client.post(page, data={"csrf_token": input_value(response, "csrf_token"),
                                                   "name": name, "study_group": "Чужая группа"}).status_code, 303)
            self.assertIn(name, client.get(page).get_data(as_text=True))
