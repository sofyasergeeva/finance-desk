"""Проверки оформления заказа на печать"""

import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from io import BytesIO
from json import dumps, loads
from os import utime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from psycopg import OperationalError as PsycopgError
from pypdf import PdfWriter
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from psycopg.errors import LockNotAvailable
from werkzeug.security import generate_password_hash

from printshop.app import create_app
from printshop.auth import revoke_user_sessions
from printshop.database import Order, OrderDocument, Tariff, User, open_session
from database_support import test_database
from printshop.orders.drafts import attach_documents
from printshop.orders.pricing import DEFAULT_SETTINGS, calculate_print, parse_pages
from printshop.orders.pdf import stage_pdf
from printshop.tariffs import read_tariffs

BASE = "/cabinet/customer/print"
PASSWORD = "печатный тест 123"


def pdf(pages, password=None):
    """Создает PDF с заданным числом страниц и необязательным паролем"""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(595, 842)
    if password:
        writer.encrypt(password)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return stream


def input_value(response, name):
    """Извлекает значение скрытого поля из HTML"""
    return re.search(rf'name="{name}" value="([^"]*)"', response.get_data(as_text=True))[1]


class PrintPricingTests(unittest.TestCase):
    """Проверяет диапазоны и расчет без веб-приложения и базы"""

    def test_page_range_normalization(self):
        """Объединяет пересечения и отклоняет страницы вне PDF"""
        self.assertEqual(parse_pages("4, 2–3, 2, 1", 5), ("1-4", 4))
        self.assertEqual(parse_pages("", 5), ("", 5))
        for value in ("1,", "4-2", "0", "6"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_pages(value, 5)

    def test_calculates_individual_prices_and_sheet_counts(self):
        """Суммирует цены и листы PDF с отдельными параметрами"""
        documents = [SimpleNamespace(id=1, name="Первый.pdf", pages=5),
                     SimpleNamespace(id=2, name="Второй.pdf", pages=8)]
        fields = {
            1: DEFAULT_SETTINGS | {"sides": "both", "copies": 2},
            2: DEFAULT_SETTINGS | {"format": "a3", "mode": "color", "pages": "2-4"},
        }
        tariffs = {
            "a4_bw": SimpleNamespace(price_kopecks=400, version=1),
            "a3_color": SimpleNamespace(price_kopecks=5000, version=2),
        }
        quote, errors = calculate_print(documents, fields, tariffs)
        self.assertFalse(errors)
        self.assertEqual([item["total"] for item in quote["documents"]], [4000, 15000])
        self.assertEqual((quote["total"], quote["sheets"], quote["sides"]), (19000, 9, 13))


class PrintOrderTests(unittest.TestCase):
    """Проверяет шаги заказа через тестовое приложение Flask"""

    def setUp(self):
        """Создает временную базу и входит как заказчик"""
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.config = {"TESTING": True, "SECRET_KEY": "print-test", "DATABASE_URL": test_database(self)}
        self.app = create_app(self.config, instance_path=str(self.directory))
        self.addCleanup(self.app.extensions["database"].dispose)
        self.assertEqual(self.app.test_cli_runner().invoke(args=["init-db"]).exit_code, 0)
        password_hash = generate_password_hash(PASSWORD)
        with self.app.app_context(), open_session() as db, db.begin():
            db.add_all([
                User(login="printer", password_hash=password_hash, role="customer", study_group="ИС-21"),
                User(login="other", password_hash=password_hash, role="customer"),
                User(login="worker", password_hash=password_hash, role="worker"),
                User(login="admin", password_hash=password_hash, role="admin"),
            ])
        self.client = self.login("printer")
        self.csrf = input_value(self.client.get("/cabinet/customer"), "csrf_token")
        response = self.client.post(f"{BASE}/start", data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.url = response.location.rsplit("/", 1)[0]

    def login(self, login):
        """Входит как указанный пользователь и возвращает его клиент"""
        client = self.app.test_client()
        token = input_value(client.get("/login"), "csrf_token")
        response = client.post("/login", data={"login": login, "password": PASSWORD, "csrf_token": token})
        self.assertEqual(response.status_code, 303)
        return client

    def post(self, endpoint, data=None, *, form="documents"):
        """Отправляет действие с версией черновика и токеном из формы"""
        page = self.client.get(f"{self.url}/{form}")
        return self.client.post(f"{self.url}/{endpoint}", data={
            "csrf_token": self.csrf, "version": input_value(page, "version"), **(data or {}),
        })

    def saved_order(self):
        """Возвращает копию заказа и его документов из базы проверки"""
        with self.app.app_context(), open_session() as db:
            order = db.scalar(select(Order))
            list(order.documents)
            return order

    def test_login_for_print_reopens_customer_draft(self):
        """После входа возвращает заказчика в его черновик печати"""
        target = "/login?purpose=print"
        for login, expected in (("printer", self.url + "/documents"), ("worker", "/cabinet/worker")):
            client = self.app.test_client()
            token = input_value(client.get(target), "csrf_token")
            response = client.post(target, data={"login": login, "password": PASSWORD, "csrf_token": token})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.location, expected)

    def test_revoked_session_cannot_finish_upload(self):
        """Проверяет отзыв сеанса после чтения PDF и до записи черновика"""
        customer_id = self.saved_order().customer_id

        def stage(upload, directory):
            """Готовит upload в directory, отзывает сеанс и возвращает проверенный PDF"""
            staged = stage_pdf(upload, directory)
            with open_session() as db, db.begin():
                revoke_user_sessions(db, customer_id)
            return staged

        with patch("printshop.orders.drafts.stage_pdf", side_effect=stage):
            response = self.upload((pdf(1), "document.pdf"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.saved_order().documents, [])
        self.assertEqual(list((self.directory / "uploads").iterdir()), [])

    def upload(self, *files):
        """Загружает переданные пары потоков и имен PDF"""
        return self.post("upload", {"pdf": list(files)})

    def parameters(self, endpoint="parameters", **fields):
        """Отправляет одинаковый режим печати с заданными диапазонами PDF"""
        documents = self.saved_order().documents
        common = {"format": "a4", "mode": "bw", "sides": "both", "finishing": "none", "copies": "2"}
        common.update({key: fields[key] for key in common if key in fields})
        configured = {doc.id: common | {"pages": fields.get(f"pages_{doc.id}", "")} for doc in documents}
        return self.post(endpoint, {"document_id": documents[0].id, "document_settings": dumps(configured)})

    def confirmation(self):
        """Возвращает поля подтверждения с текущей ценой"""
        review = self.client.get(f"{self.url}/review")
        self.assertEqual(review.status_code, 200)
        return {
            "csrf_token": self.csrf, "version": input_value(review, "version"),
            "quote": input_value(review, "quote"), "action": "confirm", "customer_name": "  Анна   Петрова  ",
            "original_name": unescape(input_value(review, "original_name")),
            "original_comment": unescape(input_value(review, "original_comment")),
        }

    def test_multiple_documents_pricing_and_idempotent_submission(self):
        """Считает стороны и листы отдельно по PDF и исключает повтор заказа"""
        self.assertEqual(self.upload((pdf(7), "Первый.pdf"), (pdf(3), "Второй.pdf")).status_code, 303)
        first, second = self.saved_order().documents
        params = {f"pages_{first.id}": "1–3, 5, 7, 3", f"pages_{second.id}": "2"}
        self.assertEqual(self.parameters(**params).status_code, 303)
        data = self.confirmation()
        response = self.client.post(f"{self.url}/review", data=data)
        repeat = self.client.post(f"{self.url}/review", data=data)
        self.assertEqual((response.status_code, repeat.status_code), (303, 303))
        self.assertEqual(response.location, repeat.location)
        order = self.saved_order()
        self.assertEqual((order.status, order.customer_name, order.study_group), ("new", "Анна Петрова", "ИС-21"))
        self.assertEqual((order.price["total"], order.price["sheets"]), (4800, 8))
        self.assertEqual(order.documents[0].page_range, "1-3,5,7")
        with self.app.app_context(), open_session() as db, db.begin():
            db.get(Tariff, "a4_bw").price_kopecks = 555
        self.assertIn("48 ₽", self.client.get(self.url).get_data(as_text=True))
        self.assertEqual(self.client.post(f"{self.url}/remove/{first.id}", data={
            "csrf_token": self.csrf, "version": order.version,
        }).status_code, 409)

    def test_tariff_change_requires_new_confirmation(self):
        """Просит еще раз подтвердить сумму после правки тарифа"""
        self.upload((pdf(3), "Заказ.pdf"))
        self.parameters()
        data = self.confirmation()
        with self.app.app_context(), open_session() as db, db.begin():
            tariff = db.get(Tariff, "a4_bw")
            tariff.price_kopecks = 575
            tariff.version += 1
        response = self.client.post(f"{self.url}/review", data=data)
        self.assertEqual(response.status_code, 409)
        self.assertIn("34,50 ₽", response.get_data(as_text=True))
        self.assertEqual(self.saved_order().status, "draft")
        self.assertEqual(self.client.post(f"{self.url}/review", data=self.confirmation()).status_code, 303)

    def test_parallel_start_reuses_draft(self):
        """Возвращает один черновик при одновременном запуске"""
        self.assertEqual(self.post("remove").status_code, 303)

        def start(_):
            """Отправляет запрос из отдельного клиента"""
            client = self.app.test_client()
            client.set_cookie("session", self.client.get_cookie("session").value)
            return client.post(f"{BASE}/start", data={"csrf_token": self.csrf}).location

        with ThreadPoolExecutor(max_workers=2) as pool:
            locations = list(pool.map(start, range(2)))
        self.assertEqual(locations[0], locations[1])
        self.assertEqual(locations[0], f"{BASE}/{self.saved_order().id}/documents")
        self.assertNotEqual(locations[0], f"{self.url}/documents")

    def test_confirming_twice_leaves_one_order_and_allows_next_draft(self):
        """Фиксирует одно оформление при двух запросах и открывает новый черновик"""
        self.upload((pdf(2), "Заказ.pdf"))
        self.parameters()
        version = self.saved_order().version
        data = self.confirmation()
        cookie = self.client.get_cookie("session").value
        ready = Barrier(2, timeout=5)

        def confirm(_):
            """Отправляет подтверждение из отдельного клиента"""
            client = self.app.test_client()
            client.set_cookie("session", cookie)
            ready.wait()
            response = client.post(f"{self.url}/review", data=data)
            return response.status_code, response.location

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(confirm, range(2))), [(303, self.url)] * 2)
        self.assertEqual(self.saved_order().version, version + 1)
        response = self.client.post(f"{BASE}/start", data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.assertNotEqual(response.location, f"{self.url}/documents")
        with self.app.app_context(), open_session() as db:
            self.assertCountEqual(db.scalars(select(Order.status)).all(), ["new", "draft"])

    def test_parallel_uploads_share_storage_limit(self):
        """Проверяет общий лимит при загрузке PDF в два разных заказа"""
        other = self.login("other")
        other_csrf = input_value(other.get("/cabinet/customer"), "csrf_token")
        other_documents = other.post(f"{BASE}/start", data={"csrf_token": other_csrf}).location
        content = pdf(1).getvalue()
        ready = Barrier(2, timeout=8)

        def stage(upload, directory):
            """Дожидается проверки обоих файлов перед записью"""
            staged = stage_pdf(upload, directory)
            ready.wait()
            return staged

        def upload():
            """Загружает файл второго заказчика"""
            version = input_value(other.get(other_documents), "version")
            return other.post(other_documents.replace("/documents", "/upload"), data={
                "csrf_token": other_csrf, "version": version, "pdf": (BytesIO(content), "Второй.pdf"),
            })

        with patch("printshop.orders.drafts.MAX_STORAGE_SIZE", len(content)), patch("printshop.orders.drafts.stage_pdf", stage):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(upload)
                self.assertEqual(self.upload((BytesIO(content), "Первый.pdf")).status_code, 303)
                self.assertEqual(pending.result(timeout=10).status_code, 303)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.scalars(select(OrderDocument.size)).all(), [len(content)])
        self.assertEqual(len(list((self.directory / "uploads").glob("*.pdf"))), 1)

    def test_confirmation_holds_tariffs_until_commit(self):
        """Защищает ставку от записи, пока подтверждается заказ"""
        self.upload((pdf(2), "Заказ.pdf"))
        self.parameters()
        data = self.confirmation()
        locked, proceed = Event(), Event()

        def pause_confirmation(db, *, lock=False):
            """Удерживает прочитанные ставки до окончания конкурентной проверки"""
            tariffs = read_tariffs(db, lock=lock)
            if lock:
                locked.set()
                if not proceed.wait(5):
                    raise TimeoutError("Не получен результат проверки блокировки")
            return tariffs

        with patch("printshop.orders.drafts.read_tariffs", pause_confirmation), ThreadPoolExecutor() as pool:
            confirmation = pool.submit(self.client.post, f"{self.url}/review", data=data)
            try:
                self.assertTrue(locked.wait(5))
                with self.app.app_context(), open_session() as db, self.assertRaises(OperationalError) as error:
                    db.scalar(select(Tariff.code).where(Tariff.code == "a4_bw").with_for_update(nowait=True))
                self.assertIsInstance(error.exception.orig, LockNotAvailable)
            finally:
                proceed.set()
            self.assertEqual(confirmation.result(timeout=5).status_code, 303)
        self.assertEqual(self.saved_order().price["total"], 1600)

    def test_access_and_csrf(self):
        """Ограничивает отправку форм и скачивание владельцем"""
        self.upload((pdf(1), "Документ.pdf"))
        order = self.saved_order()
        target = f"{self.url}/files/{order.documents[0].id}"
        response = self.client.get(target)
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.login("other").get(target).status_code, 404)
        self.assertEqual(self.login("worker").get(target).status_code, 403)
        self.assertEqual(self.login("admin").get(target).status_code, 403)
        self.assertEqual(self.app.test_client().get(target).status_code, 302)
        self.assertEqual(self.client.post(f"{self.url}/remove", data={"version": order.version}).status_code, 400)

    def test_partial_upload_and_failed_replacement(self):
        """Сохраняет принятую загрузку и не удаляет PDF при ошибке замены"""
        response = self.upload((pdf(2), "Успех.pdf"), (pdf(1, "secret"), "Пароль.pdf"), (BytesIO(b"%PDF-1.6"), "Ошибка.pdf"))
        self.assertEqual(response.status_code, 303)
        body = self.client.get(response.location).get_data(as_text=True)
        self.assertIn("PDF без шифрования", body)
        self.assertIn("Не удалось прочитать PDF", body)
        first, = self.saved_order().documents
        self.parameters(**{f"pages_{first.id}": "2"})
        self.post(f"upload/{first.id}", {"pdf": (BytesIO(b"x"), "Испорчен.pdf")})
        self.assertEqual(self.saved_order().documents[0].file_key, first.file_key)
        self.post(f"upload/{first.id}", {"pdf": (pdf(4), "Замена.pdf")})
        second, = self.saved_order().documents
        self.assertEqual((second.name, second.page_range), ("Замена.pdf", ""))
        self.assertFalse((self.directory / "uploads" / f"{first.file_key}.pdf").exists())
        self.post("remove")
        self.assertEqual(list((self.directory / "uploads").iterdir()), [])

    def test_replacement_from_stale_documents_leaves_current_pdf(self):
        """Показывает форму без JavaScript и отклоняет замену из старой вкладки"""
        self.upload((pdf(2), "Исходный.pdf"))
        order = self.saved_order()
        document, = order.documents
        location = f"{self.url}/documents?replace={document.id}"
        page = self.client.get(location).get_data(as_text=True)
        self.assertIn("Заменить Исходный.pdf", page)
        self.assertIn(f'action="{self.url}/upload/{document.id}"', page)

        self.post(f"upload/{document.id}", {"pdf": (pdf(3), "Новый.pdf")})
        response = self.post(f"upload/{document.id}", {
            "version": order.version, "pdf": (pdf(4), "Старая вкладка.pdf"),
        })
        self.assertEqual(response.status_code, 303)
        self.assertIn("Черновик изменился", self.client.get(response.location).get_data(as_text=True))
        current, = self.saved_order().documents
        self.assertEqual((current.name, current.pages), ("Новый.pdf", 3))

    def test_addon_and_range_validation(self):
        """Проверяет листы на экземпляр и действующие ограничения печати"""
        self.upload((pdf(100), "Заказ.pdf"))
        doc, = self.saved_order().documents
        self.assertEqual(self.parameters(finishing="bind").status_code, 422)
        self.assertEqual(self.parameters(mode="photo").status_code, 422)
        self.assertEqual(self.parameters(copies="51").status_code, 422)
        self.assertEqual(self.parameters(**{f"pages_{doc.id}": "1-102"}).status_code, 422)
        self.assertEqual(self.parameters(finishing="bind", **{f"pages_{doc.id}": "1-98"}).status_code, 303)
        self.assertIn("984 ₽", self.client.get(f"{self.url}/review").get_data(as_text=True))

    def test_duplex_changes_sheets_and_can_change_binding_price(self):
        """Сравнивает цену печати, листы и доплаты для двух режимов"""
        self.upload((pdf(51), "Доклад.pdf"), (pdf(3), "Приложение.pdf"))
        fields = {"format": "a4", "mode": "bw", "copies": "2"}
        for finishing, mode, sheets, total in (
            ("none", "one", 108, 432), ("none", "both", 56, 432),
            ("bind", "one", 108, 932), ("bind", "both", 56, 832),
            ("diploma", "one", 108, 2532), ("diploma", "both", 56, 2532),
        ):
            with self.subTest(finishing=finishing, mode=mode):
                result = self.parameters("preview", **fields, finishing=finishing, sides=mode)
                self.assertEqual(result.status_code, 200)
                body = result.json["summary"]
                self.assertIn("data-printed-sides>108<", body)
                self.assertIn(f"data-print-sheets>{sheets}<", body)
                self.assertIn(f"{total} ₽", body)

    def test_preview_requires_current_version_and_does_not_save(self):
        """Проверяет расчет при вводе и защищает черновик от устаревшей вкладки"""
        self.upload((pdf(3), "Заказ.pdf"))
        order = self.saved_order()
        document_id = order.documents[0].id
        original_page = self.client.get(f"{self.url}/parameters")
        data = {"document_id": document_id, "format": "a3", "mode": "color", "sides": "one", "finishing": "none", "copies": "2",
                "original_settings": unescape(input_value(original_page, "original_settings"))}
        response = self.post("preview", data, form="parameters")
        self.assertEqual(response.status_code, 200)
        self.assertIn("300 ₽", response.json["summary"])
        self.assertIsNone(self.saved_order().documents[0].settings)
        self.parameters()
        conflict = self.post("parameters", data | {"version": order.version})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn('value="a3" required checked', conflict.get_data(as_text=True))
        self.assertEqual(self.saved_order().documents[0].settings["format"], "a4")
        self.assertTrue(self.client.get(self.url).location.endswith("/review"))

    def test_stale_form_keeps_newer_settings_in_other_fields(self):
        """Повторное сохранение оставляет настройки, обновленные в другой вкладке"""
        self.upload((pdf(7), "Основной.pdf"), (pdf(3), "Приложение.pdf"))
        order = self.saved_order()
        first, second = order.documents
        original_page = self.client.get(f"{self.url}/parameters")
        original = unescape(input_value(original_page, "original_settings"))
        self.assertEqual(self.post("parameters", {"document_id": second.id, "copies": "4", "action": "save"}).status_code, 303)
        conflict = self.post("parameters", {
            "version": order.version, "document_id": first.id, "format": "a3",
            "original_settings": original, "document_settings": original,
        })
        self.assertEqual(conflict.status_code, 409)
        fields = unescape(input_value(conflict, "document_settings"))
        restored = loads(fields)
        self.assertEqual(restored[str(first.id)]["format"], "a3")
        self.assertEqual(restored[str(second.id)]["copies"], 4)
        self.assertEqual(self.post("parameters", {
            "document_id": first.id, "document_settings": fields, "action": "save",
        }).status_code, 303)
        self.assertEqual(self.saved_order().documents[1].settings["copies"], 4)

    def test_stale_parameters_skip_replaced_pdf(self):
        """Переносит правки второго PDF, если первый был заменен"""
        self.upload((pdf(7), "Основной.pdf"), (pdf(3), "Приложение.pdf"))
        order = self.saved_order()
        first, second = order.documents
        page = self.client.get(f"{self.url}/parameters")
        original = unescape(input_value(page, "original_settings"))
        settings = loads(unescape(input_value(page, "document_settings")))
        settings[str(second.id)]["copies"] = 3
        self.assertEqual(self.post(f"upload/{first.id}", {"pdf": (pdf(7), "Замена.pdf")}).status_code, 303)
        conflict = self.post("parameters", {
            "version": order.version, "document_id": first.id, "pages": "2-4",
            "original_settings": original, "document_settings": dumps(settings),
        })
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("Правки к прежнему файлу", conflict.get_data(as_text=True))
        restored = loads(unescape(input_value(conflict, "document_settings")))
        self.assertEqual(restored[str(first.id)]["pages"], "")
        self.assertEqual(restored[str(second.id)]["copies"], 3)

    def test_header_and_print_quote_use_same_tariffs(self):
        """Показывает в прайсе те же ставки, по которым посчитана печать"""
        self.upload((pdf(4), "Заказ.pdf"))
        with self.app.app_context():
            with open_session() as db:
                tariffs = read_tariffs(db)
        tariffs["a4_bw"].price_kopecks = 555
        with patch("printshop.orders.drafts.read_tariffs", return_value=tariffs) as read:
            page = self.client.get(f"{self.url}/parameters")
        read.assert_called_once()
        self.assertEqual(page.status_code, 200)
        header, contents = page.get_data(as_text=True).split("</header>", 1)
        self.assertIn("5,55 ₽", header)
        self.assertIn("22,20 ₽", contents)

    def test_individual_settings_price_and_apply_to_all(self):
        """Сохраняет разные настройки и копирует режим печати без диапазонов"""
        self.upload((pdf(7), "Основной.pdf"), (pdf(3), "Приложение.pdf"))
        first, second = self.saved_order().documents
        configured = {
            first.id: {"format": "a3", "mode": "color", "sides": "both", "finishing": "none", "copies": 2, "pages": "1-4"},
            second.id: {"format": "a4", "mode": "bw", "sides": "one", "finishing": "none", "copies": 3, "pages": "2-3"},
        }
        data = {"document_id": first.id, "document_settings": dumps(configured)}
        preview = self.post("preview", data).json
        self.assertEqual(preview["prices"], {str(first.id): "400 ₽", str(second.id): "24 ₽"})
        self.assertIn("424 ₽", preview["summary"])
        response = self.post("parameters", data | {"action": "documents"})
        self.assertEqual(response.location, f"{self.url}/documents")
        restored, other = self.saved_order().documents
        self.assertEqual((restored.settings["format"], other.settings["copies"]), ("a3", 3))
        self.assertEqual((restored.page_range, other.page_range), ("1-4", "2-3"))
        restarted = create_app(self.config, instance_path=str(self.directory))
        self.addCleanup(restarted.extensions["database"].dispose)
        client = restarted.test_client()
        client.set_cookie("session", self.client.get_cookie("session").value)
        body = client.get(f"{self.url}/parameters?document_id={second.id}").get_data(as_text=True)
        self.assertIn('value="a4" required checked', body)
        self.assertIn('value="2-3"', body)
        self.assertIn("424 ₽", body)
        response = self.post("parameters", data | {"action": "apply"})
        self.assertEqual(response.status_code, 303)
        copied, same_mode = self.saved_order().documents
        self.assertEqual(copied.settings, same_mode.settings)
        self.assertEqual((copied.page_range, same_mode.page_range), ("1-4", "2-3"))
        self.assertIn("600 ₽", self.client.get(f"{self.url}/review").get_data(as_text=True))

    def test_invalid_document_does_not_hide_other_document_price(self):
        """Сохраняет рабочую цену PDF и выделяет документ с ошибкой"""
        self.upload((pdf(7), "Первый.pdf"), (pdf(3), "Второй.pdf"))
        first, second = self.saved_order().documents
        data = {"document_id": second.id, "pages": "9", "action": "continue"}
        preview = self.post("preview", data).json
        self.assertEqual(preview["prices"], {str(first.id): "28 ₽"})
        self.assertIn("pages", preview["problems"][str(second.id)])
        self.assertEqual(self.post("parameters", data).status_code, 422)
        self.assertEqual(self.saved_order().documents[1].page_range, "9")
        self.assertTrue(self.client.get(f"{self.url}/review").location.endswith(f"document_id={second.id}"))

    def test_stale_review_with_invalid_parameters_preserves_customer_input(self):
        """Оставляет имя и комментарий при конфликте на подтверждении"""
        self.upload((pdf(3), "Заказ.pdf"))
        self.parameters()
        previous = self.confirmation() | {"comment": "Комментарий к печати"}
        document = self.saved_order().documents[0]
        self.assertEqual(self.post("parameters", {"document_id": document.id, "pages": "9", "action": "save"}).status_code, 303)
        response = self.client.post(f"{self.url}/review", data=previous)
        self.assertEqual(response.status_code, 409)
        body = response.get_data(as_text=True)
        self.assertIn("Анна Петрова", body)
        self.assertIn("Комментарий к печати", body)
        self.assertNotIn('value="confirm"', body)

    def test_stale_review_after_new_upload_preserves_distinct_edits(self):
        """Сохраняет правки заказчика и свежий комментарий после добавления PDF"""
        self.upload((pdf(3), "Первый.pdf"))
        self.parameters()
        previous = self.confirmation() | {"comment": "", "customer_name": "Анна Петрова"}
        updated = self.client.post(f"{self.url}/review", data=previous | {
            "action": "save", "customer_name": "", "comment": "Новый комментарий из другой вкладки",
        })
        self.assertEqual(updated.status_code, 303)
        self.assertEqual(self.upload((pdf(2), "Новый.pdf")).status_code, 303)
        conflict = self.client.post(f"{self.url}/review", data=previous)
        self.assertEqual(conflict.status_code, 409)
        body = conflict.get_data(as_text=True)
        self.assertIn("Анна Петрова", body)
        self.assertRegex(body, r'<textarea[^>]+>Новый комментарий из другой вкладки</textarea>')
        self.assertIn("Новый.pdf", body)
        self.assertNotIn('value="confirm"', body)

    def test_damaged_file_cannot_be_downloaded_or_confirmed(self):
        """Отклоняет PDF измененного размера и оставляет заказ черновиком"""
        self.upload((pdf(3), "Заказ.pdf"))
        self.parameters()
        data = self.confirmation()
        document = self.saved_order().documents[0]
        path = self.directory / "uploads" / f"{document.file_key}.pdf"
        path.write_bytes(b"%PDF-1.6")
        self.assertEqual(self.client.get(f"{self.url}/files/{document.id}").status_code, 404)
        response = self.client.post(f"{self.url}/review", data=data)
        self.assertEqual(response.status_code, 422)
        self.assertIn("отсутствует или поврежден", response.get_data(as_text=True))
        self.assertEqual(self.saved_order().status, "draft")

    def test_failed_directory_sync_preserves_previous_pdf(self):
        """Откатывает замену файла при ошибке записи каталога"""
        self.upload((pdf(3), "Исходный.pdf"))
        original = self.saved_order().documents[0]
        with patch("printshop.orders.drafts.sync_upload_directory", side_effect=OSError("sync failed")):
            response = self.post(f"upload/{original.id}", {"pdf": (pdf(2), "Новый.pdf")})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.saved_order().documents[0].file_key, original.file_key)
        self.assertEqual([path.stem for path in (self.directory / "uploads").iterdir()], [original.file_key])

    def test_initialization_preserves_legacy_quote(self):
        """Показывает прежний расчет оформленного заказа после init-db"""
        self.upload((pdf(7), "Основной.pdf"), (pdf(3), "Приложение.pdf"))
        first, second = self.saved_order().documents
        self.assertEqual(self.parameters(**{f"pages_{first.id}": "1-5", f"pages_{second.id}": "3"}).status_code, 303)
        self.assertEqual(self.client.post(f"{self.url}/review", data=self.confirmation()).status_code, 303)
        order = self.saved_order()
        old_quote = order.price.copy()
        old_quote["copies"] = 2
        old_quote.pop("sides")
        for item in old_quote["documents"]:
            item.pop("copies")
        with self.app.app_context(), open_session() as db, db.begin():
            db.execute(update(Order).where(Order.id == order.id).values(price=old_quote))
        for _ in range(2):
            result = self.app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
        migrated = self.saved_order()
        self.assertEqual(migrated.price, old_quote)
        self.assertEqual([doc.settings["copies"] for doc in migrated.documents], [2, 2])
        self.assertEqual([doc.page_range for doc in migrated.documents], ["1-5", "3"])
        body = self.client.get(self.url).get_data(as_text=True)
        self.assertIn("48 ₽", body)
        self.assertIn("data-printed-sides>12<", body)

    def test_draft_persists_after_restart(self):
        """Восстанавливает черновик и скачивание после создания нового приложения"""
        self.upload((pdf(2), "Черновик.pdf"))
        self.parameters()
        review = self.confirmation()
        response = self.client.post(f"{self.url}/review", data=review | {"action": "save", "comment": "На выдачу"})
        self.assertEqual(response.status_code, 303)
        restarted = create_app(self.config, instance_path=str(self.directory))
        self.addCleanup(restarted.extensions["database"].dispose)
        client = restarted.test_client()
        client.set_cookie("session", self.client.get_cookie("session").value)
        page = client.get(f"{self.url}/review").get_data(as_text=True)
        self.assertIn("Черновик.pdf", page)
        self.assertIn("На выдачу", page)
        self.assertIn("16 ₽", page)

    def test_file_rollback_preserves_existing_pdf(self):
        """Удаляет новый файл после сбоя транзакции и сохраняет старый PDF"""
        self.upload((pdf(2), "Исходный.pdf"))
        original, = self.saved_order().documents

        def fail_after_write(*args):
            """Записывает файл и вызывает сбой до фиксации базы"""
            attach_documents(*args)
            raise RuntimeError("write failed")

        with patch("printshop.orders.drafts.attach_documents", side_effect=fail_after_write), self.assertRaises(RuntimeError):
            self.post(f"upload/{original.id}", {"pdf": (pdf(2), "Новый.pdf")})
        self.assertEqual(self.saved_order().documents[0].file_key, original.file_key)
        self.assertEqual([path.stem for path in (self.directory / "uploads").iterdir()], [original.file_key])

    def test_disconnect_after_commit_keeps_linked_pdf(self):
        """Сохраняет PDF, если транзакция завершилась до обрыва связи"""
        self.upload((pdf(2), "Исходный.pdf"))
        original, = self.saved_order().documents
        engine = self.app.extensions["database"]
        commit = engine.dialect.do_commit

        def commit_then_disconnect(connection):
            """Подтверждает запись в базе и теряет ответ сервера"""
            commit(connection)
            raise PsycopgError("Lost connection during commit")

        with patch.object(engine.dialect, "do_commit", side_effect=commit_then_disconnect):
            with self.assertLogs(self.app.logger, level="ERROR"):
                response = self.post(f"upload/{original.id}", {"pdf": (pdf(3), "Новый.pdf")})
        self.assertEqual(response.status_code, 503)
        replacement, = self.saved_order().documents
        self.assertNotEqual(replacement.file_key, original.file_key)
        self.assertEqual(replacement.pages, 3)
        response = self.client.get(f"{self.url}/files/{replacement.id}")
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)

    def test_write_waiting_for_lock_returns_service_unavailable(self):
        """Останавливает запрос, если строка заказа долго остается занятой"""
        with self.app.app_context(), open_session() as db, db.begin():
            db.scalar(select(Order.id).with_for_update())
            with self.assertLogs(self.app.logger, level="ERROR") as logged:
                response = self.post("remove")
        self.assertEqual(response.status_code, 503)
        self.assertIn("lock timeout", "\n".join(logged.output))
        self.assertEqual(self.saved_order().status, "draft")

    def test_cleanup_keeps_linked_and_recent_files(self):
        """Удаляет старые несвязанные файлы и сохраняет документы заказа"""
        self.upload((pdf(1), "Документ.pdf"))
        upload_path = self.directory / "uploads"
        linked, = upload_path.iterdir()
        orphan = upload_path / ("f" * 32 + ".pdf")
        recent = upload_path / ("e" * 32 + ".pdf")
        orphan.touch()
        recent.touch()
        old = time() - 90_000
        utime(linked, (old, old))
        utime(orphan, (old, old))
        result = self.app.test_cli_runner().invoke(args=["clean-print-files"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(set(upload_path.iterdir()), {linked, recent})
