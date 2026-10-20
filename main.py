import asyncio
import logging
from contextlib import asynccontextmanager
from math import ceil
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import (
    FastAPI, File, Form, HTTPException, Query, Request,
    UploadFile, BackgroundTasks,
)
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from db import (
    add_contract,
    delete_contract,
    get_all_contracts,
    get_contract,
    get_filter_options,
    get_stats,
    init_db,
    search_contracts,
    update_contract_fields,
)
from parser import parse_contract
from semantic_search import (
    delete_contract_index,
    index_contract,
    init_semantic_db,
    semantic_search,
)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".pdf", ".docx"}
MAX_FILE_SIZE = 20 * 1024 * 1024
PAGE_SIZE = 25
MAX_BATCH_FILES = 100
BATCH_JOBS = {}
BATCH_SEMAPHORE = asyncio.Semaphore(1)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    init_semantic_db()
    logger.info("DocFlow запущен")
    yield


app = FastAPI(title="DocFlow — реестр договоров", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _parse_optional_float(value: str | None):
    if value is None or not value.strip():
        return None

    normalized = value.strip().replace("\u00a0", "").replace(" ", "")
    normalized = normalized.replace(",", ".")

    try:
        return float(normalized)
    except ValueError:
        return None


def _documents_url(current: dict, **overrides):
    params = dict(current)
    params.update(overrides)
    params = {
        key: value
        for key, value in params.items()
        if value not in (None, "", False)
    }
    query = urlencode(params)
    return "/documents" + (f"?{query}" if query else "")


def _index_contract_safely(contract_id: int, text: str | None):
    if not text or not text.strip():
        return False

    try:
        index_contract(contract_id, text)
        return True
    except Exception:
        logger.exception(
            "Не удалось индексировать документ id=%s",
            contract_id,
        )
        return False


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "contracts": get_all_contracts(limit=5),
            "stats": get_stats(),
            "error": request.query_params.get("error", ""),
        },
    )


@app.get("/documents", response_class=HTMLResponse)
async def documents_page(
    request: Request,
    q: str = "",
    mode: str = Query("keyword"),
    date_from: str = "",
    date_to: str = "",
    amount_min: str = "",
    amount_max: str = "",
    status: str = "",
    sort: str = Query("created_at"),
    order: str = Query("desc"),
    page: int = Query(1, ge=1),
):
    q = q.strip()
    mode = mode if mode in {"keyword", "semantic"} else "keyword"
    date_from = date_from.strip()
    date_to = date_to.strip()
    status = status.strip()

    if sort not in {
        "created_at", "date", "amount", "number", "filename",
        "customer", "contractor",
    }:
        sort = "created_at"

    order = "asc" if order.lower() == "asc" else "desc"
    amount_min_value = _parse_optional_float(amount_min)
    amount_max_value = _parse_optional_float(amount_max)

    filters = {
        "q": q,
        "mode": mode,
        "date_from": date_from,
        "date_to": date_to,
        "amount_min": amount_min.strip(),
        "amount_max": amount_max.strip(),
        "status": status,
        "sort": sort,
        "order": order,
    }

    offset = (page - 1) * PAGE_SIZE

    if q and mode == "semantic":
        semantic_results = semantic_search(q, limit=500)
        ranked_ids = list(dict.fromkeys(
            item["contract_id"] for item in semantic_results
        ))
        matched_contracts = []

        for contract_id in ranked_ids:
            contract = get_contract(contract_id)
            if not contract:
                continue

            contract_date = contract.get("contract_date_iso") or ""
            if date_from and (
                not contract_date or contract_date < date_from
            ):
                continue
            if date_to and (
                not contract_date or contract_date > date_to
            ):
                continue

            amount_value = contract.get("amount_value")
            if amount_min_value is not None and (
                amount_value is None or amount_value < amount_min_value
            ):
                continue
            if amount_max_value is not None and (
                amount_value is None or amount_value > amount_max_value
            ):
                continue
            if status and contract.get("status") != status:
                continue

            matched_contracts.append(contract)

        sort_keys = {
            "created_at": "created_at",
            "date": "contract_date_iso",
            "amount": "amount_value",
            "number": "number",
            "filename": "filename",
            "customer": "customer",
            "contractor": "contractor",
        }

        def sort_value(contract):
            value = contract.get(sort_keys[sort])
            if value is None:
                return (1, "")
            if isinstance(value, (int, float)):
                return (0, value)
            return (0, str(value).casefold())

        matched_contracts.sort(
            key=sort_value,
            reverse=(order == "desc"),
        )
        total = len(matched_contracts)
        contracts = matched_contracts[offset:offset + PAGE_SIZE]
    else:
        contracts, total = search_contracts(
            search=q or None,
            date_from=date_from or None,
            date_to=date_to or None,
            amount_min=amount_min_value,
            amount_max=amount_max_value,
            status=status or None,
            sort=sort,
            order=order,
            limit=PAGE_SIZE,
            offset=offset,
        )

    total_pages = max(1, ceil(total / PAGE_SIZE))

    if page > total_pages and total > 0:
        return RedirectResponse(
            _documents_url(filters, page=total_pages),
            status_code=303,
        )

    def documents_url(**overrides):
        return _documents_url({**filters, "page": page}, **overrides)

    sort_labels = {
        "created_at": "Сначала загруженные",
        "date": "По дате договора",
        "amount": "По сумме",
        "number": "По номеру",
        "filename": "По имени файла",
        "customer": "По заказчику",
        "contractor": "По исполнителю",
    }

    active_filter_count = sum(bool(value) for value in [
        q, date_from, date_to, amount_min.strip(),
        amount_max.strip(), status,
    ])

    return templates.TemplateResponse(
        request=request,
        name="documents.html",
        context={
            "contracts": contracts,
            "total": total,
            "filters": filters,
            "options": get_filter_options(),
            "sort_labels": sort_labels,
            "page": page,
            "total_pages": total_pages,
            "page_size": PAGE_SIZE,
            "active_filter_count": active_filter_count,
            "documents_url": documents_url,
        },
    )


