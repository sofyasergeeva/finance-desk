# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для заказа печати документов и футболок с принтом

Python, Flask, Jinja, SQLAlchemy, PostgreSQL, HTML, CSS, JavaScript и Docker Compose

Готовы регистрация, вход для трех ролей, управление сотрудниками и тарифами, публичный прайс и оформление печати PDF

Заказчик загружает PDF, выбирает параметры каждого документа и видит расчет. Данные PostgreSQL сохраняются в томе `postgres`, PDF и ключ Flask в томе `instance`

Следующий этап включает очередь и обработку заказов сотрудниками

## Запуск в Docker

Docker Desktop и Compose 2.23.1 или новее. Команды для PowerShell из папки проекта

Первый запуск требует локального файла `.env` с двумя разными случайными паролями

```dotenv
POSTGRES_ADMIN_PASSWORD=<пароль администратора PostgreSQL>
PRINTSHOP_DB_PASSWORD=<пароль приложения>
```

Пароли задаются при создании тома `postgres`. Для смены пароля в существующей базе требуется обновить роль PostgreSQL и значение в `.env`

Подготовка базы и ключа Flask

```powershell
docker compose run --rm --build web python -m flask --app app init-db
```

Запуск приложения с Compose Watch

```powershell
docker compose up --build --watch
```

[Сайт](http://127.0.0.1:8000/) · [Вход](http://127.0.0.1:8000/login) · [Регистрация](http://127.0.0.1:8000/register)

Создание администратора

```powershell
docker compose exec web python -m flask --app app create-admin
```

Временный пароль сотрудника действует 24 часа. Установка личного пароля доступна по ссылке «Вход с временным паролем». Смена пароля находится в меню кабинета

Администратор редактирует цены в разделе «Тарифы». Публичный прайс обновляется при следующей загрузке страницы

Остановка с сохранением данных

```powershell
docker compose down
```

Запуск тестов при наличии локального каталога `tests`. Для прогона создается отдельная временная база PostgreSQL

```powershell
docker compose up -d --wait db
docker compose exec -T db createdb -U postgres --owner=printshop printshop_test
docker compose run --rm --build --no-deps -T --volume "$($PWD.Path)/tests:/tests:ro" web python -m unittest discover -s /tests -v
docker compose exec -T db dropdb -U postgres printshop_test
```
