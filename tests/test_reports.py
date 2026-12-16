"""Проверки отчетов на PostgreSQL"""

import unittest
from io import BytesIO
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from database_support import test_database
from printshop.app import create_app
from printshop.database import Order, OrderEvent, User, open_session
from printshop.reports import report_paper, report_period
from test_print_orders import PASSWORD, input_value

REPORT = "/cabinet/admin/reports"


class ReportTests(unittest.TestCase):
    """Проверяет границы периода, состав отчетов и форматы выгрузки"""

    def setUp(self):
        """Создает пользователей и заказы на границах суток по Оренбургу"""
        directory = self.enterContext(TemporaryDirectory())
        self.app = create_app({"TESTING": True, "SECRET_KEY": "reports-test", "DATABASE_URL": test_database(self)},
                              instance_path=directory)
        self.addCleanup(self.app.extensions["database"].dispose)
        result = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.start, self.end = report_period("2026-12-01", "2026-12-01")
        password = generate_password_hash(PASSWORD)
        with self.app.app_context(), open_session() as db, db.begin():
            admin = User(role="admin", login="manager", password_hash=password)
            customer = User(role="customer", login="owner", password_hash=password)
            worker = User(role="worker", login="worker", password_hash=password)
            db.add_all([admin, customer, worker])
            db.flush()
            quote = {"total": 12550, "documents": [{"sheets": 4, "pages": 3, "copies": 2,
                     "lines": [{"code": "a4_bw", "quantity": 6}, {"code": "diploma", "quantity": 2}]}]}
            for status, created, event_time, started in (
                ("issued", self.start - 10, self.start, self.start - 5),
                ("cancelled", self.start, self.end, None),
                ("in_progress", self.start, None, None),
                ("waiting", self.start - 200, None, None),
                ("waiting", self.start - 100, None, self.start - 50),
                ("new", self.end, None, None),
            ):
                order = Order(kind="print", status=status, customer_id=customer.id, submitted_at=created,
                              study_group="=1+1", assignee_id=admin.id, started_at=started, price=quote)
                db.add(order)
                db.flush()
                if event_time is not None:
                    db.add(OrderEvent(order_id=order.id, actor_id=admin.id, occurred_at=event_time,
                                      action="issue" if status == "issued" else "cancel"))

    def login(self, name):
        """Возвращает клиент с действующим сеансом пользователя name"""
        client = self.app.test_client()
        token = input_value(client.get("/login"), "csrf_token")
        self.assertEqual(client.post("/login", data={"login": name, "password": PASSWORD,
                                                    "csrf_token": token}).status_code, 303)
        return client

    def test_orders_exports_and_access(self):
        """Проверяет оплату по дате выдачи, типы ячеек и права на выгрузку"""
        params = {"from_date": "2026-12-01", "to_date": "2026-12-01"}
        for name in ("worker", "owner"):
            client = self.login(name)
            for output in (None, "print", "xlsx"):
                self.assertEqual(client.get(REPORT, query_string={"output": output}).status_code, 403)
        admin = self.login("manager")
        self.assertEqual(admin.get(REPORT, query_string={**params, "from_date": "2026-12-02"}).status_code, 400)
        self.assertEqual(admin.get(REPORT, query_string={**params, "view": "merch"}).status_code, 404)
        for output in (None, "print"):
            page = admin.get(REPORT, query_string={**params, "output": output})
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"125,50", page.data)
            self.assertIn(b"=1+1", page.data)
        response = admin.get(REPORT, query_string={**params, "output": "xlsx"})
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(response.mimetype, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        with ZipFile(BytesIO(response.data)) as workbook:
            summary = workbook.read("xl/worksheets/sheet2.xml").decode()
            for cell, value in (("A4", 2), ("B4", 1), ("C4", 0), ("D4", 125.5)):
                self.assertRegex(summary, fr'<c r="{cell}"[^>]*><v>{value}</v>')
            self.assertIn(b"=1+1", workbook.read("xl/sharedStrings.xml"))
            self.assertNotIn(b"<f>", workbook.read("xl/worksheets/sheet3.xml"))

    def test_historical_and_current_paper_do_not_mix(self):
        """Проверяет раздельный расчет сторон, листов и текущей потребности"""
        with self.app.app_context(), open_session() as db, db.begin():
            tables, notes = report_paper(db, self.start, self.end)
            self.assertEqual(notes, [])
            self.assertEqual(tables[0][2], [("A4", "Обычная бумага", 6, 4)])
            self.assertEqual([row[1:] for row in tables[1][2]], [(6, "сторона"), (2, "экземпляр")])
            self.assertEqual(tables[2][2], [("A4", "Обычная бумага", 8)])
            pending = db.scalar(select(Order).where(Order.status == "in_progress"))
            pending.price = {"total": 400, "documents": []}
            tables, notes = report_paper(db, self.end, self.end + 86400)
            self.assertEqual(tables[0][2], [])
            self.assertEqual(tables[2][2], [("A4", "Обычная бумага", 4)])
            self.assertEqual(notes, ["Принято заказов без полного расчета бумаги: 1"])

    def test_paper_exports_legacy_quote_without_document_copies(self):
        """Проверяет сохраненный старый расчет на экране, в печати и в XLSX"""
        with self.app.app_context(), open_session() as db, db.begin():
            order = db.scalar(select(Order).where(Order.status == "issued"))
            document = order.price["documents"][0].copy()
            document.pop("copies")
            order.price = {**order.price, "copies": 2, "documents": [document]}
            tables, notes = report_paper(db, self.start, self.end)
            self.assertEqual(notes, [])
            self.assertEqual(tables[0][2], [("A4", "Обычная бумага", 6, 4)])
        admin = self.login("manager")
        params = {"view": "paper", "from_date": "2026-12-01", "to_date": "2026-12-01"}
        for output in (None, "print", "xlsx"):
            response = admin.get(REPORT, query_string={**params, "output": output})
            self.assertEqual(response.status_code, 200)
            if output == "xlsx":
                with ZipFile(BytesIO(response.data)) as workbook:
                    summary = workbook.read("xl/worksheets/sheet2.xml").decode()
                    self.assertRegex(summary, r'<c r="C4"[^>]*><v>6</v>')
                    self.assertRegex(summary, r'<c r="D4"[^>]*><v>4</v>')

    def test_incomplete_snapshots_are_reported(self):
        """Проверяет неполные расчеты печати и оплаты в обоих отчетах"""
        with self.app.app_context(), open_session() as db, db.begin():
            order = db.scalar(select(Order).where(Order.status == "issued"))
            order.price = {"total": "unknown", "documents": [{"sheets": 4}]}
            tables, notes = report_paper(db, self.start, self.end)
            self.assertEqual(tables[0][2], [])
            self.assertEqual(notes, ["Выдано заказов без полного расчета печати: 1"])
        response = self.login("manager").get(REPORT, query_string={
            "from_date": "2026-12-01", "to_date": "2026-12-01",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("Выдано заказов без сохраненной суммы: 1".encode(), response.data)
