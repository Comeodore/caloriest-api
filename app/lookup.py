import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Optional, Tuple
from urllib.parse import quote

from app.gemini import make_slug
from app.merge import merge_results
from app.nutrition import alcohol_limit, macros_consistent, resolve_zero_macro, usable_label
from app.sources import SourceUnavailable, drop, gtin14, is_internal, weighed_code
from app.text import strip_brand_from_name, strip_pack_size

logger = logging.getLogger(__name__)

PRODUCT_CODE = re.compile(r"[A-Za-z0-9-]{1,64}")
SHOPS = ["zakaz", "silpo"]
MACROS = ("kcal", "protein", "fat", "carbs")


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


def _slug_for(mapped: dict) -> str:
    prov = mapped["provenance"]
    if prov == "silpo":
        return f"silpo:{mapped['id']}"
    return f"{prov}:{mapped['ean']}"


def _product_row(mapped: dict, barcode: Optional[str]) -> dict:
    """The products row of what a shop or Open Food Facts answered."""
    liq = mapped.get("isLiquid")
    return {
        "slug": _slug_for(mapped),
        "name": mapped.get("name"),
        "brand": mapped.get("brand"),
        **mapped["per100g"],
        "barcode": barcode,
        "is_liquid": liq,
        "unit": _unit_for(liq),
        "source": mapped["provenance"],
        "default_serving_g": _default_serving(liq, mapped.get("packSize")),
        "image_url": mapped.get("imageLargeURL") or mapped.get("imageURL"),
    }


def _has_numbers(mapped: dict) -> bool:
    """Whether what Open Food Facts answered has every number, and they add up."""
    return mapped["hasNutrition"] and _mapped_consistent(mapped, "off")


def _known_part(mapped: dict) -> dict:
    """An incomplete product without numbers that contradict each other."""
    numbers = dict.fromkeys(MACROS) if mapped["hasNutrition"] else usable_label(mapped["per100g"], mapped.get("name"))
    return {**mapped, "per100g": numbers}


def _question(known: dict) -> str:
    """The text to search a known product by."""
    brand = known.get("brand")
    name = strip_pack_size(strip_brand_from_name(known["name"], brand))
    return f"{brand} {name}" if brand else name


def _is_servable(row: Optional[dict]) -> bool:
    """Whether a stored row is a shop product with all its numbers, and they add up."""
    if not row or row.get("source") not in SHOPS:
        return False
    numbers = {key: row.get(key) for key in MACROS}
    return None not in numbers.values() and usable_label(numbers, row.get("name")) == numbers


def _miss(body: dict, asked: int, failed: int) -> Tuple[int, dict]:
    """Not found, as firm as the sources that answered make it."""
    if failed and failed == asked:
        return 503, {"error": "sources_unavailable"}
    return 404, {**body, "partial": True} if failed else body


def _now() -> float:
    return asyncio.get_running_loop().time()


async def _within(deadline: float, request: Awaitable) -> Any:
    async with asyncio.timeout_at(deadline):
        return await request


async def _attempt(source: str, request: Awaitable) -> Tuple[bool, Any]:
    """Whether the source answered, and its answer."""
    try:
        return True, await request
    except (SourceUnavailable, TimeoutError) as e:
        logger.warning(f"⚠️ {source} unavailable: {e or type(e).__name__}")
    except Exception as e:
        logger.warning(f"⚠️ {source} error: {e}")
    return False, None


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


def _gemini_data_usable(data: dict, label: str, name: Optional[str] = None) -> bool:
    if not data.get("found") or _num(data.get("calories")) is None:
        return False
    ok, expected = macros_consistent(
        _num(data.get("calories")), _num(data.get("protein")), _num(data.get("fat")), _num(data.get("carbs")),
        alcohol_up_to=alcohol_limit(f"{name or ''} {data.get('product_name') or ''}"),
    )
    if not ok:
        logger.warning(
            f"⚠️ atwater gate: {label} '{data.get('product_name')}' kcal={data.get('calories')} vs expected≈{expected} — rejected"
        )
    return ok


