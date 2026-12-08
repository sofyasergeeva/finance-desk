"""Позиции прайса и работа с ценами"""

import re
from dataclasses import dataclass

from psycopg.errors import UndefinedTable
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError, ProgrammingError

from database import PRICE_RUBLE_DIGITS, Tariff, open_session

PER_SIDE = "за сторону"
PRICE_PATTERN = re.compile(rf"[0-9]{{1,{PRICE_RUBLE_DIGITS}}}(?:[.,][0-9]{{1,2}})?")
PRICE_INPUT_LENGTH = PRICE_RUBLE_DIGITS + 3


@dataclass(frozen=True)
class TariffSpec:
    """Описывает услугу и ее начальную цену в рублях"""

    code: str
    name: str
    initial_price: int | None
    unit: str = ""


PRINT_ROWS = tuple(
    (TariffSpec(f"a4_{code}", name, a4, PER_SIDE), TariffSpec(f"a3_{code}", name, a3, PER_SIDE))
    for code, name, a4, a3 in (
        ("bw", "Черно-белая печать", 4, 10),
        ("color", "Цветная печать", 25, 50),
        ("photo", "Печать на фотобумаге", 40, 80),
    )
)
PRINT_ADDONS = ("Дополнения к печати", (
    TariffSpec("bind_up_to_50", "Брошюровка до 50 листов", 100),
    TariffSpec("bind_over_50", "Брошюровка больше 50 листов", 150),
    TariffSpec("diploma", "Переплет диплома", 525),
))
MERCH = ("Мерч", (
    TariffSpec("tshirt", "Футболка с принтом", None, "за изделие"),
))
IN_PERSON = ("Только в типографии", (
    TariffSpec("scan_a4", "Сканирование документа A4", 4),
    TariffSpec("copy_a4", "Копирование A4", 4),
    TariffSpec("copy_a3", "Копирование A3", 10),
    TariffSpec("rebind", "Переброшюрование", 50),
    TariffSpec("diploma_rebind", "Расшивка и повторный переплет диплома", 300),
))
TARIFF_GROUPS = (
    ("Печать A4", tuple(a4 for a4, _ in PRINT_ROWS)),
    ("Печать A3", tuple(a3 for _, a3 in PRINT_ROWS)),
    PRINT_ADDONS, MERCH, IN_PERSON,
)
TARIFF_SPECS = {item.code: item for _, items in TARIFF_GROUPS for item in items}


def seed_tariffs(db):
    """Добавляет недостающие тарифы в текущей транзакции db"""
    rows = [
        {"code": item.code, "price_kopecks": item.initial_price * 100 if item.initial_price is not None else None}
        for item in TARIFF_SPECS.values()
    ]
    db.execute(insert(Tariff.__table__).values(rows).on_conflict_do_nothing())


def read_tariffs(db=None, *, lock=False):
    """Читает цены и при lock защищает их до конца транзакции"""
    if db is None:
        with open_session() as session:
            return read_tariffs(session)
    query = select(Tariff)
    if lock:
        query = query.order_by(Tariff.code).with_for_update(read=True)
    return {row.code: row for row in db.scalars(query)}


def public_price_list(prices=None):
    """Возвращает полный прайс для шапки из переданных цен или базы"""
    if prices is None:
        try:
            prices = read_tariffs()
        except OperationalError:
            return None
        except ProgrammingError as error:
            if not isinstance(error.orig, UndefinedTable):
                raise
            return None
    return prices if TARIFF_SPECS.keys() <= prices.keys() else None


def parse_price(value):
    """Переводит цену в рублях в копейки или возвращает None при ошибке"""
    value = value.strip()
    if not PRICE_PATTERN.fullmatch(value):
        return None
    rubles, _, fraction = value.replace(",", ".").partition(".")
    return int(rubles) * 100 + int(fraction.ljust(2, "0")) or None


def format_price(price_kopecks):
    """Возвращает цену в рублях для вывода в прайсе и форме"""
    if price_kopecks is None:
        return ""
    rubles, fraction = divmod(price_kopecks, 100)
    return f"{rubles},{fraction:02d}" if fraction else str(rubles)


def save_prices(changes):
    """Сохраняет цены по версиям и возвращает коды конфликтов

    При конфликте весь набор правок откатывается
    """
    conflicts = []
    with open_session() as db:
        for code, (price_kopecks, version) in sorted(changes.items()):
            result = db.execute(
                update(Tariff)
                .where(Tariff.code == code, Tariff.version == version)
                .values(price_kopecks=price_kopecks, version=Tariff.version + 1)
            )
            if result.rowcount != 1:
                conflicts.append(code)
        if not conflicts:
            db.commit()
    return conflicts
