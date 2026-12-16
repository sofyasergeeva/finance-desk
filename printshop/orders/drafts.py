"""Оформление заказов на печать и доступ к документам"""

from contextlib import ExitStack
from json import loads
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from time import time

import click
from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for
from flask.cli import with_appcontext
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from ..auth import AUTH_CSRF_KEY, csrf_token, lock_account, require_role, valid_csrf_token
from ..database import CUSTOMER, PRINT_KIND, Order, OrderDocument, OrderEvent, open_session, print_draft_id
from ..tariffs import public_price_list, read_tariffs
from .pdf import (
    MAX_DOCUMENTS, MAX_FILE_PAGES, MAX_FILE_SIZE, MAX_ORDER_PAGES, MAX_ORDER_SIZE, MAX_STORAGE_SIZE,
    MIB, InvalidPdf, copy_pdf, document_path, file_is_available, file_version, remove_file, send_pdf, stage_pdf,
    sync_upload_directory, upload_directory,
)
from .pricing import (
    DEFAULT_SETTINGS, MAX_COPIES, PAGE_RANGE_LENGTH, PRINT_OPTIONS, calculate_print, quote_key,
)
from .views import document_prices, render_saved_order
from .workflow import TERMINAL

printing = Blueprint("printing", __name__, url_prefix="/cabinet/customer/print")
UPLOAD_LOCK = 1
STEPS = (("documents", "Документы"), ("parameters", "Параметры"), ("review", "Проверка"))


def owned_print_orders():
    """Возвращает запрос заказов на печать текущего заказчика"""
    return select(Order).where(Order.customer_id == g.user.id, Order.kind == PRINT_KIND)


def find_order(db, order_id, *, lock=False):
    """Возвращает из db заказ order_id текущего заказчика, при lock блокирует строку"""
    if not 1 <= order_id <= 2**63 - 1:
        abort(404)
    query = owned_print_orders().where(Order.id == order_id)
    if lock:
        order = db.scalar(query.with_for_update())
    else:
        order = db.scalars(query.options(joinedload(Order.documents))).unique().one_or_none()
    if order is None:
        abort(404)
    return order


def find_document(order, document_id):
    """Возвращает документ document_id из заказа order или отвечает 404"""
    for document in order.documents:
        if document.id == document_id:
            return document
    abort(404)


def lock_uploads(db):
    """Блокирует в db проверку общего лимита, запись и очистку PDF до конца транзакции"""
    db.execute(select(func.pg_advisory_xact_lock(UPLOAD_LOCK)))


def check_draft(order):
    """Сверяет состояние и версию order с формой, при конфликте отвечает 409"""
    if order.status != "draft" or order.version != request.form.get("version", type=int):
        abort(409)


def document_fields(order, *, original=False):
    """Возвращает настройки документов заказа order, при original добавляет версию файла"""
    return {
        doc.id: {
            **(doc.settings or DEFAULT_SETTINGS), "pages": doc.page_range,
            **({"file_version": file_version(doc.file_key)} if original else {}),
        }
        for doc in order.documents
    }


def apply_submitted_fields(order, fields, selected, stale):
    """Переносит правки документов order в fields и возвращает признак замены PDF

    selected задает документ из видимой формы, stale указывает на устаревшие данные
    """
    try:
        saved = loads(request.form.get("document_settings", "{}"))
        original = loads(request.form.get("original_settings", "{}")) if stale else {}
    except (ValueError, RecursionError):
        abort(400)
    if not isinstance(saved, dict) or not isinstance(original, dict):
        abort(400)
    replaced = False
    for document in order.documents:
        values = fields[document.id]
        received = saved.get(str(document.id), {})
        earlier = original.get(str(document.id), {})
        if not isinstance(received, dict) or not isinstance(earlier, dict):
            abort(400)
        if stale and earlier.get("file_version") != file_version(document.file_key):
            replaced = replaced or "file_version" in earlier
            continue
        for key in values:
            value = received.get(key, values[key])
            if document.id == selected:
                value = request.form.get(key, value)
            limit = PAGE_RANGE_LENGTH if key == "pages" else 20
            if not (isinstance(value, str) or (key == "copies" and type(value) is int)) or len(str(value)) > limit:
                abort(400)
            if isinstance(value, str) and "\0" in value:
                abort(400)
            if key in PRINT_OPTIONS and value not in PRINT_OPTIONS[key][1]:
                abort(400)
            if stale and (key not in earlier or str(value) == str(earlier[key])):
                continue
            values[key] = value
    return replaced


