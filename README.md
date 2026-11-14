# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для заказа печати документов и футболок с собственным дизайном

Готовы главная страница, регистрация заказчиков и создание администратора через консоль

Следующий этап включает вход, проверку прав и личные кабинеты заказчика, работника и администратора

## Технологии

Сейчас используются Python, Flask, Jinja, SQLite, SQLAlchemy, HTML, CSS и JavaScript

Для конструктора футболок планируется Konva

[Лицензия шрифта Manrope](static/fonts/OFL.txt) · [Лицензия иконок Lucide](static/images/LUCIDE-LICENSE.txt)

## Запуск в Docker

Запустите Docker Desktop и выполните команды в PowerShell из папки проекта. Нужен Docker Compose 2.22.0 или новее

Для нового тома создайте таблицы SQLite и ключ Flask

```powershell
docker compose run --rm --build web python -m flask --app app init-db
```

Запустите приложение с Compose Watch

```powershell
docker compose up --build --watch
```

[Открыть сайт](http://127.0.0.1:8000/) · [Регистрация](http://127.0.0.1:8000/register)

Compose пересобирает образ при изменении кода, шаблонов, статики и зависимостей. Чтобы увидеть изменения, обновите страницу

Для создания администратора выполните команду в другом окне PowerShell. Логин и пароль вводятся по запросу, пароль скрыт

```powershell
docker compose exec web python -m flask --app app create-admin
```

Для остановки нажмите `Ctrl+C` или выполните `docker compose down`. База и ключ Flask хранятся в именованном томе `instance`. Команда `docker compose down -v` удаляет том вместе с данными

## Локальные тесты в Docker

Для запуска нужен собранный образ `tipografiya-web`. При необходимости соберите его командой `docker compose build web`

```powershell
docker run --rm --mount "type=bind,source=$($PWD.Path)\tests,target=/tests,readonly" tipografiya-web python -m unittest discover -s /tests -v
```

Тесты берутся из локального каталога `tests` и используют временную базу SQLite в одноразовом контейнере
