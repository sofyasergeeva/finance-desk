"""Проверки учетных записей, настройки Flask и команд"""

import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import select
from werkzeug.security import check_password_hash

from printshop.accounts import validate_credentials
from printshop.app import create_app
from database_support import test_database
from printshop.database import User, open_session

PASSWORD = " учебный пароль с пробелами "


class CredentialTests(unittest.TestCase):
    """Проверяет правила логина и пароля без базы данных"""

    def test_password_length_limits(self):
        """Проверяет допустимые границы длины пароля"""
        for size in (12, 128):
            with self.subTest(size=size):
                self.assertEqual(validate_credentials("login", "x" * size), {})
        for size in (11, 129):
            with self.subTest(size=size):
                errors = validate_credentials("login", "x" * size)
                self.assertIn("password", errors)


class AccountTests(unittest.TestCase):
    """Проверяет регистрацию и создание администратора в отдельной базе"""

    def setUp(self):
        """Создает приложение, таблицу и тестовый HTTP-клиент"""
        directory = self.enterContext(TemporaryDirectory())
        self.config = {
            "TESTING": True,
            "SECRET_KEY": "test-key",
            "DATABASE_URL": test_database(self),
        }
        self.app = create_app(self.config, instance_path=directory)
        self.addCleanup(self.app.extensions["database"].dispose)
        self.runner = self.app.test_cli_runner()
        result = self.runner.invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.client = self.app.test_client()

    def register(self, client=None, **fields):
        """Отправляет форму регистрации и возвращает HTTP-ответ

        client: Клиент для отправки формы
        **fields: Поля для замены перед отправкой
        """
        client = client or self.client
        form = client.get("/register").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', form).group(1)
        data = {
            "login": "student",
            "name": "Тестовый заказчик",
            "customer_category": "student",
            "study_group": "  ис-21   а ",
            "password": PASSWORD,
            "password_repeat": PASSWORD,
            "csrf_token": token,
        }
        data.update(fields)
        return client.post("/register", data=data)

    def find_user(self, login):
        """Возвращает учетную запись из тестовой базы или None

        login: Нормализованный логин
        """
        with self.app.app_context(), open_session() as db:
            return db.scalar(select(User).where(User.login == login))

    def test_registration_saves_customer_after_restart(self):
        """Проверяет сохранение заказчика, группы и хеша после перезапуска"""
        response = self.register(
            login=" STUDENT ", role="admin", category_details="Лишний текст"
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/register")
        page = self.client.get(response.location).get_data(as_text=True)
        self.assertIn("Учетная запись создана", page)
        self.assertNotIn('id="registration-form"', page)
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("user_id", browser_session)

        restarted = create_app(self.config)
        self.addCleanup(restarted.extensions["database"].dispose)
        with restarted.app_context(), open_session() as db:
            user = db.scalar(select(User).where(User.login == "student"))
            self.assertEqual(user.role, "customer")
            self.assertEqual(user.name, "Тестовый заказчик")
            self.assertEqual(user.customer_category, "student")
            self.assertEqual(user.study_group, "ИС-21 А")
            self.assertIsNone(user.category_details)
            self.assertTrue(check_password_hash(user.password_hash, PASSWORD))
            self.assertFalse(
                check_password_hash(user.password_hash, PASSWORD.strip())
            )

    def test_category_keeps_only_relevant_details(self):
        """Проверяет поля при регистрации остальных категорий заказчиков"""
        for category in ("teacher", "staff", "other"):
            with self.subTest(category=category):
                response = self.register(
                    login=category,
                    customer_category=category,
                    category_details="  Посетитель  ",
                )
                self.assertEqual(response.status_code, 303)
                self.client.get(response.location)
                user = self.find_user(category)
                self.assertEqual(user.role, "customer")
                self.assertIsNone(user.study_group)
                expected = "Посетитель" if category == "other" else None
                self.assertEqual(user.category_details, expected)

    def test_registration_rejects_invalid_fields(self):
        """Проверяет обязательные поля, допустимые значения и повтор пароля"""
        for fields, expected in (
            ({"name": "   "}, "Введите имя"),
            ({"login": "студент"}, "Введите логин"),
            ({"customer_category": "admin"}, "Выберите категорию"),
            ({"study_group": "   "}, "Укажите учебную группу"),
            ({"study_group": "А" * 33}, "Введите не более 32 символов"),
            ({"password": "short"}, "Введите от 12 до 128 символов"),
            ({"password": "x" * 129}, "Введите от 12 до 128 символов"),
            ({"password_repeat": "другой пароль"}, "Пароли не совпадают"),
            (
                {"customer_category": "other", "category_details": "а" * 121},
                "Введите не более 120 символов",
            ),
        ):
            with self.subTest(fields=tuple(fields)):
                response = self.register(**fields)
                self.assertEqual(response.status_code, 422)
                page = response.get_data(as_text=True)
                self.assertIn(expected, page)
                self.assertNotIn(PASSWORD, page)
        self.assertIsNone(self.find_user("student"))

    def test_registration_preserves_fields_after_error(self):
        """Проверяет сохранение полей и очистку паролей после ошибки"""
        wrong_repeat = "другой пароль для повтора"
        response = self.register(
            login="Desk.Admin",
            study_group="3пк1",
            password_repeat=wrong_repeat,
        )
        self.assertEqual(response.status_code, 422)
        page = response.get_data(as_text=True)
        self.assertIn('value="Desk.Admin"', page)
        self.assertIn('value="student" selected', page)
        self.assertIn('value="3пк1"', page)
        self.assertNotIn(PASSWORD, page)
        self.assertNotIn(wrong_repeat, page)

    def test_concurrent_registration_rejects_duplicate_login(self):
        """Проверяет уникальность логина при двух одновременных запросах"""
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [
                pool.submit(self.register, self.app.test_client(), login=login)
                for login in ("Same.Login", " same.login ")
            ]
            responses = [future.result() for future in responses]
        self.assertEqual(sorted(r.status_code for r in responses), [303, 422])
        rejected = next(r for r in responses if r.status_code == 422)
        self.assertIn("Этот логин недоступен", rejected.get_data(as_text=True))
        self.assertIsNotNone(self.find_user("same.login"))

    def test_csrf_requires_token_from_current_session(self):
        """Проверяет отклонение отсутствующего, чужого и неверного токена"""
        response = self.client.post("/register", data={"login": "student"})
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn("Не удалось подтвердить отправку формы", page)
        self.client.get("/register")
        with self.client.session_transaction() as browser_session:
            token = browser_session["registration_token"]

        for submitted in (token, "неверный токен"):
            client = self.app.test_client()
            response = self.register(client, csrf_token=submitted)
            self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.find_user("student"))

    def test_cli_creates_admin_and_preserves_existing_account(self):
        """Проверяет пароль команды, роль и защиту от повторного логина"""
        args = ["create-admin", "--login", " Desk.Admin "]
        attempts = ((PASSWORD, 0), ("Другой пароль для проверки", 1))
        for password, expected in attempts:
            console_input = f"{password}\n{password}\n"
            result = self.runner.invoke(args=args, input=console_input)
            self.assertEqual(result.exit_code, expected, result.output)
            self.assertNotIn(password, result.output)

        user = self.find_user("desk.admin")
        self.assertEqual(user.role, "admin")
        self.assertIsNone(user.customer_category)
        self.assertTrue(check_password_hash(user.password_hash, PASSWORD))
        result = self.register(login="desk.admin")
        self.assertEqual(result.status_code, 422)
        self.assertIn("Этот логин недоступен", result.get_data(as_text=True))
        result = self.runner.invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIsNotNone(self.find_user("desk.admin"))

    def test_cli_reprompts_invalid_password(self):
        """Проверяет повторный скрытый ввод после ошибок пароля"""
        short = "short"
        long = "x" * 129
        different = "different password"
        entries = (short, long, PASSWORD, different, PASSWORD, PASSWORD, "")
        result = self.runner.invoke(
            args=["create-admin", "--login", "desk.admin"],
            input="\n".join(entries),
        )
        self.assertEqual(result.exit_code, 0, result.output)
        output = result.output
        self.assertIn("Символы пароля не отображаются", output)
        self.assertEqual(output.count("Введите от 12 до 128 символов"), 2)
        self.assertEqual(output.count("Повторите пароль"), 2)
        self.assertIn("Пароли не совпадают. Введите пароль заново", output)
        for password in (short, long, different, PASSWORD):
            self.assertNotIn(password, result.output)
        self.assertTrue(
            check_password_hash(
                self.find_user("desk.admin").password_hash, PASSWORD
            )
        )

    def test_registration_without_secret_key(self):
        """Проверяет отказ регистрации при отсутствии секретного ключа"""
        self.app.config["SECRET_KEY"] = None
        self.assertEqual(self.client.get("/register").status_code, 503)

    def test_local_setup_restores_registration_after_restart(self):
        """Проверяет запуск с локальным ключом и приоритет окружения"""
        directory = self.enterContext(TemporaryDirectory())
        config = {"TESTING": True, "DATABASE_URL": test_database(self)}
        with patch.dict("os.environ", {"FLASK_SECRET_KEY": ""}):
            app = create_app(config, instance_path=directory)
            self.addCleanup(app.extensions["database"].dispose)
            response = app.test_client().get("/register")
            self.assertEqual(response.status_code, 503)
            result = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)

            restarted = create_app(config, instance_path=directory)
            self.addCleanup(restarted.extensions["database"].dispose)
            key_file = Path(directory) / "secret_key"
            key = key_file.read_text(encoding="ascii").strip()
            self.assertRegex(key, r"^[0-9a-f]{64}$")
            self.assertEqual(restarted.secret_key, key)
            response = self.register(restarted.test_client())
            self.assertEqual(response.status_code, 303)
            result = restarted.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(key_file.read_text(encoding="ascii").strip(), key)

        env_key = "198305734028551984282069871472713"
        with patch.dict("os.environ", {"FLASK_SECRET_KEY": env_key}):
            configured = create_app(config, instance_path=directory)
            self.addCleanup(configured.extensions["database"].dispose)
            self.assertEqual(configured.secret_key, env_key)
            response = configured.test_client().get("/register")
            self.assertEqual(response.status_code, 200)