def save_document_fields(order, settings, quote):
    """Записывает settings документов order с нормализацией из quote и меняет версию при правках"""
    valid = {item["id"]: item for item in quote["documents"]}
    changed = False
    for document in order.documents:
        fields = settings[document.id].copy()
        page_range = fields.pop("pages")
        if item := valid.get(document.id):
            page_range = item["selection"]
            fields["copies"] = item["copies"]
        if document.page_range != page_range or document.settings != fields:
            document.page_range = page_range
            document.settings = fields
            changed = True
    if changed:
        order.version += 1


def render_order(order, step, *, fields=None, quote=None, errors=None, status=200,
                 settings=None, problems=None, selected=None, tariffs=None, replacement=None):
    """Возвращает шаг step для заказа order и код HTTP status

    fields и errors задают поля и ошибки формы, quote и tariffs содержат расчет и цены
    settings и problems передают настройки и ошибки PDF, selected задает выбранный PDF
    replacement задает файл для формы замены
    """
    return render_template(
        "print_order.html", order=order, step=step, steps=STEPS,
        fields=settings[selected] if step == "parameters" else fields or {},
        quote=quote, errors=errors or {},
        quote_key=quote_key(quote) if step == "review" and quote and quote["total"] is not None else "",
        settings=settings or {}, problems=problems or {}, selected=selected, prices=document_prices(quote),
        original=document_fields(order, original=True) if step == "parameters" else {},
        options=PRINT_OPTIONS, csrf_token=csrf_token(AUTH_CSRF_KEY), max_copies=MAX_COPIES,
        range_length=PAGE_RANGE_LENGTH, max_files=MAX_DOCUMENTS, max_file_size=MAX_FILE_SIZE // MIB,
        max_order_size=MAX_ORDER_SIZE // MIB, max_pages=MAX_FILE_PAGES,
        replacement=replacement,
        missing_files={doc.id for doc in order.documents if not file_is_available(doc.file_key, doc.size)}
        if step == "documents" else set(),
        **({"public_prices": public_price_list(tariffs)} if tariffs is not None else {}),
    ), status


@printing.before_request
def check_print_form():
    """Проверяет формы заказчика и задает лимит запроса загрузки"""
    if request.method != "POST" or g.user is None or g.user.role != CUSTOMER:
        return
    if request.endpoint == "printing.upload":
        request.max_content_length = MAX_ORDER_SIZE + MIB
        request.max_form_parts = MAX_DOCUMENTS + 4
    elif request.endpoint in {"printing.parameters", "printing.preview"}:
        request.max_content_length = 64 * 1024
    if not valid_csrf_token(AUTH_CSRF_KEY):
        abort(400)


@printing.errorhandler(409)
def draft_changed(error):
    """Возвращает пояснение для конфликта error или открывает актуальный список PDF"""
    if request.endpoint == "printing.upload":
        flash("Черновик изменился. Проверьте текущий список PDF", "print-error")
        return redirect(url_for("printing.documents", order_id=request.view_args["order_id"]), code=303)
    return render_template(
        "error.html", title="Черновик изменился", message="Откройте актуальный заказ в кабинете",
    ), error.code


@printing.errorhandler(413)
def upload_too_large(error):
    """Возвращает пояснение на шаге загрузки или исходный ответ error"""
    if request.endpoint == "printing.upload":
        flash(f"Загружайте до {MAX_DOCUMENTS} PDF объемом до {MAX_ORDER_SIZE // MIB} МБ за раз", "print-error")
        return redirect(url_for("printing.documents", order_id=request.view_args["order_id"]), code=303)
    return error


