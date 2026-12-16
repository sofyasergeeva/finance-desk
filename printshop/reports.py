"""Отчеты администратора по заказам и бумаге"""

from collections import Counter, defaultdict
from datetime import date, datetime, time
from io import BytesIO

from flask import Blueprint, abort, render_template, request, send_file
from sqlalchemy import and_, func, or_, select
from xlsxwriter import Workbook

from .auth import require_role
from .database import ADMIN, PRINT_KIND, Order, OrderEvent, open_session
from .orders.views import LOCAL_TIME
from .price_list import TARIFF_SPECS

reports = Blueprint("reports", __name__, url_prefix="/cabinet/admin/reports")
REPORT_VIEWS = {"orders": "Заказы", "paper": "Печать и бумага"}
REPORT_MONEY = "Оплата, ₽"
PAPER_LABELS = {f"{size}_{mode}": (size.upper(), "Фотобумага" if mode == "photo" else "Обычная бумага")
                for size in ("a4", "a3") for mode in ("bw", "color", "photo")}


def report_period(first, last):
    """Возвращает границы периода в секундах по строкам first и last"""
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    if start > end or start.isoformat() != first or end.isoformat() != last:
        raise ValueError
    return (int(datetime.combine(start, time.min, LOCAL_TIME).timestamp()),
            int(datetime.combine(end, time.min, LOCAL_TIME).timestamp()) + 86_400)


def report_orders(db, start, end):
    """Возвращает сводку и данные по группам из db за период от start до end"""
    submitted = and_(Order.submitted_at >= start, Order.submitted_at < end)
    events = (
        select(OrderEvent.order_id,
               func.bool_or(OrderEvent.action == "issue").label("issued"),
               func.bool_or(OrderEvent.action == "cancel").label("cancelled"))
        .where(OrderEvent.occurred_at >= start, OrderEvent.occurred_at < end,
               OrderEvent.action.in_(("issue", "cancel")))
        .group_by(OrderEvent.order_id).subquery()
    )
    rows = db.execute(select(Order.study_group, submitted, events.c.issued, events.c.cancelled,
                             Order.price["total"].as_string())
                      .outerjoin(events, events.c.order_id == Order.id)
                      .where(Order.kind == PRINT_KIND, Order.status != "draft",
                             or_(submitted, events.c.order_id.is_not(None)))
                      .execution_options(yield_per=256))
    groups = defaultdict(Counter)
    missing_totals = 0
    for group, created, issued, cancelled, total in rows:
        counts = groups[group]
        counts["submitted"] += int(created)
        counts["issued"] += int(bool(issued))
        counts["cancelled"] += int(bool(cancelled))
        if issued:
            if total is not None and total.isascii() and total.isdecimal() and len(total) <= 19:
                counts["paid"] += int(total)
            else:
                missing_totals += 1
    overall = sum(groups.values(), Counter())
    keys = ("submitted", "issued", "cancelled", "paid")
    headers = ("Оформлено", "Выдано", "Отменено", REPORT_MONEY)
    tables = [
        ("Сводка", headers, [tuple(overall[key] for key in keys)]),
        ("Учебные группы", ("Группа", *headers), [
            (group or "Без группы", *(counts[key] for key in keys))
            for group, counts in sorted(groups.items(), key=lambda item: (item[0] is None, item[0] or ""))
        ]),
    ]
    return tables, ([f"Выдано заказов без сохраненной суммы: {missing_totals}"] if missing_totals else [])


def paper_documents(quote):
    """Возвращает бумагу, листы и тарифные позиции из quote или None при неполном расчете"""
    documents = quote.get("documents") if isinstance(quote, dict) else None
    if not isinstance(documents, list) or not documents:
        return None
    result = []
    for item in documents:
        lines = item.get("lines") if isinstance(item, dict) else None
        if not isinstance(lines, list) or not lines:
            return None
        if any(not isinstance(line, dict) or not isinstance(line.get("code"), str)
               or type(line.get("quantity")) is not int or line["quantity"] <= 0 for line in lines):
            return None
        paper = PAPER_LABELS.get(lines[0]["code"])
        sheets = item.get("sheets")
        if paper is None or type(sheets) is not int or not 1 <= sheets <= lines[0]["quantity"]:
            return None
        result.append((paper, sheets, lines))
    return result


