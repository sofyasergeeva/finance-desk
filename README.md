# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для заказа печати документов и футболок с принтом

Python, Flask, Jinja, SQLAlchemy, SQLite, HTML, CSS, JavaScript и Docker Compose

Готовы регистрация, вход для трех ролей, управление сотрудниками и тарифами, публичный прайс и оформление печати PDF

Заказчик загружает PDF, выбирает параметры каждого документа и видит расчет. Черновики, заказы и документы сохраняются в томе `instance`

Следующий этап включает очередь и обработку заказов сотрудниками

## Запуск в Docker

Docker Desktop и Compose 2.22.0 или новее. Команды для PowerShell из папки проекта

Подготовка базы при первом запуске и после обновления схемы. Учетные записи, цены и оформленные заказы сохраняются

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

Запуск тестов при наличии локальной папки `tests`

```powershell
docker compose build web
docker run --rm --mount "type=bind,source=$($PWD.Path)\tests,target=/tests,readonly" tipografiya-web python -m unittest discover -s /tests -v
```
