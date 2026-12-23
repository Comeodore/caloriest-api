import asyncio
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo

import asyncpg
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

from app.apple_client import AppleHttp, apple_from
from app.auth import admin_token_matches, verify_bearer, verify_bearer_session, verify_request_auth
from app.config import get_settings
from app.db import Database, DatabaseUnavailable, Owner
from app.emoji_backfill import EmojiBackfiller
from app.firestore_client import FirestoreClient
from app.gemini import GeminiClient
from app.image_backfill import ImageBackfiller
from app.images import JPEG_MAGIC, MEDIA_TYPES, ImageStore
from app.lookup import Lookup, for_contract
from app.off import OpenFoodFactsClient
from app.photos import Photos
from app.sessions import Refused, Session, own_token
from app.shares import RecipeShare, parse_share
from app.silpo import SilpoClient
from app.sync import MAX_CHANGE_BYTES, MAX_COPY_BYTES, Server, check_contract, connect, parse, refused
from app.tables import OLDEST
from app.varus import VarusClient
from app.zakaz import ZakazClient

SHARE_TTL_DAYS = 30
NEW_CONTRACT = re.compile(r"[2-9]|[1-9][0-9]{1,3}")
RECENT_SIGN_IN_SECONDS = 10 * 60
MAX_SIGN_IN_BYTES = 64 * 1024
REAUTH_REQUIRED = "reauth_required"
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
lookup = Lookup(settings, db, zakaz, silpo, varus, off, gemini)
firestore_client = FirestoreClient(settings.firebase_project_id)
emoji_gemini = (
    GeminiClient(settings.gemini_api_key, settings.backfill_gemini_model, settings.gemini_timeout_seconds)
    if settings.backfill_gemini_model
    else gemini
)
image_backfiller = ImageBackfiller(
    firestore_client,
    zakaz,
    silpo,
    db,
    public_base_url=settings.public_base_url,
)
backfiller = EmojiBackfiller(
    firestore_client,
    emoji_gemini,
    collections=[c.strip() for c in settings.backfill_collections.split(",") if c.strip()],
    delay_seconds=settings.backfill_delay_seconds,
    max_per_run=settings.backfill_max_per_run,
)


