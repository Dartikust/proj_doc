import asyncio
import logging
import secrets
import hmac
from collections import defaultdict, deque
from time import monotonic
from contextlib import asynccontextmanager
from math import ceil
from pathlib import Path
from time import perf_counter
from threading import Lock
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import (
    FastAPI, File, Form, HTTPException, Query, Request,
    UploadFile, BackgroundTasks, Depends,
)
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from db import (
    SORT_COLUMNS,
    add_contract,
    delete_contract,
    get_all_contracts,
    get_contract,
    get_filter_options,
    get_stats,
    init_db,
    search_contracts,
    update_contract_fields,
    set_contract_access,
)
import auth
from parser import InvalidDocxError, RecognitionModelUnavailableError, parse_contract
from document_sources import build_document_sources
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
INDEX_LOCK = Lock()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    auth.init_auth()
    init_semantic_db()
    logger.info("DocFlow запущен")
    yield


async def check_csrf(request: Request):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        form = await request.form()
        token = request.headers.get("X-CSRF-Token") or form.get("csrf_token", "")
        expected = request.cookies.get(auth.CSRF_COOKIE, "")
        if not expected or not isinstance(token, str) or not hmac.compare_digest(token.encode(), expected.encode()):
            raise HTTPException(403, "Форма устарела. Обновите страницу и повторите действие.")


app = FastAPI(title="DocFlow — реестр договоров", lifespan=lifespan,
              dependencies=[Depends(check_csrf)])
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


@app.middleware("http")
async def authentication(request: Request, call_next):
    user = auth.session_user(request.cookies.get(auth.SESSION_COOKIE))
    request.state.user = user
    request.state.csrf_token = request.cookies.get(auth.CSRF_COOKIE) or secrets.token_urlsafe(32)
    public = request.url.path in {"/login", "/setup"} or request.url.path.startswith("/static/")
    if not public and not user:
        response = (RedirectResponse("/login" if auth.has_users() else "/setup", 303)
                    if request.method == "GET" else JSONResponse({"detail": "Войдите в систему"}, 401))
    else:
        response = await call_next(request)
    if auth.CSRF_COOKIE not in request.cookies:
        response.set_cookie(auth.CSRF_COOKIE, request.state.csrf_token, httponly=True,
                            secure=request.url.scheme == "https", samesite="strict")
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
    return response


def require_admin(request: Request):
    if not request.state.user or request.state.user["role"] != "admin":
        raise HTTPException(403, "Действие доступно только администратору")


def visible_level(request):
    return None if request.state.user["role"] == "admin" else "user"


def visible_contract(request, contract_id):
    contract = get_contract(contract_id)
    if not contract or (visible_level(request) and contract["access_level"] != "user"):
        raise HTTPException(404, "Документ не найден")
    return contract


def auth_page(request, setup=False, error="", status_code=200):
    return templates.TemplateResponse(request=request, name="login.html",
        context={"setup": setup, "error": error}, status_code=status_code)


@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    if auth.has_users():
        return RedirectResponse("/login", 303)
    return auth_page(request, setup=True)


@app.post("/setup")
async def setup_admin(request: Request, username: str = Form(...), password: str = Form(...)):
    try:
        user_id = await asyncio.to_thread(auth.create_user, username, password, first_admin=True)
    except ValueError as exc:
        return auth_page(request, setup=True, error=str(exc), status_code=400)
    return await login_response(request, user_id)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if request.state.user:
        return RedirectResponse("/", 303)
    if not auth.has_users():
        return RedirectResponse("/setup", 303)
    return auth_page(request)


LOGIN_ATTEMPTS = defaultdict(deque)
PASSWORD_ATTEMPTS = defaultdict(deque)


def _record_attempt(bucket, key):
    now = monotonic()
    for entry in list(bucket):
        attempts = bucket[entry]
        while attempts and attempts[0] < now - 300:
            attempts.popleft()
        if not attempts:
            del bucket[entry]
    attempts = bucket[key]
    if len(attempts) >= 10:
        return False
    attempts.append(now)
    return True


def _set_session_cookie(response, request, token):
    response.set_cookie(auth.SESSION_COOKIE, token,
        max_age=auth.SESSION_SECONDS, httponly=True, secure=request.url.scheme == "https", samesite="lax")


async def login_response(request, user_id):
    auth.revoke_session(request.cookies.get(auth.SESSION_COOKIE))
    response = RedirectResponse("/", 303)
    _set_session_cookie(response, request, auth.create_session(user_id))
    return response


