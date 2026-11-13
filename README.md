# ОКЭИ ПЕЧАТЬ

Сайт типографии ОКЭИ для заказа печати документов и футболок с собственным дизайном

Готовы главная страница, регистрация заказчиков и создание администратора через консоль

Следующий этап включает вход, проверку прав и личные кабинеты заказчика, работника и администратора

## Технологии

Сейчас используются Python, Flask, Jinja, SQLite, SQLAlchemy, HTML, CSS и JavaScript

Для конструктора футболок планируется Konva

[Лицензия шрифта Manrope](static/fonts/OFL.txt) · [Лицензия иконок Lucide](static/images/LUCIDE-LICENSE.txt)

## Запуск в Windows

Нужен Python 3.11 или новее. Выполните команды в PowerShell из папки проекта

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m flask --app app init-db
.\.venv\Scripts\python.exe -m flask --app app run
```

`init-db` готовит локальную базу и ключ Flask в каталоге `instance`. Для повторного запуска достаточно команды `run`

[Открыть сайт](http://127.0.0.1:5000/) · [Регистрация](http://127.0.0.1:5000/register)

После `init-db` можно создать администратора. Команда запросит логин и пароль

```powershell
.\.venv\Scripts\python.exe -m flask --app app create-admin
```
