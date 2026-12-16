"""Подготовка отдельной схемы для каждого теста PostgreSQL"""

from uuid import uuid4

from sqlalchemy import create_engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from printshop.app import create_app


def test_database(case):
    """Создает схему и удаляет ее после завершения переданного теста"""
    app = create_app({"SECRET_KEY": "test-key"})
    app.extensions["database"].dispose()
    url = make_url(app.config["DATABASE_URL"]).set(database="printshop_test")
    engine = create_engine(url)
    case.addCleanup(engine.dispose)
    schema = f"test_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))

    def drop_schema():
        """Удаляет таблицы и схему теста"""
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))

    case.addCleanup(drop_schema)
    options = f"{url.query.get('options', '')} -csearch_path={schema}".strip()
    return url.update_query_dict({"options": options})
