"""Параметры печати и расчет стоимости по действующим тарифам"""

import re
from hashlib import sha256
from json import dumps

from ..price_list import TARIFF_SPECS

MAX_COPIES = 50
PAGE_RANGE_LENGTH = 300
PAGE_RANGE = re.compile(r"([0-9]{1,3})(?:\s*[-–—]\s*([0-9]{1,3}))?")
PRINT_OPTIONS = {
    "format": ("Формат", {"a4": "A4", "a3": "A3"}),
    "mode": ("Бумага и цвет", {
        "bw": "Обычная · ч/б", "color": "Обычная · цветная", "photo": "Фотобумага",
    }),
    "sides": ("Стороны печати", {"one": "С одной стороны", "both": "С двух сторон"}),
    "finishing": ("Дополнение", {
        "none": "Без дополнения", "bind": "Брошюровка", "diploma": "Переплет диплома",
    }),
}
DEFAULT_SETTINGS = {"format": "a4", "mode": "bw", "sides": "one", "finishing": "none", "copies": 1}


def parse_pages(value, page_count):
    """Возвращает компактную запись и число страниц из value для PDF из page_count страниц"""
    if not value:
        return "", page_count
    pages = set()
    for part in value.split(","):
        match = PAGE_RANGE.fullmatch(part.strip())
        if match is None:
            raise ValueError("Укажите страницы через запятую, например 1–3, 5")
        start = int(match[1])
        end = int(match[2] or match[1])
        if not 1 <= start <= end <= page_count:
            raise ValueError(f"Укажите страницы от 1 до {page_count} по возрастанию внутри диапазона")
        pages.update(range(start, end + 1))

    ordered = sorted(pages)
    ranges = []
    start = end = ordered[0]
    for page in ordered[1:]:
        if page > end + 1:
            ranges.append(str(start) if start == end else f"{start}-{end}")
            start = page
        end = page
    ranges.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(ranges), len(pages)


def price_line(code, quantity, tariffs):
    """Возвращает строку расчета для количества quantity по тарифу code из tariffs"""
    tariff = tariffs.get(code)
    if tariff is None or tariff.price_kopecks is None:
        raise ValueError("Цена выбранной услуги временно недоступна")
    return {
        "code": code, "label": TARIFF_SPECS[code].name, "version": tariff.version,
        "rate": tariff.price_kopecks, "quantity": quantity, "total": tariff.price_kopecks * quantity,
    }


def calculate_document(document, fields, tariffs):
    """Возвращает расчет PDF document по полям fields и тарифам tariffs или ошибки полей"""
    errors = {}
    for field, (_, options) in PRINT_OPTIONS.items():
        if fields.get(field) not in options:
            errors[field] = "Выберите вариант из списка"
    copies_text = str(fields.get("copies", ""))
    copies = int(copies_text) if re.fullmatch(r"[0-9]{1,2}", copies_text) else 0
    if not 1 <= copies <= MAX_COPIES:
        errors["copies"] = f"Введите количество от 1 до {MAX_COPIES}"
    if fields.get("mode") == "photo" and fields.get("sides") == "both":
        errors["sides"] = "Для фотобумаги в онлайн-заказе доступна печать с одной стороны"

    try:
        value = fields.get("pages", "").strip()
        if len(value) > PAGE_RANGE_LENGTH:
            raise ValueError("Сократите запись диапазона страниц")
        selection, pages = parse_pages(value, document.pages)
    except ValueError as error:
        errors["pages"] = str(error)
    if errors:
        return None, errors

    sheets = (pages + 1) // 2 if fields["sides"] == "both" else pages
    finishing = fields["finishing"]
    if finishing == "bind":
        if sheets == 50:
            return None, {"finishing": "Для брошюровки ровно 50 листов уточните условия в типографии"}
        finishing = "bind_up_to_50" if sheets < 50 else "bind_over_50"
    try:
        lines = [price_line(f"{fields['format']}_{fields['mode']}", pages * copies, tariffs)]
        if finishing != "none":
            lines.append(price_line(finishing, copies, tariffs))
    except ValueError as error:
        return None, {"order": str(error)}

    return {
        "id": document.id, "name": document.name, "selection": selection, "pages": pages,
        "copies": copies, "sheets": sheets * copies, "lines": lines, "total": sum(line["total"] for line in lines),
    }, {}


def calculate_print(documents, fields, tariffs):
    """Возвращает расчет для documents по настройкам fields и тарифам tariffs, а также ошибки по PDF"""
    breakdown, errors = [], {}
    for document in documents:
        item, problems = calculate_document(document, fields[document.id], tariffs)
        if problems:
            errors[document.id] = problems
        else:
            breakdown.append(item)
    return {
        "documents": breakdown, "total": sum(item["total"] for item in breakdown) if not errors else None,
        "sheets": sum(item["sheets"] for item in breakdown),
        "sides": sum(item["pages"] * item["copies"] for item in breakdown),
    }, errors


def quote_key(quote):
    """Возвращает хеш расчета quote для проверки цены перед оформлением"""
    return sha256(dumps(quote, sort_keys=True).encode()).hexdigest()
