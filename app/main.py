import asyncio
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from app.auth import verify_bearer, verify_request_auth
from app.config import get_settings
from app.db import Database
from app.emoji_backfill import EmojiBackfiller
from app.firestore_client import FirestoreClient
from app.gemini import GeminiClient, make_slug
from app.image_backfill import ImageBackfiller
from app.images import JPEG_MAGIC, MEDIA_TYPES, ImageStore, RecipeImageStore
from app.merge import merge_results
from app.nutrition import alcohol_limit, macros_consistent, resolve_zero_macro
from app.off import OpenFoodFactsClient
from app.silpo import SilpoClient
from app.text import strip_brand_from_name, strip_pack_size
from app.zakaz import ZakazClient, gtin14

SHARE_TTL_DAYS = 30
MAX_SHARE_DISHES = 15
PRODUCT_CODE = re.compile(r"[A-Za-z0-9-]{1,64}")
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


class RecipeShareIn(BaseModel):
    v: int
    d: list

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

settings = get_settings()
db = Database(settings.database_url)
zakaz = ZakazClient(
    settings.http_timeout_seconds,
    search_store=settings.zakaz_search_store,
    barcode_stores=[s.strip() for s in settings.zakaz_barcode_stores.split(",") if s.strip()],
)
silpo = SilpoClient(
    settings.http_timeout_seconds,
    branch_id=settings.silpo_branch_id,
    max_concurrent_detail=settings.silpo_max_concurrent_detail,
)
off = OpenFoodFactsClient(settings.http_timeout_seconds)
images = ImageStore(settings.image_cache_dir, settings.http_timeout_seconds)
recipe_images = RecipeImageStore(settings.recipe_image_dir)
gemini = GeminiClient(settings.gemini_api_key, settings.gemini_model)
firestore_client = FirestoreClient(settings.firebase_project_id)
emoji_gemini = (
    GeminiClient(settings.gemini_api_key, settings.backfill_gemini_model)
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
    logger.info("🚀 Caloriest API starting...")
    await db.connect()
    images.prepare()
    recipe_images.prepare()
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
    await off.close()
    await images.close()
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
    return get_swagger_ui_html(openapi_url=f"/openapi.json?token={token}", title="Caloriest API")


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


def _unit_for(is_liquid) -> Optional[str]:
    if is_liquid is True:
        return "ml"
    if is_liquid is False:
        return "g"
    return None


SERVING_MAX_LIQUID = 600.0
SERVING_MAX_SOLID = 300.0


def _default_serving(is_liquid, pack_size) -> Optional[float]:
    if not pack_size or pack_size <= 0:
        return None
    limit = SERVING_MAX_LIQUID if is_liquid else SERVING_MAX_SOLID
    return pack_size if pack_size <= limit else None


def _search_item(u: dict) -> dict:
    per100g = u.get("per100g") or {}
    return {
        "slug": u["slug"],
        "name": u["name"],
        "brand": u["brand"],
        "kcal100": u["kcal100"],
        "protein100": per100g.get("protein"),
        "fat100": per100g.get("fat"),
        "carbs100": per100g.get("carbs"),
        "isLiquid": u["isLiquid"],
        "unit": _unit_for(u["isLiquid"]),
        "defaultServingG": _default_serving(u["isLiquid"], u.get("packSize")),
        "source": u["source"],
        "imageURL": u.get("imageURL"),
    }


def _proxy_image_url(slug: Optional[str], upstream: Optional[str]) -> Optional[str]:
    if not slug or not upstream:
        return None
    return f"{settings.public_base_url}/v1/image/{slug}"


def _payload(row: dict, cached: bool, found: bool = True, barcode: Optional[str] = None, query: Optional[str] = None) -> dict:
    out = {
        "found": found,
        "cached": cached,
        "source": row.get("source") or "unknown",
        "barcode": barcode if barcode is not None else row.get("barcode"),
        "slug": row.get("slug"),
        "name": strip_pack_size(strip_brand_from_name(row.get("name"), row.get("brand"))),
        "brand": row.get("brand"),
        "isLiquid": _coerce_is_liquid(row.get("is_liquid"), row.get("unit")),
        "unit": row.get("unit"),
        "defaultServingG": row.get("default_serving_g"),
        "servingName": row.get("serving_name"),
        "emoji": row.get("emoji"),
        "imageURL": _proxy_image_url(row.get("slug"), row.get("image_url")),
        "per100g": {
            "kcal": row.get("kcal"),
            "protein": row.get("protein"),
            "fat": row.get("fat"),
            "carbs": row.get("carbs"),
        },
    }
    if query is not None:
        out["query"] = query
    return out


def _slug_for(mapped: dict) -> str:
    prov = mapped["provenance"]
    if prov == "silpo":
        return f"silpo:{mapped['id']}"
    return f"{prov}:{mapped['ean']}"


def _payload_from_mapped(mapped: dict, barcode: Optional[str] = None) -> dict:
    liq = mapped.get("isLiquid")
    p = mapped["per100g"]
    slug = _slug_for(mapped)
    return {
        "found": True,
        "cached": False,
        "source": mapped["provenance"],
        "barcode": barcode if barcode is not None else mapped.get("ean"),
        "slug": slug,
        "name": strip_pack_size(strip_brand_from_name(mapped.get("name"), mapped.get("brand"))),
        "brand": mapped.get("brand"),
        "isLiquid": _coerce_is_liquid(liq, _unit_for(liq)),
        "unit": _unit_for(liq),
        "defaultServingG": _default_serving(liq, mapped.get("packSize")),
        "servingName": None,
        "emoji": None,
        "imageURL": _proxy_image_url(slug, mapped.get("imageURL")),
        "per100g": {
            "kcal": p.get("kcal"),
            "protein": p.get("protein"),
            "fat": p.get("fat"),
            "carbs": p.get("carbs"),
        },
    }


def _mapped_consistent(mapped: dict, label: str) -> bool:
    p = mapped["per100g"]
    alcohol = mapped.get("alcohol") or 0.0
    ok, expected = macros_consistent(
        p.get("kcal"), p.get("protein"), p.get("fat"), p.get("carbs"),
        alcohol=alcohol, alcohol_up_to=0.0 if alcohol else alcohol_limit(mapped.get("name")),
    )
    if not ok:
        logger.warning(
            f"⚠️ atwater gate: {label} '{mapped.get('name')}' kcal={p.get('kcal')} vs expected≈{expected} — inconsistent"
        )
    return ok


async def _upsert_gemini_product(data: dict, barcode: Optional[str]) -> dict:
    is_liquid = bool(data.get("is_liquid"))
    slug = make_slug(data.get("brand"), data.get("product_name"))
    per100 = {
        "kcal": _num(data.get("calories")),
        "protein": _num(data.get("protein")),
        "fat": _num(data.get("fat")),
        "carbs": _num(data.get("carbs")),
    }
    resolve_zero_macro(per100)
    return await db.upsert_product(
        slug,
        data.get("product_name"),
        data.get("brand"),
        per100["kcal"],
        per100["protein"],
        per100["fat"],
        per100["carbs"],
        barcode=barcode if barcode is not None else data.get("barcode"),
        is_liquid=is_liquid,
        unit="ml" if is_liquid else "g",
        source="gemini",
        default_serving_g=_num(data.get("serving_g")),
        serving_name=data.get("serving_name"),
        emoji=data.get("emoji"),
    )


def _gemini_data_usable(data: dict, label: str) -> bool:
    if not data.get("found") or _num(data.get("calories")) is None:
        return False
    ok, expected = macros_consistent(
        _num(data.get("calories")), _num(data.get("protein")), _num(data.get("fat")), _num(data.get("carbs")),
        alcohol_up_to=alcohol_limit(data.get("product_name")),
    )
    if not ok:
        logger.warning(
            f"⚠️ atwater gate: {label} '{data.get('product_name')}' kcal={data.get('calories')} vs expected≈{expected} — rejected"
        )
    return ok


async def _off_reresolve_via_gemini(mapped: dict, ean: str) -> Optional[dict]:
    if not gemini.enabled:
        return None
    name = mapped.get("name") or ""
    brand = mapped.get("brand") or ""
    query = f"{brand} {name}".strip()
    if not query:
        return None
    logger.info(f"🔁 OFF nutrition inconsistent for {ean}, re-resolving via gemini by name '{query}'")
    try:
        data = await gemini.lookup(query)
    except Exception as e:
        logger.warning(f"⚠️ gemini re-resolve '{query}' error: {e}")
        return None
    if not _gemini_data_usable(data, "gemini re-resolve"):
        return None
    if not data.get("product_name"):
        data["product_name"] = name
    if not data.get("brand") and brand:
        data["brand"] = brand
    return await _upsert_gemini_product(data, barcode=ean)


def _alias_fresh(alias: dict) -> bool:
    created = alias.get("created_at")
    if created is None:
        return False
    return created > datetime.now(timezone.utc) - timedelta(days=settings.gemini_neg_cache_days)


async def _gemini_barcode_lookup(ean: str) -> Optional[dict]:
    alias_key = f"barcode:{ean}"
    alias = await db.get_query_alias(alias_key)
    if alias:
        if alias["found"] and alias["slug"]:
            row = await db.get_product(alias["slug"])
            if row:
                return row
        elif not alias["found"] and _alias_fresh(alias):
            return None
    if not gemini.enabled:
        return None
    try:
        data = await gemini.lookup_barcode(ean)
    except Exception as e:
        logger.warning(f"⚠️ gemini barcode {ean} error: {e}")
        return None
    if not _gemini_data_usable(data, "gemini barcode"):
        await db.set_query_alias(alias_key, None, found=False)
        return None
    row = await _upsert_gemini_product(data, barcode=ean)
    await db.set_query_alias(alias_key, row["slug"], found=True)
    return row


async def _persist_selected(mapped: dict, barcode: Optional[str] = None) -> None:
    liq = mapped.get("isLiquid")
    p = mapped["per100g"]
    try:
        await db.upsert_product(
            _slug_for(mapped),
            mapped.get("name"),
            mapped.get("brand"),
            p.get("kcal"),
            p.get("protein"),
            p.get("fat"),
            p.get("carbs"),
            barcode=barcode if barcode is not None else mapped.get("ean"),
            is_liquid=liq,
            unit=_unit_for(liq),
            source=mapped["provenance"],
            default_serving_g=_default_serving(liq, mapped.get("packSize")),
            image_url=mapped.get("imageLargeURL") or mapped.get("imageURL"),
        )
    except Exception as e:
        logger.warning(f"⚠️ persist selected {_slug_for(mapped)} error: {e}")


@app.get("/healthz")
async def healthz():
    try:
        await db.count()
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=503)


