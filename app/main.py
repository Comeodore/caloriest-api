import asyncio
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

from app.apple_client import AppleHttp, apple_from
from app.auth import admin_token_matches
from app.backfill import EmojiBackfiller
from app.config import get_settings
from app.db import Database, DatabaseUnavailable
from app.emoji import Picker
from app.gemini import GeminiClient
from app.images import JPEG_MAGIC, MEDIA_TYPES, ImageStore
from app.lookup import Lookup, for_contract
from app.off import OpenFoodFactsClient
from app.photos import Photos
from app.sessions import Refused, Session, own_token
from app.shares import RecipeShare, parse_share
from app.silpo import SilpoClient
from app.sync import MAX_CHANGE_BYTES, MAX_COPY_BYTES, MAX_INVITE_BYTES, Server, check_contract, connect, parse, refused
from app.tables import OLDEST
from app.varus import VarusClient
from app.zakaz import ZakazClient

SHARE_TTL_DAYS = 30
NEW_CONTRACT = re.compile(r"[2-9]|[1-9][0-9]{1,3}")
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
server = Server(None, apple_from(settings, apple_http), photos)  # its connections come with the start
gemini = GeminiClient(
    settings.gemini_api_key, settings.gemini_model, settings.gemini_timeout_seconds, settings.gemini_thinking_level
)
emoji_gemini = (
    GeminiClient(settings.gemini_api_key, settings.backfill_gemini_model, settings.gemini_timeout_seconds)
    if settings.backfill_gemini_model
    else gemini
)
picker = Picker(db, emoji_gemini)
lookup = Lookup(settings, db, zakaz, silpo, varus, off, gemini, picker)
backfiller = EmojiBackfiller(
    server,
    picker,
    delay_seconds=settings.backfill_delay_seconds,
    max_per_run=settings.backfill_max_per_run,
    after_change_seconds=settings.backfill_after_change_seconds,
)


async def _clean_up():
    """Once a night. One that fails does not keep the others from their work."""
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