@printing.post("/start")
@require_role(CUSTOMER)
def start():
    """Создает черновик печати или открывает существующий"""
    with open_session() as db, db.begin():
        account = lock_account(db, write=True)
        return redirect(url_for("printing.documents", order_id=print_draft_id(db, account.id)), code=303)


@printing.post("/<int:order_id>/repeat")
@require_role(CUSTOMER)
def repeat(order_id):
    """Готовит новый черновик по закрытому заказу order_id и возвращает переход к PDF"""
    with ExitStack() as discard, open_session() as db, db.begin():
        account = lock_account(db, write=True)
        source = find_order(db, order_id)
        if source.status not in TERMINAL:
            flash("Повторить можно выданный или отмененный заказ", "print-error")
            return redirect(url_for("printing.detail", order_id=order_id), code=303)
        existing = db.scalar(owned_print_orders().where(Order.status == "draft"))
        if existing:
            flash("У вас уже есть черновик. Завершите или удалите его перед повтором", "print-error")
            return redirect(url_for("printing.documents", order_id=existing.id), code=303)
        lock_uploads(db)
        used = db.scalar(select(func.coalesce(func.sum(OrderDocument.size), 0)))
        if used + sum(doc.size for doc in source.documents) > MAX_STORAGE_SIZE:
            flash("Недостаточно места для копирования PDF. Обратитесь в типографию", "print-error")
            return redirect(url_for("printing.detail", order_id=order_id), code=303)
        draft = Order(customer_id=account.id, kind=PRINT_KIND)
        try:
            for doc in source.documents:
                draft.documents.append(OrderDocument(
                    file_key=copy_pdf(doc, discard), name=doc.name, size=doc.size, pages=doc.pages,
                    page_range=doc.page_range, settings=doc.settings,
                ))
            if upload_directory().is_dir():
                sync_upload_directory()
        except OSError:
            flash("Не удалось скопировать PDF. Попробуйте позже", "print-error")
            return redirect(url_for("printing.detail", order_id=order_id), code=303)
        db.add(draft)
        db.flush()
        # При неизвестном результате фиксации файлы проверит очистка хранилища
        discard.pop_all()
        flash("Черновик создан. Проверьте документы, параметры и актуальную цену", "print-saved")
        return redirect(url_for("printing.documents", order_id=draft.id), code=303)


@printing.get("/<int:order_id>")
@require_role(CUSTOMER)
def detail(order_id):
    """Возвращает карточку оформленного заказа order_id или переход к черновику"""
    with open_session() as db:
        order = find_order(db, order_id)
        if order.status == "draft":
            step = "review" if order.documents and all(doc.settings is not None and file_is_available(
                doc.file_key, doc.size) for doc in order.documents) else "documents"
            return redirect(url_for(f"printing.{step}", order_id=order_id))
        return render_saved_order(db, order)


@printing.get("/<int:order_id>/documents")
@require_role(CUSTOMER)
def documents(order_id):
    """Возвращает список PDF черновика order_id или форму замены выбранного PDF"""
    with open_session() as db:
        order = find_order(db, order_id)
        if order.status != "draft":
            return redirect(url_for("printing.detail", order_id=order_id))
        document_id = request.args.get("replace", type=int)
        replacement = find_document(order, document_id) if document_id is not None else None
        return render_order(order, "documents", replacement=replacement)