def report_paper(db, start, end):
    """Возвращает объем выдачи за период start и end и текущую потребность из db"""
    issued = select(OrderEvent.id).where(OrderEvent.order_id == Order.id, OrderEvent.action == "issue",
                                         OrderEvent.occurred_at >= start, OrderEvent.occurred_at < end).exists()
    pending = and_(Order.started_at.is_(None), Order.status.in_(("in_progress", "waiting")))
    rows = db.execute(select(Order.price, issued).where(Order.kind == PRINT_KIND, or_(issued, pending))
                      .execution_options(yield_per=256))
    sides, sheets, demand, services = Counter(), Counter(), Counter(), Counter()
    incomplete = Counter()
    for quote, historical in rows:
        documents = paper_documents(quote)
        if documents is None:
            incomplete[historical] += 1
            continue
        for paper, sheet_count, lines in documents:
            if historical:
                sheets[paper] += sheet_count
                sides[paper] += lines[0]["quantity"]
                for line in lines:
                    services[line["code"]] += line["quantity"]
            else:
                demand[paper] += sheet_count
    tables = [
        ("Объем печати по выданным заказам", ("Формат", "Бумага", "Сторон", "Листов"),
         [(*paper, sides[paper], sheets[paper]) for paper in sorted(sheets)]),
        ("Услуги по выданным заказам", ("Услуга", "Количество", "Единица"), [
            (TARIFF_SPECS[code].name, count, "сторона" if code in PAPER_LABELS else "экземпляр")
            for code, count in sorted(services.items()) if code in TARIFF_SPECS
        ]),
        ("Текущая потребность в бумаге", ("Формат", "Бумага", "Листов"),
         [(*paper, demand[paper]) for paper in sorted(demand)]),
    ]
    notes = [f"Выдано заказов без полного расчета печати: {incomplete[True]}"] if incomplete[True] else []
    if incomplete[False]:
        notes.append(f"Принято заказов без полного расчета бумаги: {incomplete[False]}")
    return tables, notes


def report_xlsx(tables, notes, period, view):
    """Возвращает файл XLSX для таблиц tables, примечаний notes, периода period и вида view"""
    buffer = BytesIO()
    with Workbook(buffer, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}) as book:
        heading = book.add_format({"bold": True, "bg_color": "#DCECF8"})
        money = book.add_format({"num_format": "#,##0.00"})
        info = book.add_worksheet("Период")
        info.set_column(0, 0, 88)
        info.write(0, 0, REPORT_VIEWS[view], heading)
        info.write(1, 0, period)
        for row, note in enumerate(notes, start=2):
            info.write(row, 0, note)
        for number, (title, headers, rows) in enumerate(tables, start=1):
            sheet = book.add_worksheet(title[:31])
            if number == 1:
                sheet.activate()
            sheet.write(0, 0, title, heading)
            sheet.write_row(2, 0, headers, heading)
            sheet.freeze_panes(3, 0)
            for column, header in enumerate(headers):
                width = max((len(str(row[column])) for row in rows), default=0)
                sheet.set_column(column, column, max(14, len(header) + 2, width + 2))
            for line, row in enumerate(rows, start=3):
                for column, value in enumerate(row):
                    if headers[column] == REPORT_MONEY:
                        sheet.write_number(line, column, value / 100, money)
                    else:
                        sheet.write(line, column, value)
    buffer.seek(0)
    return buffer


@reports.get("")
@require_role(ADMIN)
def index():
    """Возвращает экран отчетов, печатную версию или файл XLSX"""
    view, output = request.args.get("view", "orders"), request.args.get("output")
    if view not in REPORT_VIEWS or output not in (None, "print", "xlsx"):
        abort(404)
    today = datetime.now(LOCAL_TIME).date()
    first = request.args.get("from_date", today.replace(day=1).isoformat())
    last = request.args.get("to_date", today.isoformat())
    try:
        start, end = report_period(first, last)
    except ValueError:
        return render_template("reports.html", view=view, views=REPORT_VIEWS, first=first, last=last,
                               error="Укажите корректные даты. Начало периода должно быть не позже окончания"), 400
    with open_session() as db:
        tables, notes = (report_orders if view == "orders" else report_paper)(db, start, end)
    period = f"{date.fromisoformat(first):%d.%m.%Y} – {date.fromisoformat(last):%d.%m.%Y}"
    notes.insert(0, "Оформление, выдача и отмена учитываются по дате каждого события. Оплата учитывается при выдаче."
                 if view == "orders" else "Объем печати рассчитан по выданным заказам за период. Потребность показана на текущий момент по принятым заказам до начала изготовления, включая ожидающие уточнения.")
    if output == "xlsx":
        return send_file(report_xlsx(tables, notes, period, view), as_attachment=True,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         download_name=f"printshop-{view}-{first}-{last}.xlsx", max_age=0)
    return render_template("reports.html", view=view, views=REPORT_VIEWS, first=first, last=last,
                           period=period, tables=tables, notes=notes, printing=output == "print", money=REPORT_MONEY)