@app.post("/upload")
async def upload_contract(file: UploadFile = File(...)):
    original_name = Path(file.filename or "").name
    extension = Path(original_name).suffix.lower()

    logger.info("Получен запрос на загрузку: %s", original_name)

    if extension not in ALLOWED_EXTENSIONS:
        return RedirectResponse(
            url="/?error=Можно загружать только PDF и DOCX",
            status_code=303,
        )

    content = await file.read(MAX_FILE_SIZE + 1)
    await file.close()

    if len(content) > MAX_FILE_SIZE:
        return RedirectResponse(
            url="/?error=Файл слишком большой. Максимум 20 МБ",
            status_code=303,
        )

    if not content:
        return RedirectResponse(
            url="/?error=Загружен пустой файл",
            status_code=303,
        )

    stored_name = f"{uuid4().hex}{extension}"
    path = UPLOAD_DIR / stored_name
    path.write_bytes(content)

    try:
        logger.info("Начинаю распознавание: %s", original_name)
        parsed = parse_contract(path)
        logger.info(
            "Результат распознавания: %s",
            {key: value for key, value in parsed.items()
             if key != "raw_text"},
        )
    except Exception:
        logger.exception("Ошибка при обработке документа %s", original_name)
        path.unlink(missing_ok=True)
        return RedirectResponse(
            url="/?error=Не удалось обработать документ. Проверьте логи сервера",
            status_code=303,
        )

    try:
        contract_id = add_contract(
            filename=original_name,
            stored_name=stored_name,
            number=parsed.get("number"),
            contract_date=parsed.get("date"),
            customer=parsed.get("customer"),
            contractor=parsed.get("contractor"),
            amount=parsed.get("amount"),
            raw_text=parsed.get("raw_text"),
            status=parsed.get("status", "Ожидает обработки"),
        )
    except Exception:
        logger.exception("Не удалось сохранить документ в SQLite")
        path.unlink(missing_ok=True)
        return RedirectResponse(
            url="/?error=Не удалось сохранить документ в базе данных",
            status_code=303,
        )

    _index_contract_safely(contract_id, parsed.get("raw_text"))

    return RedirectResponse(
        url=f"/document/{contract_id}",
        status_code=303,
    )


def _process_batch_file(job_id: str, item: dict) -> None:
    """Распознаёт один файл и сохраняет результат в базу."""
    path = Path(item["path"])

    try:
        parsed = parse_contract(path)

        contract_id = add_contract(
            filename=item["filename"],
            stored_name=path.name,
            number=parsed.get("number"),
            contract_date=parsed.get("date"),
            customer=parsed.get("customer"),
            contractor=parsed.get("contractor"),
            amount=parsed.get("amount"),
            raw_text=parsed.get("raw_text"),
            status=parsed.get("status", "Ожидает обработки"),
        )

        _index_contract_safely(contract_id, parsed.get("raw_text"))

        return contract_id

    except Exception:
        logger.exception(
            "Ошибка пакетной обработки файла %s",
            item["filename"],
        )
        path.unlink(missing_ok=True)
        raise


async def _run_batch_job(job_id: str) -> None:
    """Обрабатывает файлы пакета по одному."""
    job = BATCH_JOBS[job_id]

    async with BATCH_SEMAPHORE:
        for item in job["items"]:
            if item["status"] != "В очереди":
                continue

            item["status"] = "Обрабатывается"

            try:
                contract_id = await asyncio.to_thread(
                    _process_batch_file, job_id, item
                )
                item["status"] = "Готово"
                item["contract_id"] = contract_id
                item["url"] = f"/document/{contract_id}"

            except Exception as exc:
                item["status"] = "Ошибка"
                item["error"] = str(exc)[:300]

            job["completed"] += 1

    job["status"] = "Завершено"


