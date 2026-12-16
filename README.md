# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для оформления и обработки заказов

Python, Flask, Jinja, SQLAlchemy, PostgreSQL, HTML, CSS, JavaScript и Docker Compose

Готовы кабинеты трех ролей, тарифы, заказ печати PDF, переписка и обработка до выдачи. Информация о курсовой работе доступна в меню «О проекте»

Данные PostgreSQL сохраняются в томе `postgres`, PDF и ключ Flask в томе `instance`

Код приложения, шаблоны, статика и миграции находятся в `printshop/`. Точка запуска Flask — `printshop.app`. Оформление и обработка заказов находятся в `printshop/orders/`

## Запуск в Docker

Docker Desktop и Compose 2.23.1 или новее. Команды для PowerShell из папки проекта

Первый запуск требует локального файла `.env` с двумя разными случайными паролями

```dotenv
POSTGRES_ADMIN_PASSWORD=<пароль администратора PostgreSQL>
PRINTSHOP_DB_PASSWORD=<пароль приложения>
```

Пароли задаются при создании тома `postgres`. Для смены пароля в существующей базе требуется обновить роль PostgreSQL и значение в `.env`

Подготовка базы и ключа Flask. После обновления проекта эта же команда применяет миграции PostgreSQL

```powershell
docker compose run --rm --build web python -m flask --app printshop.app init-db
```

Запуск приложения с Compose Watch

```powershell
docker compose up --build --watch
```

[Сайт](http://127.0.0.1:8000/) · [Вход](http://127.0.0.1:8000/login) · [Регистрация](http://127.0.0.1:8000/register)

Создание администратора

```powershell
docker compose exec web python -m flask --app printshop.app create-admin
```

Временный пароль сотрудника действует 24 часа. Установка личного пароля доступна по ссылке «Вход с временным паролем». Личные данные и смена пароля находятся в профиле

В кабинетах доступны активные заказы, история, поиск и фильтры по статусу и дате. В карточке видны этап, дальнейшие действия и переписка. В черновик можно загрузить несколько PDF и заменить отдельный файл

Ссылка «Заказать печать» сохраняет переход к черновику после входа и регистрации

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
