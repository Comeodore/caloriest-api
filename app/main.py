import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from app.auth import verify_bearer, verify_request_auth
from app.config import get_settings
from app.db import Database
from app.emoji_backfill import EmojiBackfiller
from app.firestore_client import FirestoreClient
from app.gemini import GeminiClient, make_slug
from app.text import strip_brand_from_name
from app.tk import TKClient

SHARE_TTL_DAYS = 30
MAX_SHARE_DISHES = 15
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


class RecipeShareIn(BaseModel):
    v: int
    d: list

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

settings = get_settings()
db = Database(settings.database_url)
tk = TKClient(settings.http_timeout_seconds)
gemini = GeminiClient(settings.gemini_api_key, settings.gemini_model)
firestore_client = FirestoreClient(settings.firebase_project_id)
emoji_gemini = (
    GeminiClient(settings.gemini_api_key, settings.backfill_gemini_model)
    if settings.backfill_gemini_model
    else gemini
)
backfiller = EmojiBackfiller(
    firestore_client,
    emoji_gemini,
    collections=[c.strip() for c in settings.backfill_collections.split(",") if c.strip()],
    delay_seconds=settings.backfill_delay_seconds,
    max_per_run=settings.backfill_max_per_run,
)


async def _emoji_scheduler():
    tz = ZoneInfo("Europe/Kyiv")
    last_run_date = None
    while True:
        try:
            now = datetime.now(tz)
            in_window = settings.backfill_start_hour <= now.hour < settings.backfill_end_hour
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
    logger.info("🚀 TK proxy starting...")
    await db.connect()
    firestore_client.connect()
    scheduler_task = asyncio.create_task(_emoji_scheduler())
    yield
    scheduler_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass
    await tk.close()
    await db.close()
    logger.info("👋 TK proxy stopped")


