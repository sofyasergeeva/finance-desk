"""Действующие позиции прайса и правила записи цен"""

import re
from dataclasses import dataclass

PRICE_RUBLE_DIGITS = 9
PRICE_INPUT_LENGTH = PRICE_RUBLE_DIGITS + 3
PRICE_PATTERN = re.compile(rf"[0-9]{{1,{PRICE_RUBLE_DIGITS}}}(?:[.,][0-9]{{1,2}})?")
PER_SIDE = "за сторону"


@dataclass(frozen=True)
class TariffSpec:
    """Описывает позицию прайса

    code задает ключ тарифа, name название услуги
    initial_price задает начальную цену в рублях, unit единицу расчета
    """

    code: str
    name: str
    initial_price: int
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
    PRINT_ADDONS, IN_PERSON,
)
TARIFF_SPECS = {item.code: item for _, items in TARIFF_GROUPS for item in items}


def parse_price(value):
    """Переводит строку value из рублей в копейки или возвращает None при ошибке"""
    value = value.strip()
    if not PRICE_PATTERN.fullmatch(value):
        return None
    rubles, _, fraction = value.replace(",", ".").partition(".")
    return int(rubles) * 100 + int(fraction.ljust(2, "0")) or None


def format_price(price_kopecks):
    """Возвращает price_kopecks в рублях для прайса или пустую строку для None"""
    if price_kopecks is None:
        return ""
    rubles, fraction = divmod(price_kopecks, 100)
    return f"{rubles},{fraction:02d}" if fraction else str(rubles)
