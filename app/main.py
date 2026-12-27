import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

from app.apple_client import AppleHttp, apple_from
from app.auth import admin_token_matches
from app.config import get_settings
from app.db import Database, DatabaseUnavailable
from app.gemini import GeminiClient
from app.images import JPEG_MAGIC, MEDIA_TYPES, ImageStore
from app.lookup import Lookup
from app.off import OpenFoodFactsClient
from app.photos import Photos
from app.sessions import Refused, Session, own_token
from app.silpo import SilpoClient
from app.sync import MAX_CHANGE_BYTES, MAX_COPY_BYTES, MAX_INVITE_BYTES, Server, check_contract, connect, parse, refused
from app.tables import OLDEST
from app.varus import VarusClient
from app.zakaz import ZakazClient

MAX_SIGN_IN_BYTES = 64 * 1024
RECIPE_IMAGE_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
APPLE_APP_SITE_ASSOCIATION = {
    "applinks": {
        "details": [
            {
                "appIDs": ["VBV72WF24P.comeodore.Caloriest"],
                "components": [{"/": "/r/*"}],
            }
        ]
    }
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

settings = get_settings()
db = Database(settings.database_url, settings.database_timeout_seconds)
zakaz = ZakazClient(
    settings.source_timeout_seconds,
    search_store=settings.zakaz_search_store,
    barcode_stores=[s.strip() for s in settings.zakaz_barcode_stores.split(",") if s.strip()],
)
silpo = SilpoClient(
    settings.source_timeout_seconds,
    branch_id=settings.silpo_branch_id,
    max_concurrent_detail=settings.silpo_max_concurrent_detail,
)
varus = VarusClient(settings.source_timeout_seconds)
off = OpenFoodFactsClient(settings.source_timeout_seconds)
images = ImageStore(settings.image_cache_dir, settings.http_timeout_seconds)
photos = Photos(settings.recipe_image_dir)
apple_http = AppleHttp()
server = Server(None, apple_from(settings, apple_http), photos)
gemini = GeminiClient(
    settings.gemini_api_key, settings.gemini_model, settings.gemini_timeout_seconds, settings.gemini_thinking_level
)
lookup = Lookup(settings, db, zakaz, silpo, varus, off, gemini)


async def _clean_up():
    async def sweep_photos():
        swept = await photos.sweep(await db.recipe_image_ids())
        logger.info(f"🗑️ recipe-image files: {swept}")

    for what, work in (
        ("old misses", lambda: db.delete_old_misses(settings.gemini_neg_cache_days)),
        ("unreachable answers", db.delete_unreachable_answers),
        ("applied changes", server.every_night),
        ("recipe-image files", sweep_photos),
    ):
        try:
            await work()
        except Exception as e:
            logger.warning(f"⚠️ clean-up of {what}: {type(e).__name__} {e}")


async def _clean_up_every_night():
    tz = ZoneInfo("Europe/Kyiv")
    last_clean_up = None
    while True:
        try:
            now = datetime.now(tz)
            in_window = settings.clean_up_start_hour <= now.hour < settings.clean_up_end_hour
            if in_window and last_clean_up != now.date():
                last_clean_up = now.date()
                await _clean_up()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"⚠️ nightly clean-up error: {e}")
        await asyncio.sleep(settings.clean_up_check_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Caloriest API starting...")
    await db.connect()
    server.pool = await connect(settings.database_url)
    images.prepare()
    photos.prepare()
    nights = asyncio.create_task(_clean_up_every_night())
    yield
    nights.cancel()
    await asyncio.gather(nights, return_exceptions=True)
    await zakaz.close()
    await silpo.close()
    await varus.close()
    await off.close()
    await images.close()
    await apple_http.close()
    await server.pool.close()
    await db.close()
    logger.info("👋 Caloriest API stopped")


app = FastAPI(
    title="Caloriest API",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(401)
async def unauthorized(request: Request, refused: HTTPException) -> JSONResponse:
    return JSONResponse({"error": "unauthorized", "detail": refused.detail}, status_code=401)


@app.exception_handler(ClientDisconnect)
async def client_gone(request: Request, gone: ClientDisconnect) -> Response:
    return Response(status_code=499)


@app.exception_handler(DatabaseUnavailable)
async def unavailable(request: Request, outage: DatabaseUnavailable) -> JSONResponse:
    logger.warning(f"⚠️ database unavailable: {outage}")
    return JSONResponse({"error": "unavailable"}, status_code=503)


@app.exception_handler(Refused)
async def refused_session(request: Request, answer: Refused) -> JSONResponse:
    return JSONResponse(answer.body, answer.status)


async def current_session(token: str) -> Session:
    try:
        return await db.session(token)
    except DatabaseUnavailable as outage:
        logger.warning(f"⚠️ database unavailable: {outage}")
        raise Refused(503, "unavailable") from None


async def app_contract(x_caloriest_contract: Optional[str] = Header(None)) -> int:
    given = x_caloriest_contract or ""
    version = int(given) if given.isdecimal() and len(given) <= 9 else 0
    if version < OLDEST:
        raise Refused(426, "app_too_old", oldest=OLDEST)
    return version


def session_token_of(authorization: Optional[str], missing: str) -> str:
    if token := own_token(authorization):
        return token
    raise HTTPException(status_code=401, detail=missing)


async def require_auth(
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
    x_caloriest_contract: Optional[str] = Header(None),
) -> None:
    if not admin_token_matches(x_admin_token, settings.admin_token):
        await app_contract(x_caloriest_contract)
        await current_session(session_token_of(authorization, "unauthorized"))


async def caller_token(authorization: Optional[str] = Header(None), contract: int = Depends(app_contract)) -> str:
    return session_token_of(authorization, "missing_token")


class Writer(NamedTuple):
    user_id: UUID
    token: str


async def current_writer(token: str = Depends(caller_token)) -> Writer:
    return Writer((await current_session(token)).user_id, token)


def require_admin(x_admin_token: Optional[str] = Header(None)) -> None:
    if not admin_token_matches(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(require_admin)])
async def openapi_schema():
    return app.openapi()


@app.get("/docs", include_in_schema=False, dependencies=[Depends(require_admin)])
async def swagger_docs():
    """A browser cannot send the admin header, so the page cannot load the schema and has to contain it."""
    return get_swagger_ui_html(openapi_url="", title="Caloriest API", swagger_ui_parameters={"spec": app.openapi()})


@app.get("/healthz")
async def healthz():
    try:
        await db.count()
        return {"ok": True}
    except Exception as e:
        logger.warning(f"⚠️ not healthy: {str(e) or type(e).__name__}")
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)