app = FastAPI(
    title="TK Food Proxy",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def require_auth(
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
) -> None:
    verify_request_auth(authorization, x_admin_token, settings.firebase_project_id, settings.admin_token)


@app.get("/openapi.json", include_in_schema=False)
async def openapi_schema(token: Optional[str] = Query(None)):
    if not _check_admin(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return app.openapi()


@app.get("/docs", include_in_schema=False)
async def swagger_docs(token: Optional[str] = Query(None)):
    if not _check_admin(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return get_swagger_ui_html(openapi_url=f"/openapi.json?token={token}", title="TK Food Proxy")


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _coerce_is_liquid(is_liquid, unit):
    u = (unit or "").strip().lower()
    if u in ("мл", "ml", "л", "l"):
        return True
    if u in ("г", "g", "гр", "кг", "kg"):
        return False
    return is_liquid


def _search_item(e: dict) -> dict:
    return {
        "id": e.get("id"),
        "slug": e.get("url"),
        "name": strip_brand_from_name(e.get("title"), e.get("brandName")),
        "brand": e.get("brandName"),
        "kcal100": _num(e.get("value")),
        "unit": e.get("unit"),
        "isLiquid": _coerce_is_liquid(e.get("isLiquid"), e.get("unit")),
        "hasImage": e.get("hasImage"),
    }


def _product_payload(row: dict, cached: bool, found: bool = True, barcode: Optional[str] = None) -> dict:
    return {
        "found": found,
        "cached": cached,
        "source": "tk",
        "barcode": barcode if barcode is not None else row.get("barcode"),
        "slug": row.get("slug"),
        "name": strip_brand_from_name(row.get("name"), row.get("brand")),
        "brand": row.get("brand"),
        "isLiquid": _coerce_is_liquid(row.get("is_liquid"), row.get("unit")),
        "unit": row.get("unit"),
        "defaultServingG": row.get("default_serving_g"),
        "servingName": row.get("serving_name"),
        "emoji": row.get("emoji"),
        "per100g": {
            "kcal": row.get("kcal"),
            "protein": row.get("protein"),
            "fat": row.get("fat"),
            "carbs": row.get("carbs"),
        },
    }


async def _liquid_meta(slug: str, query: Optional[str]) -> tuple:
    q = (query or slug.replace("-", " ")).strip()
    try:
        arr = await tk.autocomplete(q)
        item = next((e for e in arr if e.get("url") == slug), None)
        if item:
            return item.get("isLiquid"), item.get("unit")
    except Exception as e:
        logger.warning(f"⚠️ liquid_meta '{slug}' error: {e}")
    return None, None


def _gemini_payload(row: dict, query: str, cached: bool) -> dict:
    return {
        "found": True,
        "cached": cached,
        "source": "gemini",
        "query": query,
        "barcode": row.get("barcode"),
        "slug": row.get("slug"),
        "name": row.get("name"),
        "brand": row.get("brand"),
        "isLiquid": _coerce_is_liquid(row.get("is_liquid"), row.get("unit")),
        "unit": row.get("unit"),
        "defaultServingG": row.get("default_serving_g"),
        "servingName": row.get("serving_name"),
        "emoji": row.get("emoji"),
        "per100g": {
            "kcal": row.get("kcal"),
            "protein": row.get("protein"),
            "fat": row.get("fat"),
            "carbs": row.get("carbs"),
        },
    }


@app.get("/healthz")
async def healthz():
    try:
        await db.count()
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=503)


@app.get("/v1/status")
async def status():
    return {"service": "tk-food-proxy", "db": await db.count()}


@app.get("/v1/search", dependencies=[Depends(require_auth)])
async def search(q: str = Query(..., min_length=1), page: int = 0):
    arr = await tk.autocomplete(q.strip(), page=page)
    items = [_search_item(e) for e in arr if e.get("url")]
    return {"query": q, "page": page, "count": len(items), "items": items}


@app.get("/v1/product", dependencies=[Depends(require_auth)])
async def product(slug: str, name: Optional[str] = None, brand: Optional[str] = None):
    row = await db.get_product(slug)
    if row:
        if row.get("is_liquid") is None:
            is_liquid, unit = await _liquid_meta(slug, name or row.get("name"))
            if is_liquid is not None or unit is not None:
                row = await db.upsert_product(
                    slug, row.get("name"), row.get("brand"),
                    row.get("kcal"), row.get("protein"), row.get("fat"), row.get("carbs"),
                    barcode=row.get("barcode"), is_liquid=is_liquid, unit=unit,
                )
        return _product_payload(row, cached=True)

    detail = await tk.fetch_detail(slug)
    if not detail or detail.get("kcal") is None:
        return JSONResponse({"found": False, "slug": slug, "reason": "no_macros"}, status_code=404)

    is_liquid, unit = await _liquid_meta(slug, name or detail.get("name"))
    row = await db.upsert_product(
        slug, name or detail.get("name"), brand,
        detail.get("kcal"), detail.get("protein"), detail.get("fat"), detail.get("carbs"),
        is_liquid=is_liquid, unit=unit,
    )
    return _product_payload(row, cached=False)


@app.get("/v1/barcode/{ean}", dependencies=[Depends(require_auth)])
async def barcode(ean: str):
    row = await db.get_by_barcode(ean)
    if row:
        if row.get("is_liquid") is None:
            is_liquid, unit = await _liquid_meta(row.get("slug"), row.get("name"))
            if is_liquid is not None or unit is not None:
                row = await db.upsert_product(
                    row.get("slug"), row.get("name"), row.get("brand"),
                    row.get("kcal"), row.get("protein"), row.get("fat"), row.get("carbs"),
                    barcode=ean, is_liquid=is_liquid, unit=unit,
                )
        return _product_payload(row, cached=True, barcode=ean)

    arr = await tk.autocomplete(ean)
    top = next((e for e in arr if e.get("url")), None)
    if not top:
        return JSONResponse({"found": False, "barcode": ean}, status_code=404)

    slug = top["url"]
    name = top.get("title")
    brand = top.get("brandName")
    is_liquid = top.get("isLiquid")
    unit = top.get("unit")

    row = await db.get_product(slug)
    if row:
        row = await db.upsert_product(
            slug, name, brand, row.get("kcal"), row.get("protein"),
            row.get("fat"), row.get("carbs"), barcode=ean,
            is_liquid=is_liquid, unit=unit,
        )
        return _product_payload(row, cached=True, barcode=ean)

    detail = await tk.fetch_detail(slug)
    if not detail or detail.get("kcal") is None:
        return JSONResponse({"found": False, "barcode": ean, "slug": slug, "reason": "no_macros"}, status_code=404)

    row = await db.upsert_product(
        slug, name or detail.get("name"), brand,
        detail.get("kcal"), detail.get("protein"), detail.get("fat"), detail.get("carbs"),
        barcode=ean, is_liquid=is_liquid, unit=unit,
    )
    return _product_payload(row, cached=False, barcode=ean)


@app.get("/v1/ai", dependencies=[Depends(require_auth)])
async def ai_lookup(q: str = Query(..., min_length=1)):
    if not gemini.enabled:
        return JSONResponse({"found": False, "query": q, "reason": "ai_disabled"}, status_code=503)

    qn = q.strip().lower()
    if not qn:
        return JSONResponse({"found": False, "query": q, "reason": "empty_query"}, status_code=400)

    alias = await db.get_query_alias(qn)
    if alias and alias["found"] and alias["slug"]:
        row = await db.get_product(alias["slug"])
        if row:
            return _gemini_payload(row, q, cached=True)

    try:
        data = await gemini.lookup(q)
    except Exception as e:
        msg = str(e)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            logger.warning(f"⚠️ gemini '{q}' rate-limited")
            return JSONResponse({"found": False, "query": q, "reason": "ai_rate_limited"}, status_code=429)
        logger.warning(f"⚠️ gemini '{q}' error: {e}")
        return JSONResponse({"found": False, "query": q, "reason": "ai_error"}, status_code=502)

    if not data.get("found") or _num(data.get("calories")) is None:
        return JSONResponse({"found": False, "query": q, "reason": "no_macros"}, status_code=404)

    is_liquid = bool(data.get("is_liquid"))
    slug = make_slug(data.get("brand"), data.get("product_name"))
    row = await db.upsert_product(
        slug,
        data.get("product_name"),
        data.get("brand"),
        _num(data.get("calories")),
        _num(data.get("protein")),
        _num(data.get("fat")),
        _num(data.get("carbs")),
        is_liquid=is_liquid,
        unit="ml" if is_liquid else "g",
        source="gemini",
        default_serving_g=_num(data.get("serving_g")),
        serving_name=data.get("serving_name"),
        emoji=data.get("emoji"),
    )
    await db.set_query_alias(qn, slug, found=True)
    return _gemini_payload(row, q, cached=False)


def _check_admin(token: Optional[str]) -> bool:
    return bool(settings.admin_token) and token == settings.admin_token


@app.post("/v1/backfill/emoji")
async def force_emoji_backfill(
    background: BackgroundTasks,
    x_admin_token: Optional[str] = Header(None),
    force: bool = False,
    delay: float = 0,
):
    if not _check_admin(x_admin_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if backfiller.running:
        return JSONResponse({"status": "already_running"}, status_code=409)
    if not firestore_client.enabled:
        return JSONResponse({"status": "firestore_unavailable"}, status_code=503)
    background.add_task(backfiller.run, reason="forced", force=force, delay_override=(delay or None))
    logger.info(f"🎨 emoji backfill triggered via API (force={force}, delay={delay})")
    return {"status": "started", "force": force, "delay": delay or None}


@app.get("/v1/backfill/emoji/status")
async def emoji_backfill_status(x_admin_token: Optional[str] = Header(None)):
    if not _check_admin(x_admin_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {
        "running": backfiller.running,
        "firestore_enabled": firestore_client.enabled,
        "last_summary": backfiller.last_summary,
    }


@app.post("/v1/recipe-share")
async def create_recipe_share(body: RecipeShareIn, authorization: Optional[str] = Header(None)):
    uid = verify_bearer(authorization, settings.firebase_project_id)
    if body.v != 1:
        return JSONResponse({"error": "unsupported_version"}, status_code=400)
    if not isinstance(body.d, list) or not (1 <= len(body.d) <= MAX_SHARE_DISHES):
        return JSONResponse({"error": "invalid_payload"}, status_code=400)
    token = secrets.token_urlsafe(16)
    expires_at = datetime.now(timezone.utc) + timedelta(days=SHARE_TTL_DAYS)
    await db.create_share(token, uid, body.v, json.dumps({"v": body.v, "d": body.d}), expires_at)
    logger.info(f"📤 recipe-share created token={token} owner={uid} dishes={len(body.d)}")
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
async def delete_owned_recipe_shares(authorization: Optional[str] = Header(None)):
    uid = verify_bearer(authorization, settings.firebase_project_id)
    deleted = await db.delete_shares_for_owner(uid)
    logger.info(f"🗑️ recipe-shares purged owner={uid} count={deleted}")
    return {"deleted": deleted}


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
