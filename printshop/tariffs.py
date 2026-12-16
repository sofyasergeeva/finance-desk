"""Чтение и сохранение действующих тарифов"""

from psycopg.errors import UndefinedTable
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError, ProgrammingError

from .database import Tariff, open_session
from .price_list import TARIFF_SPECS


def seed_tariffs(db):
    """Добавляет недостающие тарифы в текущей транзакции db"""
    rows = [
        {"code": item.code, "price_kopecks": item.initial_price * 100}
        for item in TARIFF_SPECS.values()
    ]
    db.execute(insert(Tariff.__table__).values(rows).on_conflict_do_nothing())


def read_tariffs(db, *, lock=False):
    """Возвращает тарифы по кодам из db, при lock удерживает строки до конца транзакции"""
    query = select(Tariff).where(Tariff.code.in_(TARIFF_SPECS))
    if lock:
        query = query.order_by(Tariff.code).with_for_update(read=True)
    return {row.code: row for row in db.scalars(query)}


def public_price_list(prices=None):
    """Возвращает полный прайс из prices или базы, при отсутствии цен возвращает None"""
    if prices is None:
        try:
            with open_session() as db:
                prices = read_tariffs(db)
        except OperationalError:
            return None
        except ProgrammingError as error:
            if not isinstance(error.orig, UndefinedTable):
                raise
            return None
    return prices if TARIFF_SPECS.keys() <= prices.keys() else None


def save_prices(db, changes):
    """Записывает цены и версии changes в сессии db и возвращает коды конфликтов

    Вызывающий код завершает транзакцию только при отсутствии конфликтов
    """
    conflicts = []
    for code, (price_kopecks, version) in sorted(changes.items()):
        result = db.execute(
            update(Tariff)
            .where(Tariff.code == code, Tariff.version == version)
            .values(price_kopecks=price_kopecks, version=Tariff.version + 1)
        )
        if result.rowcount != 1:
            conflicts.append(code)
    return conflicts
