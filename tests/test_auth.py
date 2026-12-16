"""Проверяет вход, сеансы и доступ к кабинетам"""

import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from unittest.mock import patch

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from printshop.app import create_app
from printshop.auth import password_matches
from printshop.database import ACTIVE, ADMIN, CUSTOMER, DISABLED, PENDING, WORKER, LoginSession, Tariff, User, open_session
from database_support import test_database
from printshop.price_list import TARIFF_SPECS

PASSWORD = "auth test password"
PASSWORD_HASH = generate_password_hash(PASSWORD)
NEW_PASSWORD = "новый пароль"


class AuthTests(unittest.TestCase):
    """Проверяет авторизацию на временной базе PostgreSQL"""

    def setUp(self):
        """Создает временную базу и по учетной записи каждой роли"""
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.app = create_app(
            {"TESTING": True, "SECRET_KEY": "auth-test-key", "DATABASE_URL": test_database(self)},
            instance_path=str(directory),
        )
        self.assertEqual(self.app.test_cli_runner().invoke(args=["init-db"]).exit_code, 0)
        self.addCleanup(self.app.extensions["database"].dispose)
        with self.app.app_context(), open_session() as db, db.begin():
            db.add_all(
                User(login=role, password_hash=PASSWORD_HASH, role=role)
                for role in (CUSTOMER, WORKER, ADMIN)
            )

    def test_project_information_has_public_fallback(self):
        """Проверяет доступ к теме и исполнителю из меню без входа"""
        client = self.app.test_client()
        home = client.get("/").get_data(as_text=True)
        self.assertIn('href="/about" data-about-link', home)
        self.assertIn('id="about-dialog" aria-labelledby="about-title"', home)
        response = client.get("/about")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Сергеева Софья", response.get_data(as_text=True))
        self.assertIn("оформления и обработки заказов на печать", response.get_data(as_text=True))

    def test_server_error_page_does_not_read_tariffs(self):
        """Проверяет ответ 500 без повторного обращения за прайсом"""
        def fail():
            """Вызывает ошибку для проверки ответа Flask"""
            raise RuntimeError("Контрольный сбой")

        self.app.add_url_rule("/test-error", view_func=fail)
        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        with patch.dict(self.app.jinja_env.globals, {"get_public_prices": lambda: self.fail("Прочитан прайс")}), \
                self.assertLogs(self.app.logger, level="ERROR"):
            response = self.app.test_client().get("/test-error")
        self.assertEqual(response.status_code, 500)
        self.assertIn("Запрос не выполнен", response.get_data(as_text=True))
        self.assertNotIn("Контрольный сбой", response.get_data(as_text=True))

    def form_values(self, client, path, *names):
        """Читает скрытые поля names из формы клиента по указанному пути"""
        response = client.get(path)
        self.assertEqual(response.status_code, 200)
        values = {}
        for name in names:
            match = re.search(fr'name="{name}" value="([^"]*)"'.encode(), response.data)
            self.assertIsNotNone(match)
            values[name] = match[1].decode()
        return values

    def form_token(self, client, path):
        """Возвращает токен формы клиента по указанному пути"""
        return self.form_values(client, path, "csrf_token")["csrf_token"]

    def tariff_values(self, client):
        """Читает цены и версии из общей формы прайса"""
        fields = [name for code in TARIFF_SPECS for name in (code, f"original_{code}", f"version_{code}")]
        return self.form_values(client, "/cabinet/admin/tariffs", "csrf_token", *fields)

    def sign_in(self, client, login, password=PASSWORD):
        """Выполняет вход клиента client с логином login и паролем password"""
        return client.post(
            "/login",
            data={
                "login": login,
                "password": password,
                "csrf_token": self.form_token(client, "/login"),
            },
        )

    def submit(self, client, path, **fields):
        """Отправляет поля формы клиента по указанному пути"""
        fields["csrf_token"] = self.form_token(client, path)
        return client.post(path, data=fields)

    def user_id(self, login):
        """Возвращает ID пользователя с указанным логином"""
        with self.app.app_context(), open_session() as db:
            return db.scalar(select(User.id).where(User.login == login))

    def temporary_password(self, response):
        """Читает пароль из ответа на выдачу доступа"""
        match = re.search(rb"<code>([A-Za-z0-9_-]+)</code>", response.data)
        self.assertIsNotNone(match)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return match[1].decode()

    def activate(self, client, login, temporary, password=NEW_PASSWORD):
        """Активирует доступ клиента по логину и временному паролю"""
        return self.submit(
            client, "/activate", login=login, current_password=temporary,
            password=password, password_repeat=password,
        )

    def staff_access(self, client, edit, action="issue"):
        """Отправляет действие из актуальной карточки сотрудника"""
        values = self.form_values(client, edit, "csrf_token", "access_version")
        return client.post(edit + "/access", data={"action": action, **values})

    def test_role_access(self):
        """Проверяет перенаправление гостя и доступ только к своему кабинету"""
        for role in (CUSTOMER, WORKER, ADMIN):
            with self.subTest(role=role):
                client = self.app.test_client()
                path = f"/cabinet/{role}"
                self.assertEqual(client.get(path).location, "/login")
                response = self.sign_in(client, f" {role.upper()} ")
                self.assertEqual((response.status_code, response.location), (303, path))
                page = client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn("no-store", page.headers["Cache-Control"])
                self.assertIn(b'action="/logout"', page.data)
                self.assertEqual(client.get("/login").location, path)
                for other in (CUSTOMER, WORKER, ADMIN):
                    if other != role:
                        self.assertEqual(client.get(f"/cabinet/{other}").status_code, 403)

    def test_tariffs_sync_and_survive_initialization(self):
        """Проверяет цены в базе и шапке после правки и повторного init-db"""
        with self.app.app_context(), open_session() as db:
            prices = {row.code: row.price_kopecks for row in db.scalars(select(Tariff))}
        self.assertEqual(len(prices), 14)
        self.assertEqual(prices["a3_photo"], 8000)
        self.assertEqual(prices["diploma"], 52500)
        self.assertNotIn("tshirt", prices)

        guest = self.app.test_client()
        initial = guest.get("/").get_data(as_text=True)
        self.assertIn("4 ₽", initial)
        self.assertNotIn("Футболка с принтом", initial)
        admin = self.app.test_client()
        self.assertEqual(self.sign_in(admin, ADMIN).status_code, 303)
        path = "/cabinet/admin/tariffs"
        values = self.tariff_values(admin)
        response = admin.post(path, data={**values, "a4_bw": "17,05", "a3_photo": "82"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Цены сохранены", response.get_data(as_text=True))
        self.assertEqual(self.app.test_cli_runner().invoke(args=["init-db"]).exit_code, 0)
        self.assertIn("17,05 ₽", guest.get("/").get_data(as_text=True))
        self.assertIn("82 ₽", guest.get("/").get_data(as_text=True))
        with self.app.app_context(), open_session() as db:
            tariff = db.get(Tariff, "a4_bw")
            self.assertEqual((tariff.price_kopecks, tariff.version), (1705, 1))

    def test_tariff_permissions_and_csrf(self):
        """Проверяет роль, токен формы и код позиции"""
        path = "/cabinet/admin/tariffs"
        guest = self.app.test_client()
        self.assertEqual(guest.post(path).location, "/login")
        for role in (WORKER, CUSTOMER):
            with self.subTest(role=role):
                client = self.app.test_client()
                self.sign_in(client, role)
                self.assertEqual(client.get("/cabinet/admin/tariffs").status_code, 403)
                self.assertEqual(client.post(path).status_code, 403)
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        self.assertEqual(admin.post(path, data={"a4_bw": "10"}).status_code, 400)
        self.assertEqual(admin.get(path + "/a4_bw").status_code, 404)

    def test_tariff_price_validation_is_atomic(self):
        """Проверяет неверные суммы и сохранение тарифа после исправления"""
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        path = "/cabinet/admin/tariffs"
        values = self.tariff_values(admin)
        for price in ("0", "-1", "12,345", "1e2", "1000000000", "NaN"):
            with self.subTest(price=price):
                response = admin.post(path, data={**values, "a3_bw": price, "a4_bw": "8"})
                self.assertEqual(response.status_code, 422)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.get(Tariff, "a3_bw").price_kopecks, 1000)
            self.assertEqual(db.get(Tariff, "a4_bw").price_kopecks, 400)
        self.assertEqual(admin.post(path, data={**values, "a3_bw": "123.4"}).status_code, 303)
        self.assertIn("123,40 ₽", self.app.test_client().get("/").get_data(as_text=True))

    def test_removed_tariff_is_hidden_even_with_persisted_price(self):
        """Проверяет прайс при наличии старой позиции в рабочей базе"""
        with self.app.app_context(), open_session() as db, db.begin():
            db.add(Tariff(code="tshirt", price_kopecks=99999))
        guest, admin = self.app.test_client(), self.app.test_client()
        self.sign_in(admin, ADMIN)
        self.assertNotIn("999,99 ₽", guest.get("/").get_data(as_text=True))
        self.assertNotIn(b'name="tshirt"', admin.get("/cabinet/admin/tariffs").data)

    def test_stale_tariff_form_cannot_overwrite_price(self):
        """Проверяет сохранение первой правки при двух открытых формах"""
        first, second = self.app.test_client(), self.app.test_client()
        path = "/cabinet/admin/tariffs"
        for client in (first, second):
            self.sign_in(client, ADMIN)
        first_values = self.tariff_values(first)
        second_values = self.tariff_values(second)
        self.assertEqual(first.post(path, data={**first_values, "a3_color": "64"}).status_code, 303)
        conflict = second.post(path, data={**second_values, "a3_color": "65", "a4_bw": "8"})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn('name="a3_color" value="64"', conflict.get_data(as_text=True))
        self.assertIn('name="a4_bw" value="8"', conflict.get_data(as_text=True))
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.get(Tariff, "a3_color").price_kopecks, 6400)
            self.assertEqual(db.get(Tariff, "a4_bw").price_kopecks, 400)
        self.assertEqual(second.post(path, data={**second_values, "a4_bw": "8"}).status_code, 303)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.get(Tariff, "a4_bw").price_kopecks, 800)
            self.assertEqual(db.get(Tariff, "a3_color").price_kopecks, 6400)

    def test_invalid_tariff_draft_refreshes_untouched_prices(self):
        """Проверяет свежую цену в неизмененном поле после ошибки ввода"""
        first, second = self.app.test_client(), self.app.test_client()
        path = "/cabinet/admin/tariffs"
        for client in (first, second):
            self.sign_in(client, ADMIN)
        first_values = self.tariff_values(first)
        second_values = self.tariff_values(second)
        self.assertEqual(first.post(path, data={**first_values, "a4_color": "31"}).status_code, 303)
        response = second.post(path, data={**second_values, "a4_bw": "-1", "a3_bw": "12"})
        self.assertEqual(response.status_code, 422)
        page = response.get_data(as_text=True)
        self.assertIn('name="a4_color" value="31"', page)
        self.assertIn('name="original_a4_color" value="31"', page)
        self.assertIn('name="version_a4_color" value="1"', page)
        self.assertIn('name="a4_bw" value="-1"', page)
        self.assertIn('name="a3_bw" value="12"', page)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.get(Tariff, "a3_bw").price_kopecks, 1000)

    def test_login_errors_do_not_grant_access(self):
        """Проверяет единое сообщение при неверном пароле и неизвестном логине"""
        client = self.app.test_client()
        for login in (CUSTOMER, "unknown_user"):
            response = self.sign_in(client, login, "incorrect test password")
            self.assertEqual(response.status_code, 422)
            self.assertIn("Неверный логин или пароль".encode(), response.data)
            self.assertIn(f'value="{login}"'.encode(), response.data)
            self.assertNotIn(b"incorrect test password", response.data)
        self.assertEqual(client.get("/cabinet/customer").location, "/login")

    def test_login_requires_csrf_token(self):
        """Отклоняет вход без токена и с токеном другого клиента"""
        foreign = self.form_token(self.app.test_client(), "/login")
        client = self.app.test_client()
        self.form_token(client, "/login")
        for token in ("", foreign):
            response = client.post(
                "/login", data={"login": ADMIN, "password": PASSWORD, "csrf_token": token}
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(client.get("/cabinet/admin").location, "/login")

    def test_logout_revokes_copied_cookie_and_preserves_other_sessions(self):
        """Проверяет защиту выхода и отзыв только текущего сеанса"""
        client = self.app.test_client()
        other = self.app.test_client()
        anonymous_token = self.form_token(client, "/login")
        self.sign_in(client, ADMIN)
        self.sign_in(other, ADMIN)
        csrf = self.form_token(client, "/cabinet/admin")
        self.assertNotEqual(csrf, anonymous_token)
        self.assertEqual(client.get("/logout").status_code, 405)
        self.assertEqual(client.post("/logout", data={"csrf_token": anonymous_token}).status_code, 400)
        self.assertEqual(client.get("/cabinet/admin").status_code, 200)

        cookie_name = self.app.config["SESSION_COOKIE_NAME"]
        cookie = client.get_cookie(cookie_name)
        response = client.post("/logout", data={"csrf_token": csrf})
        self.assertEqual((response.status_code, response.location), (303, "/"))
        self.assertIsNone(client.get_cookie(cookie_name))
        client.set_cookie(cookie_name, cookie.value)
        self.assertEqual(client.get("/cabinet/admin").location, "/login")
        self.assertEqual(other.get("/cabinet/admin").status_code, 200)

    def test_expired_session_is_removed_on_request(self):
        """Проверяет удаление истекшего сеанса и возврат на страницу входа"""
        client = self.app.test_client()
        self.sign_in(client, CUSTOMER)
        with client.session_transaction() as browser:
            digest = sha256(browser["login_token"].encode()).hexdigest()
        with self.app.app_context(), open_session() as db, db.begin():
            db.get(LoginSession, digest).expires_at = 0
        response = client.get("/cabinet/customer", follow_redirects=True)
        self.assertIn("Сеанс завершен".encode(), response.data)
        with self.app.app_context(), open_session() as db:
            self.assertIsNone(db.get(LoginSession, digest))

    def test_login_cleans_up_expired_sessions(self):
        """Проверяет очистку остальных истекших сеансов при входе"""
        with self.app.app_context(), open_session() as db, db.begin():
            member = db.scalar(select(User).where(User.role == WORKER))
            db.add(LoginSession(token_hash="0" * 64, user_id=member.id, expires_at=0))
        self.sign_in(self.app.test_client(), CUSTOMER)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(len(db.scalars(select(LoginSession)).all()), 1)
            self.assertIsNone(db.get(LoginSession, "0" * 64))

    def test_role_change_applies_to_active_session(self):
        """Учитывает текущую роль из базы даже после успешного входа"""
        client = self.app.test_client()
        self.sign_in(client, WORKER)
        with self.app.app_context(), open_session() as db, db.begin():
            db.scalar(select(User).where(User.login == WORKER)).role = CUSTOMER
        self.assertEqual(client.get("/cabinet/worker").status_code, 403)
        self.assertEqual(client.get("/cabinet/customer").status_code, 200)

    def test_active_session_survives_app_restart(self):
        """Восстанавливает действующий сеанс при том же ключе и базе"""
        first = self.app.test_client()
        self.assertEqual(self.sign_in(first, WORKER).status_code, 303)
        name = self.app.config["SESSION_COOKIE_NAME"]
        second_app = create_app(
            {"TESTING": True, "SECRET_KEY": self.app.secret_key, "DATABASE_URL": self.app.config["DATABASE_URL"]},
            instance_path=self.app.instance_path,
        )
        self.addCleanup(second_app.extensions["database"].dispose)
        second = second_app.test_client()
        second.set_cookie(name, first.get_cookie(name).value)
        self.assertEqual(second.get("/cabinet/worker").status_code, 200)

    def test_deleting_user_removes_sessions(self):
        """Проверяет удаление сеансов вместе с учетной записью"""
        client = self.app.test_client()
        self.sign_in(client, CUSTOMER)
        with self.app.app_context(), open_session() as db, db.begin():
            db.delete(db.scalar(select(User).where(User.login == CUSTOMER)))
        self.assertEqual(client.get("/cabinet/customer").location, "/login")
        with self.app.app_context(), open_session() as db:
            self.assertIsNone(db.scalar(select(LoginSession)))

    def test_init_creates_sessions_table_and_preserves_users(self):
        """Проверяет добавление новой таблицы к базе с существующими пользователями"""
        LoginSession.__table__.drop(self.app.extensions["database"])
        result = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.sign_in(self.app.test_client(), ADMIN).status_code, 303)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(len(db.scalars(select(User)).all()), 3)
            self.assertIsNotNone(db.scalar(select(LoginSession)))

    def test_login_when_database_or_key_is_unavailable(self):
        """Проверяет ответ 503 при недоступности сеансов или ключа Flask"""
        LoginSession.__table__.drop(self.app.extensions["database"])
        with self.assertLogs(self.app.logger, level="ERROR"):
            response = self.sign_in(self.app.test_client(), ADMIN)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"login_sessions", response.data)
        self.app.secret_key = None
        self.assertEqual(self.app.test_client().get("/login").status_code, 503)

    def test_auth_forms_limit_request_size(self):
        """Отклоняет слишком большие запросы к формам"""
        client = self.app.test_client()
        for path in ("/login", "/register"):
            with self.subTest(path=path):
                response = client.post(path, data={"login": "x" * 16_384})
                self.assertEqual(response.status_code, 413)
        self.assertEqual(self.sign_in(client, CUSTOMER).status_code, 303)
        response = client.post("/logout", data={"csrf_token": "x" * 16_384})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(client.get("/cabinet/customer").status_code, 200)

    def test_host_and_page_response_protection(self):
        """Проверяет локальный адрес, защиту страниц и атрибуты cookie"""
        client = self.app.test_client()
        self.assertEqual(client.get("/", headers={"Host": "example.invalid"}).status_code, 400)
        for path in ("/", "/login", "/register", "/cabinet/admin"):
            with self.subTest(path=path):
                page = client.get(path, headers={"Host": "127.0.0.1:8000"})
                self.assertIn("no-store", page.headers["Cache-Control"])
                self.assertEqual(page.headers["X-Frame-Options"], "DENY")
                if path == "/login":
                    self.assertIn("HttpOnly", page.headers["Set-Cookie"])
                    self.assertIn("SameSite=Lax", page.headers["Set-Cookie"])

    def test_staff_creation_editing_and_activation(self):
        """Проверяет добавление, изменение логина и активацию сотрудника"""
        admin = self.app.test_client()
        self.assertEqual(self.sign_in(admin, ADMIN).status_code, 303)
        create = "/cabinet/admin/staff/new"
        self.assertEqual(self.submit(admin, create, name="", login="bad").status_code, 422)
        self.assertEqual(self.submit(admin, create, name="Артем\0", login="print.staff").status_code, 422)
        self.assertEqual(self.submit(admin, create, name="Сотрудник", login=CUSTOMER).status_code, 422)
        with patch("printshop.accounts.time", return_value=2_000_000_000):
            page = self.submit(admin, create, name="Артем", login=" Print.Staff ", role=ADMIN)
        self.assertEqual(page.status_code, 201)
        temporary = self.temporary_password(page)
        staff_id = self.user_id("print.staff")
        with self.app.app_context(), open_session() as db:
            user = db.get(User, staff_id)
            self.assertEqual((user.role, user.access_state), (WORKER, PENDING))
            self.assertEqual(user.temporary_password_expires_at, 2_000_086_400)
            self.assertNotEqual(user.password_hash, temporary)
        path = f"/cabinet/admin/staff/{staff_id}"
        self.assertNotIn(temporary.encode(), admin.get(path).data)
        self.assertNotIn(temporary.encode(), admin.get_cookie("session").value.encode())
        self.assertEqual(self.submit(admin, path, name="Артем Иванов", login="print.new").status_code, 303)
        self.assertEqual(self.user_id("print.new"), staff_id)
        self.assertIn("Артем Иванов".encode(), admin.get("/cabinet/admin").data)
        worker = self.app.test_client()
        self.assertEqual(self.sign_in(worker, "print.new", temporary).status_code, 422)
        self.assertEqual(self.activate(worker, "print.new", temporary, temporary).status_code, 422)
        changed = self.activate(worker, "print.new", temporary)
        self.assertEqual((changed.status_code, changed.location), (303, "/login"))
        self.assertEqual(self.activate(worker, "print.new", temporary).status_code, 422)
        self.assertEqual(self.sign_in(worker, "print.new", NEW_PASSWORD).location, "/cabinet/worker")

    def test_staff_access_requires_admin_and_only_targets_workers(self):
        """Запрещает другим ролям менять персонал и защищает администратора"""
        admin_id = self.user_id(ADMIN)
        worker_id = self.user_id(WORKER)
        edit = f"/cabinet/admin/staff/{worker_id}"
        self.assertEqual(self.app.test_client().get(edit).location, "/login")
        for role in (CUSTOMER, WORKER):
            client = self.app.test_client()
            self.sign_in(client, role)
            self.assertEqual(client.get(edit).status_code, 403)
            self.assertEqual(client.post(edit + "/access", data={"action": "disable"}).status_code, 403)
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        self.assertEqual(admin.post(edit + "/access", data={"action": "disable"}).status_code, 400)
        values = self.form_values(admin, edit, "csrf_token", "access_version")
        for target in (admin_id, self.user_id(CUSTOMER)):
            path = f"/cabinet/admin/staff/{target}"
            self.assertEqual(admin.get(path).status_code, 404)
            response = admin.post(path + "/access", data={"action": "disable", **values})
            self.assertEqual(response.status_code, 404)
        self.assertEqual(admin.get("/cabinet/admin").status_code, 200)

    def test_staff_routes_reject_invalid_ids(self):
        """Проверяет ответ 404 для номеров вне диапазона базы"""
        admin = self.app.test_client()
        self.assertEqual(self.sign_in(admin, ADMIN).status_code, 303)
        edit = f"/cabinet/admin/staff/{self.user_id(WORKER)}"
        values = self.form_values(admin, edit, "csrf_token", "access_version")
        for user_id in (0, 2**63):
            with self.subTest(user_id=user_id):
                path = f"/cabinet/admin/staff/{user_id}"
                self.assertEqual(admin.get(path).status_code, 404)
                response = admin.post(path + "/access", data={"action": "disable", **values})
                self.assertEqual(response.status_code, 404)

    def test_staff_disable_reissue_and_expiry(self):
        """Проверяет отзыв сеансов, возврат доступа и срок пароля"""
        admin = self.app.test_client()
        worker = self.app.test_client()
        self.sign_in(admin, ADMIN)
        self.sign_in(worker, WORKER)
        edit = f"/cabinet/admin/staff/{self.user_id(WORKER)}"
        self.assertEqual(self.staff_access(admin, edit, "disable").status_code, 303)
        self.assertEqual(worker.get("/cabinet/worker").location, "/login")
        self.assertEqual(self.sign_in(worker, WORKER).status_code, 422)
        with self.app.app_context(), open_session() as db:
            user = db.scalar(select(User).where(User.login == WORKER))
            self.assertEqual(user.access_state, DISABLED)
            self.assertIsNone(db.scalar(select(LoginSession).where(LoginSession.user_id == user.id)))

        first = self.temporary_password(self.staff_access(admin, edit))
        second = self.temporary_password(self.staff_access(admin, edit))
        self.assertEqual(self.activate(worker, WORKER, first).status_code, 422)
        self.assertEqual(self.activate(worker, WORKER, second).status_code, 303)

    def test_expired_password_is_rejected_at_update(self):
        """Проверяет срок при записи, даже если проверка началась вовремя"""
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        worker_id = self.user_id(WORKER)
        edit = f"/cabinet/admin/staff/{worker_id}"
        temporary = self.temporary_password(self.staff_access(admin, edit))
        expired_at = int(time()) - 1
        with self.app.app_context(), open_session() as db, db.begin():
            db.get(User, worker_id).temporary_password_expires_at = expired_at
        with patch("printshop.accounts.time", return_value=expired_at - 1):
            page = self.activate(self.app.test_client(), WORKER, temporary)
        self.assertEqual(page.status_code, 422)
        with self.app.app_context(), open_session() as db:
            self.assertEqual(db.get(User, worker_id).access_state, PENDING)

    def test_repeated_staff_access_request_leaves_current_session_intact(self):
        """Проверяет безопасный повтор запроса после активации сотрудника"""
        admin = self.app.test_client()
        worker = self.app.test_client()
        self.sign_in(admin, ADMIN)
        edit = f"/cabinet/admin/staff/{self.user_id(WORKER)}"
        data = {"action": "issue", **self.form_values(admin, edit, "csrf_token", "access_version")}
        temporary = self.temporary_password(admin.post(edit + "/access", data=data))
        self.assertEqual(self.activate(worker, WORKER, temporary).status_code, 303)
        self.assertEqual(self.sign_in(worker, WORKER, NEW_PASSWORD).status_code, 303)
        self.assertEqual(admin.post(edit + "/access", data=data).status_code, 409)
        self.assertEqual(worker.get("/cabinet/worker").status_code, 200)

    def test_temporary_password_cannot_be_used_concurrently(self):
        """Проверяет единственную активацию при двух одновременных запросах"""
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        edit = f"/cabinet/admin/staff/{self.user_id(WORKER)}"
        temporary = self.temporary_password(self.staff_access(admin, edit))
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [
                pool.submit(self.activate, self.app.test_client(), WORKER, temporary)
                for _ in range(2)
            ]
        self.assertEqual(sorted(job.result().status_code for job in requests), [303, 422])

    def test_staff_cannot_finish_login_after_admin_resets_password(self):
        """Проверяет сброс доступа между проверкой пароля и созданием сеанса"""
        admin = self.app.test_client()
        self.sign_in(admin, ADMIN)
        edit = f"/cabinet/admin/staff/{self.user_id(WORKER)}"
        values = self.form_values(admin, edit, "csrf_token", "access_version")
        started = Event()
        resume = Event()

        def verify(password, password_hash):
            """Проверяет пароль и ждет завершения сброса"""
            matched = password_matches(password, password_hash)
            started.set()
            self.assertTrue(resume.wait(10))
            return matched

        with patch("printshop.auth.password_matches", side_effect=verify), ThreadPoolExecutor() as pool:
            login = pool.submit(self.sign_in, self.app.test_client(), WORKER)
            try:
                self.assertTrue(started.wait(10))
                response = admin.post(edit + "/access", data={"action": "issue", **values})
                self.assertEqual(response.status_code, 200)
            finally:
                resume.set()
            self.assertEqual(login.result().status_code, 422)

    def test_password_change_confirms_current_password_for_every_role(self):
        """Проверяет новый пароль и отзыв всех сеансов трех ролей"""
        self.assertEqual(self.app.test_client().get("/password").location, "/login")
        for role in (CUSTOMER, WORKER, ADMIN):
            with self.subTest(role=role):
                client = self.app.test_client()
                other = self.app.test_client()
                self.sign_in(client, role)
                self.sign_in(other, role)
                fields = {"password": NEW_PASSWORD, "password_repeat": NEW_PASSWORD}
                self.assertEqual(client.post("/password", data=fields).status_code, 400)
                bad = self.submit(client, "/password", **fields, current_password="wrong")
                self.assertEqual(bad.status_code, 422)
                bad = self.submit(client, "/password", current_password=PASSWORD, password="x" * 11, password_repeat="x" * 11)
                self.assertEqual(bad.status_code, 422)
                changed = self.submit(client, "/password", **fields, current_password=PASSWORD)
                self.assertEqual((changed.status_code, changed.location), (303, "/login"))
                self.assertEqual(client.get(f"/cabinet/{role}").location, "/login")
                self.assertEqual(other.get(f"/cabinet/{role}").location, "/login")
                self.assertEqual(self.sign_in(client, role).status_code, 422)
                self.assertEqual(self.sign_in(client, role, NEW_PASSWORD).location, f"/cabinet/{role}")

    def test_password_limits_apply_across_clients_and_expire(self):
        """Проверяет общий лимит логина, адреса и освобождение по времени"""
        with patch("printshop.auth.PASSWORD_ATTEMPT_LIMIT", 2), patch("printshop.auth.PASSWORD_ADDRESS_LIMIT", 3):
            with patch("printshop.auth.time", return_value=2_000_000_000):
                for login in ("worker", "WORKER"):
                    response = self.activate(self.app.test_client(), login, "wrong")
                    self.assertEqual(response.status_code, 422)
                limited = self.activate(self.app.test_client(), WORKER, "wrong")
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(limited.headers["Retry-After"], "300")
                limited = self.activate(self.app.test_client(), "unrelated", "wrong")
                self.assertEqual(limited.status_code, 429)
            with patch("printshop.auth.time", return_value=2_000_000_301):
                response = self.activate(self.app.test_client(), WORKER, "wrong")
                self.assertEqual(response.status_code, 422)

    def test_successful_password_checks_release_login_attempts(self):
        """Проверяет освобождение квоты логина и сохранение квоты адреса"""
        with patch("printshop.auth.PASSWORD_ATTEMPT_LIMIT", 2), patch("printshop.auth.PASSWORD_ADDRESS_LIMIT", 4):
            self.assertEqual(self.sign_in(self.app.test_client(), WORKER, "wrong").status_code, 422)
            for _ in range(3):
                self.assertEqual(self.sign_in(self.app.test_client(), WORKER).status_code, 303)
            self.assertEqual(self.sign_in(self.app.test_client(), WORKER).status_code, 429)

    def test_repeated_init_preserves_accounts_and_sessions(self):
        """Проверяет сохранение учетной записи и сеанса после init-db"""
        with self.app.app_context(), open_session() as db, db.begin():
            db.add(User(id=42, login="legacy", password_hash=PASSWORD_HASH, role=CUSTOMER,
                        customer_category="student", study_group="3ПК1"))
            db.flush()
            db.add(LoginSession(
                token_hash=sha256(b"legacy-session").hexdigest(), user_id=42, expires_at=4_000_000_000,
            ))
        for _ in range(2):
            result = self.app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
        with self.app.app_context(), open_session() as db:
            user = db.get(User, 42)
            self.assertEqual((user.password_hash, user.study_group, user.access_state), (PASSWORD_HASH, "3ПК1", ACTIVE))
            self.assertEqual(user.access_version, 0)
        client = self.app.test_client()
        with client.session_transaction() as browser:
            browser["login_token"] = "legacy-session"
        self.assertEqual(client.get("/cabinet/customer").status_code, 200)
        self.assertEqual(self.sign_in(self.app.test_client(), "legacy").status_code, 303)