def attach_documents(db, order, staged, replacing, discard):
    """Переносит проверенные PDF staged в хранилище и возвращает признак изменения order

    db задает транзакцию, replacing содержит заменяемый документ
    discard удаляет новые файлы при сбое до записи
    """
    retained = [doc for doc in order.documents if doc != replacing]
    count = len(retained)
    original_version = order.version
    total_bytes = sum(doc.size for doc in retained)
    total_pages = sum(doc.pages for doc in retained)
    disk_bytes = db.scalar(select(func.coalesce(func.sum(OrderDocument.size), 0)))
    if replacing:
        disk_bytes -= replacing.size
    for pdf in staged:
        label = pdf.name if len(pdf.name) <= 64 else f"{pdf.name[:63]}…"
        if count >= MAX_DOCUMENTS or total_bytes + pdf.size > MAX_ORDER_SIZE:
            flash(f"{label}. Достигнут лимит файлов или размера заказа", "print-error")
        elif total_pages + pdf.pages > MAX_ORDER_PAGES:
            flash(f"{label}. В заказе доступно до {MAX_ORDER_PAGES} страниц PDF", "print-error")
        elif disk_bytes + pdf.size > MAX_STORAGE_SIZE:
            flash("Хранилище заполнено. Попробуйте позже или обратитесь в типографию", "print-error")
            break
        else:
            path = document_path(pdf.key)
            pdf.path.replace(path)
            discard.callback(remove_file, path)
            document = replacing or OrderDocument()
            document.file_key, document.name, document.size = pdf.key, pdf.name, pdf.size
            document.pages, document.page_range = pdf.pages, ""
            if not replacing:
                order.documents.append(document)
            count += 1
            total_bytes += pdf.size
            total_pages += pdf.pages
            disk_bytes += pdf.size
            order.version += 1
    return order.version != original_version


@printing.post("/<int:order_id>/upload", defaults={"document_id": None})
@printing.post("/<int:order_id>/upload/<int:document_id>")
@require_role(CUSTOMER)
def upload(order_id, document_id):
    """Загружает PDF в order_id или заменяет document_id и возвращает переход к списку"""
    with open_session() as db:
        order = find_order(db, order_id)
        check_draft(order)
        if document_id is not None:
            find_document(order, document_id)

    target = url_for("printing.documents", order_id=order_id)
    uploads = [file for file in request.files.getlist("pdf") if file.filename]
    if not 1 <= len(uploads) <= (1 if document_id is not None else MAX_DOCUMENTS):
        flash("Выберите PDF для загрузки" if not uploads else f"За раз можно загрузить до {MAX_DOCUMENTS} PDF", "print-error")
        return redirect(target, code=303)

    try:
        directory = upload_directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="incoming-", dir=directory) as temporary, ExitStack() as discard:
            staged = []
            for index, file in enumerate(uploads, 1):
                try:
                    staged.append(stage_pdf(file, Path(temporary)))
                except InvalidPdf as error:
                    flash(f"Файл {index}. {error}", "print-error")
            if not staged:
                return redirect(target, code=303)

            with open_session() as db, db.begin():
                order = find_order(db, order_id, lock=True)
                check_draft(order)
                lock_account(db)
                lock_uploads(db)
                replacing = find_document(order, document_id) if document_id is not None else None
                retired_key = replacing.file_key if replacing else None
                saved = attach_documents(db, order, staged, replacing, discard)
                if saved:
                    sync_upload_directory()
                    db.flush()
                    # При сбое COMMIT файл мог уже попасть в заказ
                    discard.pop_all()
            if saved and retired_key:
                remove_file(document_path(retired_key))
                flash("PDF заменен", "print-saved")
    except OSError:
        flash("Не удалось записать PDF. Попробуйте снова", "print-error")
    return redirect(target, code=303)


@printing.post("/<int:order_id>/remove", defaults={"document_id": None})
@printing.post("/<int:order_id>/remove/<int:document_id>")
@require_role(CUSTOMER)
def remove(order_id, document_id):
    """Удаляет PDF document_id или весь черновик order_id, затем открывает список"""
    with open_session() as db, db.begin():
        order = find_order(db, order_id, lock=True)
        check_draft(order)
        lock_account(db)
        if document_id is None:
            keys = [doc.file_key for doc in order.documents]
            db.delete(order)
            target = url_for("cabinet.customer")
        else:
            document = find_document(order, document_id)
            keys = [document.file_key]
            order.documents.remove(document)
            order.version += 1
            target = url_for("printing.documents", order_id=order_id)
    for key in keys:
        remove_file(document_path(key))
    return redirect(target, code=303)