@app.get("/v1/status")
async def status():
    return {"service": "caloriest-api", "db": await db.count()}


def _reply(answer: Tuple) -> JSONResponse:
    status_code, body, *headers = answer
    return JSONResponse(body, status_code, *headers)


@app.get("/v1/search", dependencies=[Depends(require_auth)])
async def search(background: BackgroundTasks, q: str = Query(..., min_length=1), page: int = 0):
    return _reply(await lookup.search(q, page, after_reply=background.add_task))


@app.get("/v1/product", dependencies=[Depends(require_auth)])
async def product(slug: str):
    return _reply(await lookup.product(slug))


@app.get("/v1/barcode/{ean}", dependencies=[Depends(require_auth)])
async def barcode(ean: str):
    return _reply(await lookup.barcode(ean))


@app.get("/v1/ai", dependencies=[Depends(require_auth)])
async def ai_lookup(q: str = Query(..., min_length=1)):
    return _reply(await lookup.ai(q))


@app.get("/v1/image/{slug}")
async def product_image(slug: str):
    row = await db.get_product(slug)
    upstream = (row or {}).get("image_url")
    if not upstream:
        return JSONResponse({"found": False}, status_code=404)
    path = await images.get_or_fetch(slug, upstream)
    if not path:
        return JSONResponse({"found": False}, status_code=404)
    return FileResponse(
        path,
        media_type=MEDIA_TYPES.get(path.suffix, "image/jpeg"),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


async def _body(request: Request, limit: int) -> Optional[bytes]:
    """A body as a parameter of the route would be read whole, and before the token is checked."""
    declared = request.headers.get("Content-Length", "")
    if declared.isdecimal() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


async def _recipe_image_path(image_id: str) -> Optional[Path]:
    if not RECIPE_IMAGE_ID.fullmatch(image_id) or not await db.recipe_image_exists(image_id):
        return None
    path = photos.path_for(image_id)
    return path if path.exists() else None


@app.post("/v1/recipe-image")
async def upload_recipe_image(request: Request, writer: Writer = Depends(current_writer)):
    data = await _body(request, settings.recipe_image_max_bytes)
    if not data:
        return JSONResponse({"error": "invalid_size"}, status_code=413)
    if not data.startswith(JPEG_MAGIC):
        return JSONResponse({"error": "jpeg_only"}, status_code=415)
    if await db.count_recipe_images_for_owner(writer.user_id) >= settings.recipe_image_max_per_user:
        return JSONResponse({"error": "image_quota_exceeded"}, status_code=429)
    status, answer = await server.add_photo(writer.token, data)
    if status != 200:
        return JSONResponse(answer, status)
    logger.info(f"📷 recipe-image uploaded bytes={len(data)}")
    return {"id": answer["id"], "url": f"{settings.public_base_url}/v1/recipe-image/{answer['id']}"}


@app.get("/v1/recipe-image/{image_id}")
async def recipe_image(image_id: str):
    path = await _recipe_image_path(image_id)
    if not path:
        return JSONResponse({"found": False}, status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.delete("/v1/recipe-image/{image_id}")
async def delete_recipe_image(image_id: str, writer: Writer = Depends(current_writer)):
    return _answer(await server.delete_photo(writer.token, image_id))


@app.delete("/v1/account")
async def delete_account(token: str = Depends(caller_token)):
    return _answer(await server.delete_account(token))


# From here on the answers are those of app/sync.py, with `code` and not `error`.


def _answer(answer: Tuple[int, dict]) -> Response:
    status, body = answer
    return Response(status_code=204) if status == 204 else JSONResponse(body, status)


async def sync_contract(contract: int = Depends(app_contract)) -> int:
    check_contract(contract)
    return contract


async def session_token(authorization: Optional[str] = Header(None), contract: int = Depends(app_contract)) -> str:
    return own_token(authorization) or ""


async def checked_token(token: str = Depends(session_token), contract: int = Depends(sync_contract)) -> str:
    """Runs before a large body is read, so that nobody without a session can make the service hold one."""
    await current_session(token)
    return token


async def _text(request: Request, limit: int, status: int = 422) -> str:
    body = await _body(request, limit)
    if body is None:
        raise Refused(status, "refused", reason="too_large")
    return body.decode("utf-8", "replace")


@app.post("/v1/changes")
async def change(request: Request, token: str = Depends(checked_token), contract: int = Depends(sync_contract)):
    return _answer(await server.change(token, await _text(request, MAX_CHANGE_BYTES), contract))


@app.get("/v1/data")
async def data(
    epoch: Optional[str] = None,
    knownRevision: Optional[str] = None,
    token: str = Depends(session_token),
    contract: int = Depends(sync_contract),
):
    if knownRevision is not None and not (knownRevision.isdecimal() and len(knownRevision) <= 18):
        raise refused("knownRevision")
    return _answer(await server.data(token, epoch, None if knownRevision is None else int(knownRevision), contract))


@app.post("/v1/data")
async def replace(request: Request, token: str = Depends(checked_token), contract: int = Depends(sync_contract)):
    return _answer(await server.replace(token, await _text(request, MAX_COPY_BYTES, status=413), contract))


@app.post("/v1/recipe-invite")
async def invite(request: Request, token: str = Depends(checked_token)):
    return _answer(await server.invite(token, await _text(request, MAX_INVITE_BYTES)))


@app.get("/v1/recipe-invite/{invite_token}")
async def invitation(invite_token: str, token: str = Depends(checked_token), contract: int = Depends(sync_contract)):
    return _answer(await server.invitation(token, invite_token, contract))


@app.post("/v1/recipe-invite/{invite_token}/accept")
async def accept_invitation(invite_token: str, token: str = Depends(checked_token)):
    return _answer(await server.accept(token, invite_token))


async def _proof(request: Request) -> Tuple[Tuple[str, str, str], dict]:
    asked = parse(await _text(request, MAX_SIGN_IN_BYTES, status=413), MAX_SIGN_IN_BYTES)
    proof = tuple(asked.get(name) for name in ("identityToken", "code", "nonce")) if isinstance(asked, dict) else ()
    if not proof or not all(isinstance(part, str) for part in proof):
        raise refused("envelope")
    return proof, asked


@app.post("/v1/session", dependencies=[Depends(app_contract)])
async def sign_in(request: Request):
    proof, asked = await _proof(request)
    return _answer(await server.sign_in(proof, asked.get("localUser")))


@app.post("/v1/session/confirm")
async def confirm(request: Request, token: str = Depends(session_token)):
    proof, _ = await _proof(request)
    return _answer(await server.confirm(token, proof))


@app.delete("/v1/session")
async def sign_out(token: str = Depends(session_token)):
    return _answer(await server.sign_out(token))


@app.get("/.well-known/apple-app-site-association")
async def apple_app_site_association():
    return JSONResponse(APPLE_APP_SITE_ASSOCIATION, media_type="application/json")


@app.get("/r/{token}", response_class=HTMLResponse)
async def recipe_share_landing(token: str):
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Caloriest recipe</title>
<style>
  body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
    font-family:-apple-system,system-ui,sans-serif;background:#0b0b0c;color:#f5f5f7;text-align:center}
  .card{padding:32px;max-width:340px}
  h1{font-size:22px;margin:0 0 8px}
  p{color:#9b9b9f;font-size:15px;line-height:1.4;margin:0 0 24px}
  a{display:inline-block;background:#ff7a00;color:#fff;text-decoration:none;
    font-weight:600;padding:14px 22px;border-radius:14px}
</style></head>
<body><div class="card">
  <h1>Open in Caloriest</h1>
  <p>This is a shared recipe. Open it in the Caloriest app.</p>
  <a href="https://apps.apple.com/app/caloriest">Get Caloriest</a>
</div></body></html>"""