async def _emoji_scheduler():
    tz = ZoneInfo("Europe/Kyiv")
    last_run_date = last_clean_up = None
    while True:
        try:
            now = datetime.now(tz)
            in_window = settings.backfill_start_hour <= now.hour < settings.backfill_end_hour
            if in_window and last_clean_up != now.date():
                last_clean_up = now.date()
                await _clean_up()
            if settings.backfill_enabled and in_window and last_run_date != now.date() and not backfiller.running:
                last_run_date = now.date()
                logger.info(f"🌙 emoji backfill window ({now:%H:%M}) — starting")
                await backfiller.run(reason="scheduled")
            try:
                purged = await db.delete_expired_shares()
                if purged:
                    logger.info(f"🗑️ expired recipe-shares purged: {purged}")
            except Exception as e:
                logger.warning(f"⚠️ recipe-share cleanup error: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"⚠️ emoji scheduler error: {e}")
        await asyncio.sleep(settings.backfill_check_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Caloriest API starting...")
    await db.connect()
    server.pool = await connect(settings.database_url)
    images.prepare()
    photos.prepare()
    tasks = [asyncio.create_task(_emoji_scheduler())]
    if settings.backfill_enabled:
        server.food_changed = backfiller.changed
        tasks.append(asyncio.create_task(backfiller.work()))
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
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
    """A phone that left in the middle of its request. Nothing was written, and it will ask again."""
    return Response(status_code=499)


@app.exception_handler(DatabaseUnavailable)
async def unavailable(request: Request, outage: DatabaseUnavailable) -> JSONResponse:
    logger.warning(f"⚠️ database unavailable: {outage}")
    return JSONResponse({"error": "unavailable"}, status_code=503)


@app.exception_handler(Refused)
async def refused_session(request: Request, answer: Refused) -> JSONResponse:
    """What a session hears, on every route."""
    return JSONResponse(answer.body, answer.status)


async def current_session(token: str) -> Session:
    try:
        return await db.session(token)
    except DatabaseUnavailable as outage:
        logger.warning(f"⚠️ database unavailable: {outage}")
        raise Refused(503, "unavailable") from None


def session_token_of(authorization: Optional[str], missing: str) -> str:
    """The session token of the header. Any other bearer token is of a build of the app from before December 2026, which
    signed in elsewhere: it hears on every route what an old contract hears from the sync, update the app."""
    if token := own_token(authorization):
        return token
    scheme, _, other = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and other.strip():
        raise Refused(426, "app_too_old", oldest=OLDEST)
    raise HTTPException(status_code=401, detail=missing)


async def require_auth(
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    if not admin_token_matches(x_admin_token, settings.admin_token):
        await current_session(session_token_of(authorization, "unauthorized"))


async def caller_token(authorization: Optional[str] = Header(None)) -> str:
    return session_token_of(authorization, "missing_token")


class Writer(NamedTuple):
    user_id: UUID
    token: str


async def current_writer(token: str = Depends(caller_token)) -> Writer:
    """For every route that changes something of the caller."""
    return Writer((await current_session(token)).user_id, token)


def require_admin(x_admin_token: Optional[str] = Header(None)) -> None:
    if not admin_token_matches(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(require_admin)])
async def openapi_schema():
    return app.openapi()


@app.get("/docs", include_in_schema=False, dependencies=[Depends(require_admin)])
async def swagger_docs():
    """A page to save and open: a browser cannot send the header, so the schema comes with the page."""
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


async def contract(x_caloriest_contract: Optional[str] = Header(None)) -> int:
    """The API contract the app was built for. Apps installed before contract 2 send no header."""
    return 2 if NEW_CONTRACT.fullmatch(x_caloriest_contract or "") else 1


def _reply(answer: Tuple, contract: int) -> JSONResponse:
    status_code, body, *headers = answer
    return JSONResponse(for_contract(contract, body), status_code, *headers)


@app.get("/v1/search", dependencies=[Depends(require_auth)])
async def search(
    background: BackgroundTasks, q: str = Query(..., min_length=1), page: int = 0, contract: int = Depends(contract)
):
    return _reply(await lookup.search(q, page, contract, after_reply=background.add_task), contract)


@app.get("/v1/product", dependencies=[Depends(require_auth)])
async def product(slug: str, contract: int = Depends(contract)):
    return _reply(await lookup.product(slug, contract), contract)


@app.get("/v1/barcode/{ean}", dependencies=[Depends(require_auth)])
async def barcode(ean: str, contract: int = Depends(contract)):
    return _reply(await lookup.barcode(ean, contract), contract)


@app.get("/v1/ai", dependencies=[Depends(require_auth)])
async def ai_lookup(q: str = Query(..., min_length=1), refresh: bool = False, contract: int = Depends(contract)):
    return _reply(await lookup.ai(q, refresh), contract)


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


@app.post("/v1/backfill/emoji", dependencies=[Depends(require_admin)])
async def force_emoji_backfill(background: BackgroundTasks, force: bool = False, delay: float = 0, dry_run: bool = False):
    if backfiller.running:
        return JSONResponse({"status": "already_running"}, status_code=409)
    background.add_task(backfiller.run, reason="forced", force=force, delay_override=(delay or None), dry_run=dry_run)
    logger.info(f"🎨 emoji backfill triggered via API (force={force}, dry_run={dry_run}, delay={delay})")
    return {"status": "started", "force": force, "dry_run": dry_run, "delay": delay or None}


@app.get("/v1/backfill/emoji/status", dependencies=[Depends(require_admin)])
async def emoji_backfill_status():
    return {"running": backfiller.running, "waiting": backfiller.waiting, "last_summary": backfiller.last_summary}


async def _body(request: Request, limit: int) -> Optional[bytes]:
    """The body, or None as soon as it is known to be over the limit. A body as a parameter of the route would be read
    whole, and before the token is checked."""
    declared = request.headers.get("Content-Length", "")
    if declared.isdecimal() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


SHARE_SCHEMA = {"requestBody": {"content": {"application/json": {"schema": RecipeShare.model_json_schema()}}}}


@app.post("/v1/recipe-share", openapi_extra=SHARE_SCHEMA)
async def create_recipe_share(request: Request, writer: Writer = Depends(current_writer)):
    data = await _body(request, settings.recipe_share_max_bytes)
    if data is None:
        return JSONResponse({"error": "payload_too_large"}, status_code=413)
    try:
        share = parse_share(data)
    except ValueError:
        return JSONResponse({"error": "invalid_payload"}, status_code=400)
    if share.v != 1:
        return JSONResponse({"error": "unsupported_version"}, status_code=400)
    token = secrets.token_urlsafe(16)
    expires_at = datetime.now(timezone.utc) + timedelta(days=SHARE_TTL_DAYS)
    await db.create_share(token, writer.user_id, share.v, json.dumps({"v": share.v, "d": share.d}), expires_at)
    logger.info(f"📤 recipe-share created dishes={len(share.d)} bytes={len(data)}")
    return {"token": token}


@app.get("/v1/recipe-share/{token}")
async def get_recipe_share(token: str):
    """The snapshots of builds that speak contract 2. For a link of a newer one such a build says "Update Caloriest"."""
    row = await db.get_share(token)
    if not row and await db.invite_exists(token):
        return {"v": 2, "d": []}
    if not row:
        return JSONResponse({"found": False}, status_code=404)
    if row["expires_at"] <= datetime.now(timezone.utc):
        return JSONResponse({"found": False, "reason": "expired"}, status_code=410)
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return payload


@app.delete("/v1/recipe-share")
async def delete_owned_recipe_shares(writer: Writer = Depends(current_writer)):
    deleted = await db.delete_shares_for_owner(writer.user_id)
    logger.info(f"🗑️ recipe-shares purged count={deleted}")
    return {"deleted": deleted}


async def _add_recipe_image(writer: Writer, data: bytes, how: str):
    """Keeps the photo as one more of the user's, within the quota."""
    count = await db.count_recipe_images_for_owner(writer.user_id)
    if count >= settings.recipe_image_max_per_user:
        return JSONResponse({"error": "image_quota_exceeded"}, status_code=429)
    status, answer = await server.add_photo(writer.token, data)
    if status != 200:
        return JSONResponse(answer, status)
    logger.info(f"📷 recipe-image {how} bytes={len(data)}")
    return {"id": answer["id"], "url": f"{settings.public_base_url}/v1/recipe-image/{answer['id']}"}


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
    return await _add_recipe_image(writer, data, "uploaded")


@app.post("/v1/recipe-image/{image_id}/copy")
async def copy_recipe_image(image_id: str, writer: Writer = Depends(current_writer)):
    """A copy of any photo for the caller, so that an imported recipe keeps its photo when the original is deleted."""
    path = await _recipe_image_path(image_id)
    if not path:
        return JSONResponse({"found": False}, status_code=404)
    return await _add_recipe_image(writer, path.read_bytes(), "copied")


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


@app.delete("/v1/recipe-image")
async def delete_owned_recipe_images(writer: Writer = Depends(current_writer)):
    """The rows go first: the database refuses a photo that a recipe still shows, and then no file may be gone."""
    try:
        ids = await db.delete_recipe_images_of_owner(writer.user_id)
    except asyncpg.ForeignKeyViolationError:
        raise Refused(409, "photo_in_use") from None
    await photos.remove(ids)
    logger.info(f"🗑️ recipe-images purged count={len(ids)}")
    return {"deleted": len(ids)}


@app.delete("/v1/account")
async def delete_account(token: str = Depends(caller_token)):
    return _answer(await server.delete_account(token))


# -- the accounts and the sync. The answers are those of app/sync.py, `code` and not `error`. ---------------------------


def _answer(answer: Tuple[int, dict]) -> Response:
    status, body = answer
    return Response(status_code=204) if status == 204 else JSONResponse(body, status)


async def sync_contract(x_caloriest_contract: Optional[str] = Header(None)) -> int:
    given = x_caloriest_contract or ""
    version = int(given) if given.isdecimal() and len(given) <= 9 else OLDEST  # the first version that has these routes
    check_contract(version)
    return version


async def session_token(authorization: Optional[str] = Header(None)) -> str:
    return own_token(authorization) or ""


async def checked_token(token: str = Depends(session_token), contract: int = Depends(sync_contract)) -> str:
    """Before a large body is read, so that nobody without a session can make the service hold one."""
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


@app.post("/v1/session")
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