@printing.get("/<int:order_id>/files/<int:document_id>")
@require_role(CUSTOMER)
def download(order_id, document_id):
    """Возвращает вложение PDF document_id владельцу заказа order_id"""
    with open_session() as db:
        return send_pdf(find_document(find_order(db, order_id), document_id))


@printing.route("/<int:order_id>/parameters", methods=["GET", "POST"])
@printing.post("/<int:order_id>/preview", endpoint="preview", defaults={"preview": True})
@require_role(CUSTOMER)
def parameters(order_id, preview=False):
    """Обрабатывает настройки order_id и возвращает форму или переход к другому шагу

    При preview возвращает расчет в JSON и не сохраняет правки
    """
    with open_session() as db, db.begin():
        saving = request.method == "POST" and not preview
        order = find_order(db, order_id, lock=saving)
        if saving:
            lock_account(db)
        if order.status != "draft":
            if preview:
                abort(409)
            return redirect(url_for("printing.detail", order_id=order_id), code=303 if saving else 302)
        stale = request.method == "POST" and order.version != request.form.get("version", type=int)
        if preview and stale:
            abort(409)
        if not order.documents:
            return redirect(url_for("printing.documents", order_id=order_id))
        if request.method == "GET" and any(not file_is_available(doc.file_key, doc.size) for doc in order.documents):
            return redirect(url_for("printing.documents", order_id=order_id))

        settings = document_fields(order)
        requested = (request.form if request.method == "POST" else request.args).get("document_id", type=int)
        selected = requested if requested in settings else next(iter(settings))
        replaced = False
        if request.method == "POST":
            if requested not in settings and not stale:
                abort(400)
            replaced = apply_submitted_fields(order, settings, requested, stale)
        action = request.form.get("action", "continue")
        switch_to = request.form.get("switch_to", type=int)
        if saving and not stale and (action not in {"save", "documents", "apply", "continue"} or
                                     (switch_to is not None and switch_to not in settings)):
            abort(400)
        if saving and not stale and action == "apply":
            shared = {key: value for key, value in settings[selected].items() if key != "pages"}
            for fields in settings.values():
                fields.update(shared)

        tariffs = read_tariffs(db)
        quote, problems = calculate_print(order.documents, settings, tariffs)
        if preview:
            return jsonify(summary=render_template("print_summary.html", quote=quote), prices=document_prices(quote),
                           problems=problems)
        message = None
        status = 200
        if stale:
            message = "Черновик изменился. Сверьте список файлов и проверьте параметры перед сохранением"
            if replaced:
                message = "В черновике заменен PDF. Правки к прежнему файлу нужно ввести заново"
            status = 409
        elif saving:
            save_document_fields(order, settings, quote)
            if action == "documents":
                return redirect(url_for("printing.documents", order_id=order_id), code=303)
            if action != "continue" or switch_to is not None:
                if switch_to is None:
                    flash("Настройки применены ко всем PDF" if action == "apply" else "Параметры сохранены", "print-saved")
                return redirect(url_for("printing.parameters", order_id=order_id, document_id=switch_to or selected), code=303)
            if not problems:
                return redirect(url_for("printing.review", order_id=order_id), code=303)
            settings = document_fields(order)
            selected = next(iter(problems))
            message = "Проверьте параметры отмеченных документов"
            status = 422
        errors = dict(problems.get(selected, {}))
        if message:
            errors["order"] = message
        return render_order(order, "parameters", settings=settings, problems=problems,
                            selected=selected, quote=quote, errors=errors, status=status, tariffs=tariffs)