@app.post("/upload/batch")
async def upload_batch(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
):
    """Принимает до 100 PDF/DOCX и запускает фоновую обработку."""
    if not files:
        raise HTTPException(status_code=400, detail="Выберите файлы")

    if len(files) > MAX_BATCH_FILES:
        raise HTTPException(
            status_code=400,
            detail="За один раз можно загрузить не более 100 файлов",
        )

    job_id = uuid4().hex
    items = []

    for uploaded in files:
        filename = Path(uploaded.filename or "").name
        extension = Path(filename).suffix.lower()

        item = {
            "filename": filename or "Файл без имени",
            "status": "В очереди",
            "error": None,
            "contract_id": None,
            "url": None,
            "path": None,
        }

        if extension not in ALLOWED_EXTENSIONS:
            item["status"] = "Ошибка"
            item["error"] = "Поддерживаются только PDF и DOCX"
            await uploaded.close()
            items.append(item)
            continue

        stored_name = f"{uuid4().hex}{extension}"
        path = UPLOAD_DIR / stored_name
        total_size = 0

        try:
            with path.open("wb") as destination:
                while True:
                    chunk = await uploaded.read(1024 * 1024)
                    if not chunk:
                        break

                    total_size += len(chunk)

                    if total_size > MAX_FILE_SIZE:
                        raise ValueError("Размер файла превышает 20 МБ")

                    destination.write(chunk)

            if total_size == 0:
                raise ValueError("Файл пустой")

            item["path"] = str(path)

        except Exception as exc:
            path.unlink(missing_ok=True)
            item["status"] = "Ошибка"
            item["error"] = str(exc)[:300]

        finally:
            await uploaded.close()

        items.append(item)

    BATCH_JOBS[job_id] = {
        "status": "Обрабатывается",
        "total": len(items),
        "completed": sum(
            item["status"] == "Ошибка" for item in items
        ),
        "items": items,
    }

    background_tasks.add_task(_run_batch_job, job_id)

    return {"job_id": job_id}


@app.get("/upload/batch/{job_id}")
async def get_batch_status(job_id: str):
    """Возвращает текущие статусы файлов."""
    job = BATCH_JOBS.get(job_id)

    if not job:
        raise HTTPException(
            status_code=404,
            detail="Задача не найдена. Возможно, сервер перезапускался.",
        )

    return {
        "status": job["status"],
        "total": job["total"],
        "completed": job["completed"],
        "items": [
            {
                "filename": item["filename"],
                "status": item["status"],
                "error": item["error"],
                "contract_id": item["contract_id"],
                "url": item["url"],
            }
            for item in job["items"]
        ],
    }

@app.post("/semantic/reindex")
async def reindex_documents():
    contracts = get_all_contracts(limit=100000)
    indexed = 0
    skipped = 0

    for contract in contracts:
        text = contract.get("raw_text")
        if not text:
            skipped += 1
        elif _index_contract_safely(contract["id"], text):
            indexed += 1
        else:
            skipped += 1

    return {
        "message": "Переиндексация завершена",
        "indexed": indexed,
        "skipped": skipped,
    }


@app.get("/document/{contract_id}", response_class=HTMLResponse)
async def document_page(request: Request, contract_id: int):
    contract = get_contract(contract_id)
    if not contract:
        raise HTTPException(status_code=404, detail="Документ не найден")

    return templates.TemplateResponse(
        request=request,
        name="document.html",
        context={"contract": contract},
    )


@app.post("/document/{contract_id}/edit")
async def edit_document(
    contract_id: int,
    number: str = Form(""),
    contract_date: str = Form(""),
    customer: str = Form(""),
    contractor: str = Form(""),
    amount: str = Form(""),
):
    if not get_contract(contract_id):
        raise HTTPException(status_code=404, detail="Документ не найден")

    update_contract_fields(
        contract_id=contract_id,
        number=number.strip() or None,
        contract_date=contract_date.strip() or None,
        customer=customer.strip() or None,
        contractor=contractor.strip() or None,
        amount=amount.strip() or None,
    )

    return RedirectResponse(
        url=f"/document/{contract_id}",
        status_code=303,
    )


@app.get("/document/{contract_id}/file")
async def download_file(contract_id: int):
    contract = get_contract(contract_id)
    if not contract:
        raise HTTPException(status_code=404, detail="Документ не найден")

    path = UPLOAD_DIR / contract["stored_name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(path, filename=contract["filename"])


@app.post("/document/{contract_id}/delete")
async def delete_document_route(contract_id: int):
    contract = get_contract(contract_id)
    if not contract:
        raise HTTPException(status_code=404, detail="Документ не найден")

    path = UPLOAD_DIR / contract["stored_name"]
    if path.exists():
        path.unlink()

    delete_contract_index(contract_id)
    delete_contract(contract_id)

    return RedirectResponse(url="/documents", status_code=303)
