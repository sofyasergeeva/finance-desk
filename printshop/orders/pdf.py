"""Проверка и хранение PDF для заказов"""

import os
import stat
import subprocess
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import copyfileobj
from unicodedata import category
from uuid import uuid4

from flask import abort, current_app, send_file

MIB = 1024 ** 2
MAX_FILE_SIZE = 20 * MIB
MAX_ORDER_SIZE = 50 * MIB
MAX_STORAGE_SIZE = 1024 * MIB
MAX_FILE_PAGES = 500
MAX_ORDER_PAGES = 1000
MAX_DOCUMENTS = 6


class InvalidPdf(ValueError):
    """Сообщает причину отказа в загрузке документа"""


@dataclass(frozen=True)
class StagedPdf:
    """Хранит проверенный PDF до записи заказа

    key задает имя в хранилище, name отображаемое имя
    size хранит размер в байтах, pages число страниц, path временный путь
    """

    key: str
    name: str
    size: int
    pages: int
    path: Path


def upload_directory():
    """Возвращает закрытый каталог PDF в instance"""
    return Path(current_app.instance_path) / "uploads"


def document_path(key):
    """Возвращает путь к PDF в хранилище по внутреннему key"""
    return upload_directory() / f"{key}.pdf"


def file_version(key):
    """Возвращает хеш внутреннего key как версию PDF для формы"""
    return sha256(key.encode()).hexdigest()


def file_is_available(key, size):
    """Проверяет, что по key есть обычный файл PDF размером size байт"""
    try:
        info = document_path(key).lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def copy_pdf(document, discard):
    """Возвращает новый ключ PDF документа, discard удаляет копию при сбое"""
    key = uuid4().hex
    if file_is_available(document.file_key, document.size):
        try:
            source = document_path(document.file_key).open("rb")
        except FileNotFoundError:
            return key
        path = document_path(key)
        with source, path.open("xb") as target:
            discard.callback(remove_file, path)
            copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
    return key


def send_pdf(document):
    """Возвращает PDF разрешенного document как вложение HTTP"""
    if not file_is_available(document.file_key, document.size):
        abort(404)
    try:
        return send_file(
            document_path(document.file_key), as_attachment=True, download_name=document.name,
            mimetype="application/pdf", conditional=False, etag=False,
        )
    except FileNotFoundError:
        abort(404)


def sync_upload_directory():
    """Фиксирует хранилище и новые имена файлов перед записью базы"""
    if os.name == "posix":
        path = upload_directory()
        for folder in (path, path.parent):
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)


def count_pages(path):
    """Возвращает число страниц PDF по path и переводит отказ проверки в InvalidPdf"""
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise InvalidPdf("Проверка заняла слишком много времени") from error
    if result.returncode == 2:
        raise InvalidPdf("Сохраните PDF без шифрования и загрузите снова")
    if result.returncode != 0:
        raise InvalidPdf("Не удалось прочитать PDF. Проверьте файл и попробуйте снова")
    try:
        pages = int(result.stdout)
    except ValueError as error:
        raise InvalidPdf("Не удалось определить число страниц PDF") from error
    if not 1 <= pages <= MAX_FILE_PAGES:
        raise InvalidPdf(f"В файле должно быть от 1 до {MAX_FILE_PAGES} страниц")
    return pages


def stage_pdf(upload, directory):
    """Сохраняет поток upload в directory и возвращает проверенный PDF StagedPdf"""
    name = upload.filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if not category(char).startswith("C")).strip()
    if not name.lower().endswith(".pdf"):
        raise InvalidPdf("Выберите файл с расширением PDF")
    name = f"{name[:-4][:156] or 'Документ'}.pdf"
    key = uuid4().hex
    path = directory / key
    with path.open("xb") as file:
        signature = upload.stream.read(5)
        if signature != b"%PDF-":
            raise InvalidPdf("Файл не распознан как PDF")
        file.write(signature)
        while chunk := upload.stream.read(64 * 1024):
            if file.tell() + len(chunk) > MAX_FILE_SIZE:
                raise InvalidPdf(f"Размер одного PDF ограничен {MAX_FILE_SIZE // MIB} МБ")
            file.write(chunk)
        size = file.tell()
    pages = count_pages(path)
    with path.open("r+b") as file:
        os.fsync(file.fileno())
    return StagedPdf(key, name, size, pages, path)


def remove_file(path):
    """Удаляет файл по path и записывает ошибку очистки в журнал"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        current_app.logger.warning("Не удалось удалить файл заказа")


def inspect_pdf(path):
    """Читает PDF по path, выводит число страниц и возвращает код проверки для процесса"""
    if os.name == "posix":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (256 * MIB, 256 * MIB))
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        with path.open("rb") as file:
            reader = PdfReader(file, strict=True, xref_stream_maximum_entries=100_000)
            if reader.is_encrypted:
                return 2
            print(len(reader.pages))
    except (PyPdfError, ValueError, OSError, RecursionError, MemoryError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(inspect_pdf(Path(sys.argv[1])))