class Lookup:
    """Search, product, barcode and AI lookups over all sources. Each answers with an HTTP status and a body."""

    def __init__(self, settings, db, zakaz, silpo, off, gemini):
        self.settings = settings
        self.db = db
        self.zakaz = zakaz
        self.silpo = silpo
        self.off = off
        self.gemini = gemini

    def _proxy_image_url(self, slug: Optional[str], upstream: Optional[str]) -> Optional[str]:
        if not slug or not upstream:
            return None
        return f"{self.settings.public_base_url}/v1/image/{quote(slug, safe=':')}"

    def _payload(self, row: dict, cached: bool, found: bool = True, barcode: Optional[str] = None, query: Optional[str] = None) -> dict:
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
            "imageURL": self._proxy_image_url(row.get("slug"), row.get("image_url")),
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

    def _alias_fresh(self, alias: dict) -> bool:
        created = alias.get("created_at")
        if created is None:
            return False
        return created > datetime.now(timezone.utc) - timedelta(days=self.settings.gemini_neg_cache_days)

    async def _upsert_gemini_product(self, data: dict, barcode: Optional[str], image_url: Optional[str] = None) -> dict:
        is_liquid = bool(data.get("is_liquid"))
        slug = make_slug(data.get("brand"), data.get("product_name"))
        per100 = {
            "kcal": _num(data.get("calories")),
            "protein": _num(data.get("protein")),
            "fat": _num(data.get("fat")),
            "carbs": _num(data.get("carbs")),
        }
        resolve_zero_macro(per100)
        return await self.db.upsert_product(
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
            image_url=image_url,
        )

    async def _gemini_lookup(self, key: str, known: Optional[dict], code: Optional[str], remember_miss: bool) -> Optional[dict]:
        """Asks by name when a source knows the product: it keeps the source's name, brand and photo. Else by digits."""
        alias = await self.db.get_query_alias(key)
        if alias:
            if alias["found"] and alias["slug"]:
                row = await self.db.get_product(alias["slug"])
                if row:
                    return row
            elif not alias["found"] and self._alias_fresh(alias):
                return None
        if not self.gemini.enabled:
            return None
        known = known or {}
        data = await (self.gemini.lookup(_question(known)) if known else self.gemini.lookup_barcode(code))
        if not _gemini_data_usable(data, f"gemini {key}", known.get("name")):
            if remember_miss:
                await self.db.set_query_alias(key, None, found=False)
            return None
        if known:
            data = {**data, "product_name": known["name"], "brand": known.get("brand") or data.get("brand")}
        row = await self._upsert_gemini_product(data, code, known.get("imageLargeURL") or known.get("imageURL"))
        await self.db.set_query_alias(key, row["slug"], found=True)
        return row

    async def _save(self, row: dict) -> None:
        try:
            await self.db.upsert_product(**row)
        except Exception as e:
            logger.warning(f"⚠️ save {row['slug']} error: {e}")

    async def _selected(self, mapped: dict, code: Optional[str] = None, scanned: Optional[str] = None) -> dict:
        row = _product_row(mapped, code)
        await self._save(row)
        return self._payload(row, cached=False, barcode=scanned)

    async def _zakaz_products(self, query: str, page: int, deadline: float) -> Tuple[list, bool]:
        return await _within(deadline, self.zakaz.search(query, self.settings.zakaz_search_limit, page=page)), True

    async def _silpo_products(self, query: str, deadline: float) -> Tuple[list, bool]:
        listed = await _within(deadline, self.silpo.search(query, self.settings.silpo_search_limit))
        return await self.silpo.enrich(listed, self.settings.silpo_enrich_top_k, deadline)

    async def search(self, q: str, page: int) -> Tuple[int, dict]:
        query = q.strip()
        deadline = _now() + self.settings.search_timeout_seconds
        shops = {"zakaz": self._zakaz_products(query, page, deadline)}
        if page <= 0:
            shops["silpo"] = self._silpo_products(query, deadline)
        answers = await asyncio.gather(*(_attempt(f"{shop} search", request) for shop, request in shops.items()))
        if not any(answered for answered, _ in answers):
            return 503, {"error": "sources_unavailable"}

        products, complete = {}, True
        for shop, (answered, found) in zip(shops, answers):
            products[shop], whole = found if answered else ([], False)
            complete = complete and whole
        items = [_search_item(u) for u in merge_results(products["zakaz"], products.get("silpo", []))]
        body = {"query": q, "page": page, "count": len(items), "items": items}
        return 200, body if complete else {**body, "partial": True}

    async def _stored(self, code: str) -> Optional[dict]:
        rows = await self.db.get_products_by_barcode(code, SHOPS)
        return next(filter(_is_servable, rows), None)

    async def _by_code(
        self, code: str, limit: float, miss: dict, scanned: Optional[str] = None, by_digits: bool = False
    ) -> Tuple[int, dict]:
        """zakaz, then what it had when it last answered, then Open Food Facts, then Gemini."""
        deadline = _now() + limit
        off = [] if is_internal(code) else [asyncio.create_task(self.off.barcode(code))]
        try:
            found = await self.zakaz.find(code)
            if found.product:
                return 200, await self._selected(found.product, code, scanned)
            stored = await self._stored(code) if found.failed else None
            if stored:
                return 200, self._payload(stored, cached=True, barcode=scanned)
            known, asked, failed = found.known, found.asked, found.failed
            for request in off:
                answered, mapped = await _attempt("off", request)
                asked, failed = asked + 1, failed + (not answered)
                if mapped and _has_numbers(mapped):
                    return 200, await self._selected(mapped, code, scanned)
                if mapped and mapped["name"]:
                    known = known or mapped
        finally:
            await drop(off)
        if known or (by_digits and not is_internal(code)):
            return await self._by_gemini(f"barcode:{code}", known, code, scanned, deadline, miss, asked, failed)
        return _miss(miss, asked, failed)

    async def _by_gemini(
        self, key: str, known: Optional[dict], code: Optional[str], scanned: Optional[str], deadline: float, miss: dict,
        asked: int, failed: int,
    ) -> Tuple[int, dict]:
        question = self._gemini_lookup(key, known, code, remember_miss=not failed)
        answered, row = await _attempt("gemini", _within(deadline, question))
        if row:
            return 200, self._payload(row, cached=False, barcode=scanned)
        if self.gemini.enabled:
            asked, failed = asked + 1, failed + (not answered)
        if known:
            fields = await self._selected(_known_part(known), code, scanned)
            miss = {**miss, "reason": "no_macros"}
            miss.update((key, fields[key]) for key in ("name", "brand", "barcode", "imageURL", "per100g"))
        return _miss(miss, asked, failed)

    async def product(self, slug: str) -> Tuple[int, dict]:
        source, _, code = slug.partition(":")
        if source not in ("zakaz", "off", "silpo") or not PRODUCT_CODE.fullmatch(code):
            return 404, {"found": False, "slug": slug, "reason": "unknown_slug"}
        limit = self.settings.product_timeout_seconds
        miss = {"found": False, "slug": slug, "reason": "not_found"}
        if source != "silpo":
            return await self._by_code(gtin14(code), limit, miss)

        deadline = _now() + limit
        answered, detail = await _attempt("silpo", _within(deadline, self.silpo.detail(code)))
        if not answered:
            stored = await self.db.get_product(slug)
            if _is_servable(stored):
                return 200, self._payload(stored, cached=True)
            return _miss(miss, asked=1, failed=1)
        if detail and detail["hasNutrition"]:
            return 200, await self._selected(detail)
        if detail and detail["name"]:
            return await self._by_gemini(slug, detail, None, None, deadline, miss, asked=1, failed=0)
        return 404, miss

    async def barcode(self, ean: str) -> Tuple[int, dict]:
        scanned = gtin14(ean)
        miss = {"found": False, "barcode": scanned}
        if not PRODUCT_CODE.fullmatch(scanned):
            return 404, miss
        code = weighed_code(scanned) or scanned
        return await self._by_code(code, self.settings.barcode_timeout_seconds, miss, scanned, by_digits=True)

    async def ai(self, q: str) -> Tuple[int, dict]:
        if not self.gemini.enabled:
            return 503, {"found": False, "query": q, "reason": "ai_disabled"}

        qn = q.strip().lower()
        if not qn:
            return 400, {"found": False, "query": q, "reason": "empty_query"}

        alias = await self.db.get_query_alias(qn)
        if alias and alias["found"] and alias["slug"]:
            row = await self.db.get_product(alias["slug"])
            if row:
                return 200, self._payload(row, cached=True, query=q)

        try:
            data = await _within(_now() + self.settings.ai_timeout_seconds, self.gemini.lookup(q))
        except TimeoutError:
            return 504, {"error": "timeout"}
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                logger.warning(f"⚠️ gemini '{q}' rate-limited")
                return 429, {"found": False, "query": q, "reason": "ai_rate_limited"}
            logger.warning(f"⚠️ gemini '{q}' error: {e}")
            return 502, {"found": False, "query": q, "reason": "ai_error"}

        if not _gemini_data_usable(data, "gemini ai"):
            return 404, {"found": False, "query": q, "reason": "no_macros"}

        is_liquid = bool(data.get("is_liquid"))
        slug = make_slug(data.get("brand"), data.get("product_name"))
        row = await self.db.upsert_product(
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
        await self.db.set_query_alias(qn, slug, found=True)
        return 200, self._payload(row, cached=False, query=q)