@app.get("/v1/status")
async def status():
    return {"service": "caloriest-api", "db": await db.count()}


@app.get("/v1/search", dependencies=[Depends(require_auth)])
async def search(q: str = Query(..., min_length=1), page: int = 0):
    query = q.strip()
    if page and page > 0:
        zres = await zakaz.search(query, settings.zakaz_search_limit, page=page)
        merged = merge_results(zres, [])
    else:
        zres, slist = await asyncio.gather(
            zakaz.search(query, settings.zakaz_search_limit),
            silpo.search(query, settings.silpo_search_limit),
        )
        senr = await silpo.enrich(slist, settings.silpo_enrich_top_k)
        merged = merge_results(zres, senr)

    items = [_search_item(u) for u in merged]
    return {"query": q, "page": page, "count": len(items), "items": items}


@app.get("/v1/product", dependencies=[Depends(require_auth)])
async def product(slug: str):
    source, _, code = slug.partition(":")
    if not PRODUCT_CODE.fullmatch(code):
        return JSONResponse({"found": False, "slug": slug, "reason": "unknown_slug"}, status_code=404)

    if source in ("zakaz", "off"):
        mapped = await zakaz.barcode(code)
        if mapped:
            await _persist_selected(mapped)
            return _payload_from_mapped(mapped)
        mapped = await off.barcode(code)
        if mapped:
            if _mapped_consistent(mapped, "off"):
                await _persist_selected(mapped)
                return _payload_from_mapped(mapped)
            row = await _off_reresolve_via_gemini(mapped, gtin14(code))
            if row:
                return _payload(row, cached=False)
        return JSONResponse({"found": False, "slug": slug, "reason": "not_found"}, status_code=404)

    if source == "silpo":
        det = await silpo.detail(code)
        if not det or not det["hasNutrition"]:
            return JSONResponse({"found": False, "slug": slug, "reason": "no_macros"}, status_code=404)
        await _persist_selected(det)
        return _payload_from_mapped(det)

    return JSONResponse({"found": False, "slug": slug, "reason": "unknown_slug"}, status_code=404)


