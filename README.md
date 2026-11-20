# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для заказа печати документов и футболок с принтом

Стек проекта включает Python, Flask, Jinja, SQLAlchemy, SQLite, HTML, CSS, JavaScript и Docker Compose

Готовы главная страница, регистрация заказчиков, вход и выход, кабинеты заказчика, сотрудника и администратора

Следующий этап включает создание учетных записей сотрудников из кабинета администратора

## Запуск в Docker

Docker Desktop и Compose 2.22.0 или новее. Команды для PowerShell из папки проекта

Подготовка базы и ключа Flask при первом запуске или после добавления таблиц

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

Остановка с сохранением данных

```powershell
docker compose down
```

Запуск локальных тестов из папки `tests`

```powershell
docker compose build web
docker run --rm --mount "type=bind,source=$($PWD.Path)\tests,target=/tests,readonly" tipografiya-web python -m unittest discover -s /tests -v
```
