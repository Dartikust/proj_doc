
import json
import logging
import os
import re
from pathlib import Path
from time import perf_counter
from zipfile import BadZipFile

import requests
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.text.paragraph import Paragraph
from dotenv import load_dotenv
from lxml.etree import XMLSyntaxError
from pypdf import PdfReader

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)


def extract_text_from_pdf(file_path: Path) -> str:
    """Извлекает текст из обычного текстового PDF."""
    reader = PdfReader(str(file_path))
    pages = []

    for page in reader.pages:
        pages.append(page.extract_text() or "")

    return "\n".join(pages).strip()


class InvalidDocxError(ValueError):
    """Файл не удалось прочитать как документ Word."""


class RecognitionModelUnavailableError(RuntimeError):
    """Open WebUI не предоставляет указанную модель."""


def extract_text_from_docx(file_path: Path) -> str:
    """Извлекает абзацы и таблицы в порядке их появления в DOCX."""
    try:
        document = Document(str(file_path))
        return "\n".join(_docx_blocks(document))
    except (PackageNotFoundError, BadZipFile, XMLSyntaxError, KeyError, ValueError) as exc:
        raise InvalidDocxError(
            "Не удалось прочитать DOCX. Откройте файл в Word и сохраните его заново как .docx."
        ) from exc


def _docx_blocks(container):
    for block in container.iter_inner_content():
        if isinstance(block, Paragraph):
            if text := block.text.strip():
                yield text
            continue
        for row in block.rows:
            cells = [" ".join(_docx_blocks(cell)).replace("\n", " ") for cell in row.cells]
            if any(cells):
                yield " | ".join(cells)


def _parse_json_response(content: str) -> dict:
    """Принимает JSON и JSON, обёрнутый в Markdown."""
    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content, flags=re.IGNORECASE)
    content = re.sub(r"\s*```$", "", content)

    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, flags=re.DOTALL)
        if not match:
            raise ValueError(
                f"Модель не вернула корректный JSON: {content[:500]}"
            )
        data = json.loads(match.group(0))

    if not isinstance(data, dict):
        raise ValueError("Ответ модели должен быть JSON-объектом")

    return data


def _normalize_amount(value):
    if value is None or value == "":
        return None

    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    text = text.replace("\u00a0", "").replace(" ", "")
    text = re.sub(r"[^\d,.\-]", "", text.rstrip("."))

    if not text:
        return None

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
    elif text.count(".") > 1:
        text = text.replace(".", "")

    try:
        return float(text)
    except ValueError:
        logger.warning("Не удалось преобразовать сумму: %r", value)
        return None


def extract_contract_fields(raw_text: str) -> dict:
    """Извлекает реквизиты через модель Qwen в Open WebUI."""
    base_url = os.environ.get("OPENWEBUI_BASE_URL", "").strip().rstrip("/")
    api_key = os.environ.get("OPENWEBUI_API_KEY", "").strip()
    model = os.environ.get("OPENWEBUI_MODEL", "").strip() or "qwen3.8-flash-next"

    if not base_url:
        raise RuntimeError("Не задана переменная OPENWEBUI_BASE_URL. Укажите адрес Open WebUI в файле .env в папке проекта и перезапустите сервер.")
    if not api_key:
        raise RuntimeError("Не задана переменная OPENWEBUI_API_KEY. Укажите API-ключ Open WebUI в файле .env в папке проекта и перезапустите сервер.")

    prompt = """
Ты извлекаешь реквизиты из русского юридического документа.
Верни только один корректный JSON-объект без Markdown и пояснений.

Обязательные ключи:
number, date, customer, contractor, amount.

number: номер договора или регистрационный индекс, строка либо null.
date: дата заключения договора в формате ДД.ММ.ГГГГ либо null.
customer: полное название заказчика либо null.
contractor: полное название исполнителя, подрядчика или поставщика либо null.
amount: общая сумма договора числом без валюты и пробелов либо null.

Правила:
- Определи стороны по смыслу документа, а не только по порядку упоминания.
- Не путай номер договора с номером счёта или приложения.
- Если дата написана словами, преобразуй её в календарную дату.
- Не путай дату заключения с датами платежей и сроками исполнения.
- Ищи итоговую сумму договора, включая НДС, если итог указан в документе.
- Не придумывай значения. Если реквизит нельзя определить, верни null.
- Сохраняй полные юридические названия организаций.
"""

    started = perf_counter()
    response = requests.post(
        f"{base_url}/api/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": "Текст договора:\n" + raw_text[:24000],
                },
            ],
        },
        timeout=180,
    )
    if response.status_code in (400, 404) and "model not found" in response.text.lower():
        raise RecognitionModelUnavailableError(
            f"Модель распознавания «{model}» недоступна. Укажите доступную модель в OPENWEBUI_MODEL."
        )
    response.raise_for_status()
    logger.info("Ответ Open WebUI: %.2f с", perf_counter() - started)

    result = response.json()
    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(
            f"Неожиданный ответ Open WebUI: {str(result)[:1000]}"
        ) from exc

    data = _parse_json_response(content)

    number = data.get("number")
    date = data.get("date")
    customer = data.get("customer")
    contractor = data.get("contractor")
    amount = _normalize_amount(data.get("amount"))

    return {
        "number": str(number).strip() if number is not None else None,
        "date": str(date).strip() if date is not None else None,
        "customer": str(customer).strip() if customer is not None else None,
        "contractor": str(contractor).strip() if contractor is not None else None,
        "amount": amount,
    }


def parse_contract(file_path: Path) -> dict:
    """Извлекает текст и реквизиты договора."""
    suffix = file_path.suffix.lower()
    started = perf_counter()

    if suffix == ".pdf":
        raw_text = extract_text_from_pdf(file_path)
    elif suffix == ".docx":
        raw_text = extract_text_from_docx(file_path)
    else:
        raise ValueError(f"Неподдерживаемый формат файла: {suffix}")

    raw_text = (raw_text or "").strip()
    logger.info(
        "Чтение %s: %.2f с, %s символов", suffix,
        perf_counter() - started, len(raw_text),
    )

    if not raw_text:
        return {
            "number": None,
            "date": None,
            "customer": None,
            "contractor": None,
            "amount": None,
            "raw_text": None,
            "status": "Текст не найден",
        }

    fields = extract_contract_fields(raw_text)

    return {
        **fields,
        "raw_text": raw_text,
        "status": "Ожидает обработки",
    }