@app.get("/v1/barcode/{ean}", dependencies=[Depends(require_auth)])
async def barcode(ean: str):
    ean = gtin14(ean)
    if not PRODUCT_CODE.fullmatch(ean):
        return JSONResponse({"found": False, "barcode": ean}, status_code=404)
    mapped = await zakaz.barcode(ean)
    if mapped:
        await _persist_selected(mapped, barcode=ean)
        return _payload_from_mapped(mapped, barcode=ean)
    mapped = await off.barcode(ean)
    if mapped:
        if _mapped_consistent(mapped, "off"):
            await _persist_selected(mapped, barcode=ean)
            return _payload_from_mapped(mapped, barcode=ean)
        row = await _off_reresolve_via_gemini(mapped, ean)
        if row:
            return _payload(row, cached=False, barcode=ean)
        return JSONResponse({"found": False, "barcode": ean, "reason": "inconsistent_macros"}, status_code=404)
    row = await _gemini_barcode_lookup(ean)
    if row:
        return _payload(row, cached=False, barcode=ean)
    return JSONResponse({"found": False, "barcode": ean}, status_code=404)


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
            return _payload(row, cached=True, query=q)

    try:
        data = await gemini.lookup(q)
    except Exception as e:
        msg = str(e)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            logger.warning(f"⚠️ gemini '{q}' rate-limited")
            return JSONResponse({"found": False, "query": q, "reason": "ai_rate_limited"}, status_code=429)
        logger.warning(f"⚠️ gemini '{q}' error: {e}")
        return JSONResponse({"found": False, "query": q, "reason": "ai_error"}, status_code=502)

    if not _gemini_data_usable(data, "gemini ai"):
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
        barcode=data.get("barcode"),
        is_liquid=is_liquid,
        unit="ml" if is_liquid else "g",
        source="gemini",
        default_serving_g=_num(data.get("serving_g")),
        serving_name=data.get("serving_name"),
        emoji=data.get("emoji"),
    )
    await db.set_query_alias(qn, slug, found=True)
    return _payload(row, cached=False, query=q)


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