@app.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    address = request.client.host if request.client else "unknown"
    if not _record_attempt(LOGIN_ATTEMPTS, address):
        return auth_page(request, error="Слишком много попыток входа. Повторите через 5 минут.", status_code=429)
    user = await asyncio.to_thread(auth.authenticate, username, password)
    if not user:
        return auth_page(request, error="Неверный логин или пароль.", status_code=400)
    return await login_response(request, user["id"])


@app.post("/logout")
async def logout(request: Request):
    auth.revoke_session(request.cookies.get(auth.SESSION_COOKIE))
    response = RedirectResponse("/login", 303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


def profile_response(request, error="", status_code=200):
    return templates.TemplateResponse(request=request, name="profile.html",
        context={"error": error, "changed": request.query_params.get("changed") == "1" and not error},
        status_code=status_code)


@app.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request):
    return profile_response(request)


@app.post("/profile/password")
async def change_password(request: Request, current_password: str = Form(...),
                          new_password: str = Form(...), confirm_password: str = Form(...)):
    user_id = request.state.user["id"]
    if not _record_attempt(PASSWORD_ATTEMPTS, user_id):
        return profile_response(request, "Слишком много попыток. Повторите через 5 минут.", 429)
    if new_password != confirm_password:
        return profile_response(request, "Новый пароль и подтверждение не совпадают.", 400)
    try:
        token = await asyncio.to_thread(auth.change_own_password, user_id, current_password, new_password)
    except ValueError as exc:
        return profile_response(request, str(exc), 400)
    response = RedirectResponse("/profile?changed=1", 303)
    _set_session_cookie(response, request, token)
    return response


def users_response(request, error="", status_code=200):
    return templates.TemplateResponse(request=request, name="users.html",
        context={"users": auth.list_users(), "error": error}, status_code=status_code)


@app.get("/users", dependencies=[Depends(require_admin)])
async def users_page(request: Request):
    return users_response(request)


@app.post("/users", dependencies=[Depends(require_admin)])
async def add_user(request: Request, username: str = Form(...), password: str = Form(...), role: str = Form("user")):
    try:
        await asyncio.to_thread(auth.create_user, username, password, role)
    except ValueError as exc:
        return users_response(request, str(exc), 400)
    return RedirectResponse("/users", 303)


@app.post("/users/{user_id}", dependencies=[Depends(require_admin)])
async def edit_user(request: Request, user_id: int, role: str = Form(...),
                    active: str = Form("0"), password: str = Form("")):
    try:
        await asyncio.to_thread(auth.update_user, user_id, role, active == "1", password)
    except ValueError as exc:
        return users_response(request, str(exc), 400)
    return RedirectResponse("/users", 303)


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
        # Только одна индексация одновременно: модель не загружается
        # несколько раз при параллельных загрузках документов.
        with INDEX_LOCK:
            if not get_contract(contract_id):
                return False
            started = perf_counter()
            index_contract(contract_id, text)
            # Документ мог быть удалён во время вычисления эмбеддингов.
            if not get_contract(contract_id):
                delete_contract_index(contract_id)
                return False
            logger.info(
                "Индексация id=%s: %.2f с", contract_id,
                perf_counter() - started,
            )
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
            "contracts": get_all_contracts(limit=5, access_level=visible_level(request)),
            "stats": get_stats(access_level=visible_level(request)),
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
    sort: str = Query("auto"),
    order: str = Query("desc"),
    page: int = Query(1, ge=1),
):
    q = q.strip()
    mode = mode if mode in {"keyword", "semantic"} else "keyword"
    date_from = date_from.strip()
    date_to = date_to.strip()
    status = status.strip()

    if sort not in SORT_COLUMNS:
        sort = "auto"
    semantic_active = bool(q and mode == "semantic")
    effective_sort = ("relevance" if semantic_active else "created_at") if sort == "auto" else sort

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

    access_level = visible_level(request)
    contract_ids = None
    if semantic_active:
        semantic_results = await asyncio.to_thread(
            semantic_search, q, limit=500, access_level=access_level,
        )
        contract_ids = list(dict.fromkeys(item["contract_id"] for item in semantic_results))

    contracts, total = search_contracts(
        search=(q or None) if contract_ids is None else None,
        date_from=date_from or None,
        date_to=date_to or None,
        amount_min=amount_min_value,
        amount_max=amount_max_value,
        status=status or None,
        sort=effective_sort,
        order=order,
        limit=PAGE_SIZE,
        offset=offset,
        access_level=access_level,
        contract_ids=contract_ids,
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
        "auto": "По релевантности" if mode == "semantic" else "По времени загрузки (по умолчанию)",
        "created_at": "По времени загрузки",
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
            "options": get_filter_options(access_level=visible_level(request)),
            "sort_labels": sort_labels,
            "effective_sort": effective_sort,
            "page": page,
            "total_pages": total_pages,
            "page_size": PAGE_SIZE,
            "active_filter_count": active_filter_count,
            "documents_url": documents_url,
        },
    )


