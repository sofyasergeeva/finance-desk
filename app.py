from flask import Flask, render_template

app = Flask(__name__)


@app.get("/")
def index():
    """Возвращает HTML главной страницы"""
    return render_template("index.html")


@app.errorhandler(404)
def not_found(_error):
    """Возвращает страницу ошибки со статусом 404

    _error: исключение от Flask
    """
    return render_template("404.html"), 404