@app.post("/v1/backfill/images")
async def force_image_backfill(background: BackgroundTasks, x_admin_token: Optional[str] = Header(None)):
    if not _check_admin(x_admin_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if image_backfiller.running:
        return JSONResponse({"status": "already_running"}, status_code=409)
    if not firestore_client.enabled:
        return JSONResponse({"status": "firestore_unavailable"}, status_code=503)
    background.add_task(image_backfiller.run, reason="forced")
    logger.info("🖼️ image backfill triggered via API")
    return {"status": "started"}


@app.get("/v1/backfill/images/status")
async def image_backfill_status(x_admin_token: Optional[str] = Header(None)):
    if not _check_admin(x_admin_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {
        "running": image_backfiller.running,
        "firestore_enabled": firestore_client.enabled,
        "last_summary": image_backfiller.last_summary,
    }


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


@app.post("/v1/recipe-image")
async def upload_recipe_image(request: Request, authorization: Optional[str] = Header(None)):
    uid = verify_bearer(authorization, settings.firebase_project_id)
    data = await request.body()
    if not data or len(data) > settings.recipe_image_max_bytes:
        return JSONResponse({"error": "invalid_size"}, status_code=413)
    if not data.startswith(JPEG_MAGIC):
        return JSONResponse({"error": "jpeg_only"}, status_code=415)
    count = await db.count_recipe_images_for_owner(uid)
    if count >= settings.recipe_image_max_per_user:
        return JSONResponse({"error": "image_quota_exceeded"}, status_code=429)
    image_id = secrets.token_urlsafe(16)
    recipe_images.write(image_id, data)
    try:
        await db.create_recipe_image(image_id, uid, len(data))
    except Exception:
        recipe_images.delete(image_id)
        raise
    logger.info(f"📷 recipe-image uploaded id={image_id} owner={uid} bytes={len(data)}")
    return {"id": image_id, "url": f"{settings.public_base_url}/v1/recipe-image/{image_id}"}


@app.get("/v1/recipe-image/{image_id}")
async def recipe_image(image_id: str):
    if not RECIPE_IMAGE_ID.fullmatch(image_id):
        return JSONResponse({"found": False}, status_code=404)
    if not await db.recipe_image_exists(image_id):
        return JSONResponse({"found": False}, status_code=404)
    path = recipe_images.path_for(image_id)
    if not path.exists():
        return JSONResponse({"found": False}, status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.delete("/v1/recipe-image/{image_id}")
async def delete_recipe_image(image_id: str, authorization: Optional[str] = Header(None)):
    uid = verify_bearer(authorization, settings.firebase_project_id)
    if not RECIPE_IMAGE_ID.fullmatch(image_id):
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    deleted = await db.delete_recipe_image(image_id, uid)
    if deleted:
        recipe_images.delete(image_id)
        logger.info(f"🗑️ recipe-image deleted id={image_id} owner={uid}")
    return {"deleted": deleted}


@app.delete("/v1/recipe-image")
async def delete_owned_recipe_images(authorization: Optional[str] = Header(None)):
    uid = verify_bearer(authorization, settings.firebase_project_id)
    ids = await db.delete_recipe_images_for_owner(uid)
    for image_id in ids:
        recipe_images.delete(image_id)
    logger.info(f"🗑️ recipe-images purged owner={uid} count={len(ids)}")
    return {"deleted": len(ids)}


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