@app.post("/upload")
async def upload_contract(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    access_level: str = Form("user"),
):
    if access_level not in {"user", "admin"}:
        raise HTTPException(400, "Неизвестный уровень доступа")
    if access_level != "user":
        require_admin(request)
    original_name = Path(file.filename or "").name
    extension = Path(original_name).suffix.lower()

    logger.info("Получен запрос на загрузку: %s", original_name)

    if extension not in ALLOWED_EXTENSIONS:
        error = "Можно загружать только PDF и DOCX"
        if extension == ".doc":
            error = "Формат .doc не поддерживается. В Word сохраните документ как .docx."
        return RedirectResponse(
            url="/?" + urlencode({"error": error}),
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
        parsed = await asyncio.to_thread(parse_contract, path)
        logger.info(
            "Результат распознавания: %s",
            {key: value for key, value in parsed.items()
             if key != "raw_text"},
        )
    except (InvalidDocxError, RecognitionModelUnavailableError) as exc:
        logger.warning("Ошибка обработки %s: %s", original_name, exc)
        path.unlink(missing_ok=True)
        return RedirectResponse("/?" + urlencode({"error": str(exc)}), status_code=303)
    except Exception:
        logger.exception("Ошибка при обработке документа %s", original_name)
        path.unlink(missing_ok=True)
        return RedirectResponse(
            url="/?error=Не удалось обработать документ. Проверьте логи сервера",
            status_code=303,
        )

    try:
        contract_id = add_contract(
            access_level=access_level,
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

    background_tasks.add_task(
        _index_contract_safely, contract_id, parsed.get("raw_text")
    )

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
            access_level=BATCH_JOBS[job_id]["access_level"],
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
    request: Request,
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    access_level: str = Form("user"),
):
    """Принимает до 100 PDF/DOCX и запускает фоновую обработку."""
    if access_level not in {"user", "admin"}:
        raise HTTPException(400, "Неизвестный уровень доступа")
    if access_level != "user":
        require_admin(request)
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
        "owner_id": request.state.user["id"],
        "access_level": access_level,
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
async def get_batch_status(request: Request, job_id: str):
    """Возвращает текущие статусы файлов."""
    job = BATCH_JOBS.get(job_id)

    if not job or (request.state.user["role"] != "admin" and job["owner_id"] != request.state.user["id"]):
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
            if not item["contract_id"] or request.state.user["role"] == "admin"
                or (get_contract(item["contract_id"]) or {}).get("access_level") == "user"
        ],
    }

@app.post("/semantic/reindex", dependencies=[Depends(require_admin)])
async def reindex_documents():
    contracts = get_all_contracts(limit=100000)
    indexed = 0
    skipped = 0

    for contract in contracts:
        text = contract.get("raw_text")
        if not text:
            skipped += 1
        elif await asyncio.to_thread(_index_contract_safely, contract["id"], text):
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
    contract = visible_contract(request, contract_id)

    return templates.TemplateResponse(
        request=request,
        name="document.html",
        context={"contract": contract, "sources": build_document_sources(contract)},
    )


@app.post("/document/{contract_id}/edit", dependencies=[Depends(require_admin)])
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
async def download_file(request: Request, contract_id: int):
    contract = visible_contract(request, contract_id)

    path = UPLOAD_DIR / contract["stored_name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден")

    return FileResponse(path, filename=contract["filename"])


@app.post("/document/{contract_id}/delete", dependencies=[Depends(require_admin)])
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


@app.post("/document/{contract_id}/access", dependencies=[Depends(require_admin)])
async def change_access(contract_id: int, access_level: str = Form(...)):
    if not get_contract(contract_id):
        raise HTTPException(404, "Документ не найден")
    if access_level not in {"user", "admin"}:
        raise HTTPException(400, "Неизвестный уровень доступа")
    set_contract_access(contract_id, access_level)
    return RedirectResponse(f"/document/{contract_id}", 303)