async def _clean_up():
    """Once a night. One that fails does not keep the others from their work."""
    async def sweep_photos():
        swept = await photos.sweep(await db.recipe_image_ids())
        logger.info(f"🗑️ recipe-image files: {swept}")

    for what, work in (
        ("old misses", lambda: db.delete_old_misses(settings.gemini_neg_cache_days)),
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
            if in_window and last_run_date != now.date() and not backfiller.running:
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
    firestore_client.connect()
    scheduler_task = asyncio.create_task(_emoji_scheduler())
    yield
    scheduler_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass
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
    error = refused.detail if refused.detail == REAUTH_REQUIRED else "unauthorized"
    return JSONResponse({"error": error, "detail": refused.detail}, status_code=401)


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
    """What a session of ours hears, on every route. The answers to a Firebase token stay as installed apps read them."""
    return JSONResponse(answer.body, answer.status)


async def current_session(token: str) -> Session:
    try:
        return await db.session(token)
    except DatabaseUnavailable as outage:
        logger.warning(f"⚠️ database unavailable: {outage}")
        raise Refused(503, "unavailable") from None


# The check of a Firebase token can download Google's keys, so it runs in a thread.


async def require_auth(
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    if own_token(authorization) and not admin_token_matches(x_admin_token, settings.admin_token):
        await current_session(own_token(authorization))
        return
    await asyncio.to_thread(
        verify_request_auth, authorization, x_admin_token, settings.firebase_project_id, settings.admin_token
    )


class AccountMoved(Exception):
    """An old build of the app, and a user whose data was imported from Firebase."""


@app.exception_handler(AccountMoved)
async def account_moved(request: Request, moved: AccountMoved) -> JSONResponse:
    return JSONResponse({"error": "account_moved", "detail": "this account has moved, update the app"}, status_code=409)


async def has_moved(uid: str) -> bool:
    """Named in MOVED_UIDS, which is set before the last export: from then on the export is the truth. Or imported."""
    return uid in settings.moved_uids.replace(",", " ").split() or await db.has_moved(uid)


class Writer(NamedTuple):
    owner: Owner
    token: Optional[str] = None  # of a session of ours; None for an old build with a Firebase token


async def current_writer(authorization: Optional[str] = Header(None)) -> Writer:
    """For every route that changes something of the caller."""
    if token := own_token(authorization):
        return Writer((await current_session(token)).user_id, token)
    uid = await asyncio.to_thread(verify_bearer, authorization, settings.firebase_project_id)
    if await has_moved(uid):
        raise AccountMoved
    return Writer(uid)


def user_signed_in_recently(authorization: Optional[str]) -> str:
    uid, signed_in_at = verify_bearer_session(authorization, settings.firebase_project_id)
    if time.time() - signed_in_at > RECENT_SIGN_IN_SECONDS:
        raise HTTPException(status_code=401, detail=REAUTH_REQUIRED)
    return uid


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
async def force_emoji_backfill(background: BackgroundTasks, force: bool = False, delay: float = 0):
    if backfiller.running:
        return JSONResponse({"status": "already_running"}, status_code=409)
    if not firestore_client.enabled:
        return JSONResponse({"status": "firestore_unavailable"}, status_code=503)
    background.add_task(backfiller.run, reason="forced", force=force, delay_override=(delay or None))
    logger.info(f"🎨 emoji backfill triggered via API (force={force}, delay={delay})")
    return {"status": "started", "force": force, "delay": delay or None}


@app.post("/v1/backfill/images", dependencies=[Depends(require_admin)])
async def force_image_backfill(background: BackgroundTasks):
    if image_backfiller.running:
        return JSONResponse({"status": "already_running"}, status_code=409)
    if not firestore_client.enabled:
        return JSONResponse({"status": "firestore_unavailable"}, status_code=503)
    background.add_task(image_backfiller.run, reason="forced")
    logger.info("🖼️ image backfill triggered via API")
    return {"status": "started"}


@app.get("/v1/backfill/images/status", dependencies=[Depends(require_admin)])
async def image_backfill_status():
    return {
        "running": image_backfiller.running,
        "firestore_enabled": firestore_client.enabled,
        "last_summary": image_backfiller.last_summary,
    }


@app.get("/v1/backfill/emoji/status", dependencies=[Depends(require_admin)])
async def emoji_backfill_status():
    return {
        "running": backfiller.running,
        "firestore_enabled": firestore_client.enabled,
        "last_summary": backfiller.last_summary,
    }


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
    await db.create_share(token, writer.owner, share.v, json.dumps({"v": share.v, "d": share.d}), expires_at)
    logger.info(f"📤 recipe-share created dishes={len(share.d)} bytes={len(data)}")
    return {"token": token}


@app.get("/v1/recipe-share/{token}")
async def get_recipe_share(token: str):
    row = await db.get_share(token)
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
    deleted = await db.delete_shares_for_owner(writer.owner)
    logger.info(f"🗑️ recipe-shares purged count={deleted}")
    return {"deleted": deleted}


async def _add_recipe_image(writer: Writer, data: bytes, how: str):
    """Keeps the photo as one more of the user's, within the quota."""
    count = await db.count_recipe_images_for_owner(writer.owner)
    if count >= settings.recipe_image_max_per_user:
        return JSONResponse({"error": "image_quota_exceeded"}, status_code=429)
    if writer.token:
        status, answer = await server.add_photo(writer.token, data)
        if status != 200:
            return JSONResponse(answer, status)
        image_id = answer["id"]
    else:
        image_id = secrets.token_urlsafe(16)
        await photos.write(image_id, data)
        try:
            await db.create_recipe_image(image_id, writer.owner, len(data))
        except Exception:
            await photos.remove([image_id])
            raise
    logger.info(f"📷 recipe-image {how} bytes={len(data)}")
    return {"id": image_id, "url": f"{settings.public_base_url}/v1/recipe-image/{image_id}"}


async def _delete_recipe_images_of(owner: Owner) -> int:
    """The rows go first: the database refuses a photo that a recipe still shows, and then no file may be gone."""
    ids = await db.delete_recipe_images_of_owner(owner)
    await photos.remove(ids)
    return len(ids)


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
    if writer.token:
        return _answer(await server.delete_photo(writer.token, image_id))
    if not RECIPE_IMAGE_ID.fullmatch(image_id):
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    deleted = await db.delete_recipe_image(image_id, writer.owner)
    if deleted:
        await photos.remove([image_id])
        logger.info("🗑️ recipe-image deleted")
    return {"deleted": deleted}


@app.delete("/v1/recipe-image")
async def delete_owned_recipe_images(writer: Writer = Depends(current_writer)):
    try:
        deleted = await _delete_recipe_images_of(writer.owner)
    except asyncpg.ForeignKeyViolationError:
        raise Refused(409, "photo_in_use") from None
    logger.info(f"🗑️ recipe-images purged count={deleted}")
    return {"deleted": deleted}


@app.delete("/v1/account")
async def delete_account(authorization: Optional[str] = Header(None)):
    """An account of ours, or everything of a Firebase user but the sign-in itself, which the old app deletes last. Safe to
    repeat."""
    if token := own_token(authorization):
        return _answer(await server.delete_account(token))
    uid = await asyncio.to_thread(user_signed_in_recently, authorization)
    try:
        async with asyncio.timeout(settings.account_timeout_seconds):
            if await has_moved(uid):
                # 503 and not 409: the installed app takes every answer but 200 and 503 for "this server cannot do it",
                # erases the account in Firestore by itself and removes the sign-in.
                return JSONResponse({"error": "account_moved", "detail": "this account has moved, update the app"}, status_code=503)
            documents = await asyncio.to_thread(firestore_client.delete_user, uid)
            await photos.remove(await db.erase_trial_copy(uid))
            images_deleted = await _delete_recipe_images_of(uid)
            shares = await db.delete_shares_for_owner(uid)
    except Exception as e:
        logger.warning(f"⚠️ account deletion incomplete: {type(e).__name__}")  # its text can name the user
        return JSONResponse({"error": "deletion_incomplete"}, status_code=503)
    logger.info(f"🗑️ account deleted documents={documents} photos={images_deleted} shares={shares}")
    return {"deleted": True}


# -- the accounts and the sync of the new app. The answers are those of app/sync.py, `code` and not `error`. -------------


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
  <p>This is a shared recipe. Open it in the Caloriest app to add it to your library.</p>
  <a href="https://apps.apple.com/app/caloriest">Get Caloriest</a>
</div></body></html>"""