@printing.route("/<int:order_id>/review", methods=["GET", "POST"])
@require_role(CUSTOMER)
def review(order_id):
    """Проверяет данные заказа order_id и возвращает форму или переход после сохранения"""
    with open_session() as db, db.begin():
        saving = request.method == "POST"
        action = request.form.get("action") if saving else None
        order = find_order(db, order_id, lock=saving)
        account = lock_account(db) if saving else g.user
        if order.status != "draft":
            return redirect(url_for("printing.detail", order_id=order_id), code=303 if saving else 302)
        if not saving and any(not file_is_available(doc.file_key, doc.size) for doc in order.documents):
            return redirect(url_for("printing.documents", order_id=order_id))
        configured = [doc for doc in order.documents if doc.settings is not None]
        incomplete = not order.documents or len(configured) != len(order.documents)
        if incomplete and not saving:
            step = "parameters" if order.documents else "documents"
            return redirect(url_for(f"printing.{step}", order_id=order_id))
        settings = document_fields(order)
        tariffs = read_tariffs(db, lock=action == "confirm")
        quote, problems = calculate_print(configured, settings, tariffs)
        if incomplete:
            quote["total"] = None
        if problems and not saving:
            flash("Проверьте параметры отмеченных документов перед оформлением", "print-error")
            return redirect(url_for("printing.parameters", order_id=order_id, document_id=next(iter(problems))), code=303)
        if not saving:
            return render_order(order, "review", settings=settings, quote=quote, tariffs=tariffs,
                                fields={"customer_name": order.customer_name or g.user.name or "", "comment": order.comment})

        name = " ".join(request.form.get("customer_name", "").split())
        comment = request.form.get("comment", "").strip()
        if action not in {"save", "confirm"}:
            abort(400)
        confirming = action == "confirm"
        stale = order.version != request.form.get("version", type=int)
        if stale and request.form.get("original_name") == name:
            name = order.customer_name or g.user.name or ""
        if stale and request.form.get("original_comment") == comment:
            comment = order.comment
        errors = {}
        if len(name) > 100 or (name and not name.isprintable()) or (confirming and not name):
            errors["customer_name"] = "Введите имя от 1 до 100 символов"
        if "\0" in comment:
            errors["comment"] = "Проверьте текст комментария"
        elif len(comment) > 500:
            errors["comment"] = "Сократите комментарий до 500 символов"
        status = 422
        if stale:
            errors["order"] = "Черновик изменился. Проверьте документы и параметры перед продолжением"
            status = 409
        elif confirming and (incomplete or problems):
            errors["order"] = "Проверьте параметры документов перед оформлением"
        elif not errors and confirming and request.form.get("quote") != quote_key(quote):
            errors["order"] = "Тарифы обновились. Проверьте новую сумму и подтвердите заказ снова"
            status = 409
        elif not errors and confirming and any(not file_is_available(doc.file_key, doc.size) for doc in order.documents):
            errors["order"] = "Один из PDF отсутствует или поврежден. Замените файл на шаге «Документы»"
        if errors:
            return render_order(order, "review", settings=settings, quote=quote, errors=errors, status=status, tariffs=tariffs,
                                fields={"customer_name": name, "comment": comment})

        order.customer_name, order.comment = name, comment
        order.version += 1
        if action == "save":
            flash("Черновик сохранен", "print-saved")
            return redirect(url_for("printing.review", order_id=order_id), code=303)
        order.study_group = account.study_group
        order.price = quote
        order.submitted_at = int(time())
        order.status = "new"
        db.add(OrderEvent(
            order_id=order.id, actor_id=g.user.id, action="submitted", occurred_at=order.submitted_at,
        ))
        return redirect(url_for("printing.detail", order_id=order_id), code=303)


@click.command("clean-print-files", help="Удалить временные и несвязанные файлы старше суток")
@with_appcontext
def clean_print_files():
    """Удаляет оставшиеся после сбоя файлы, которые не принадлежат заказам"""
    directory = upload_directory()
    if not directory.is_dir():
        return
    cutoff = time() - 24 * 60 * 60
    with open_session() as db, db.begin():
        lock_uploads(db)
        linked = set(db.scalars(select(OrderDocument.file_key)))
        for path in directory.iterdir():
            try:
                if path.is_symlink() or path.stat().st_mtime > cutoff:
                    continue
                if path.is_dir() and path.name.startswith("incoming-"):
                    rmtree(path)
                elif path.suffix == ".pdf" and path.stem not in linked:
                    remove_file(path)
            except FileNotFoundError:
                continue
