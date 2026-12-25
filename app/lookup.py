import asyncio
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Tuple
from urllib.parse import quote

from app.emoji import product_question
from app.gemini import is_quota_error, make_slug, retry_seconds
from app.merge import merge_results, slug_for
from app.nutrition import alcohol_limit, macros_consistent, resolve_zero_macro, usable_label
from app.restaurants import find_dish
from app.sources import Found, SourceUnavailable, drop, gtin14, is_internal, weighed_code
from app.text import strip_brand_from_name, strip_pack_size

logger = logging.getLogger(__name__)

PRODUCT_CODE = re.compile(r"[A-Za-z0-9-]{1,64}")
MACROS = ("kcal", "protein", "fat", "carbs")


def _shops(contract: int) -> list:
    """The shops this app can read. An installed app (contract 1) does not know VARUS and must never get it."""
    return ["zakaz", "silpo"] if contract < 2 else ["zakaz", "silpo", "varus"]


def _num(v) -> Optional[float]:
    try:
        value = float(v)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _text(v) -> Optional[str]:
    return (v.strip() or None) if isinstance(v, str) else None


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


def _package(product: dict) -> Optional[float]:
    """The size of the pack in g or ml. Goods sold by weight have none."""
    return None if product.get("byWeight") else product.get("packSize") or None


def _search_item(u: dict) -> dict:
    per100g = u.get("per100g") or {}
    return {
        "slug": u["slug"],
        "barcode": next(filter(str.isdigit, u["barcodes"]), None),
        "name": u["name"],
        "brand": u["brand"],
        "kcal100": u["kcal100"],
        "protein100": per100g.get("protein"),
        "fat100": per100g.get("fat"),
        "carbs100": per100g.get("carbs"),
        "isLiquid": u["isLiquid"],
        "unit": _unit_for(u["isLiquid"]),
        "packageG": _package(u),
        "defaultServingG": _default_serving(u["isLiquid"], u.get("packSize")),
        "source": u["source"],
        "imageURL": u.get("imageURL"),
    }


def for_contract(contract: int, body: dict) -> dict:
    """An installed app (contract 1) reads the size of a small pack as the serving. Since contract 2 the size is in
    packageG, and a serving is a real one: only Gemini knows those."""
    if contract >= 2:
        for product in body.get("items", [body]):
            if "defaultServingG" in product and product["source"] != "gemini":
                product["defaultServingG"] = None
    return body


def _product_row(mapped: dict, code: Optional[str]) -> dict:
    """The products row of what a shop or Open Food Facts answered. `code` is the one it was asked by."""
    liq = mapped.get("isLiquid")
    barcodes = mapped.get("barcodes") or []
    return {
        "slug": slug_for(mapped),
        "name": mapped.get("name"),
        "brand": mapped.get("brand"),
        **mapped["per100g"],
        "barcode": code or next(iter(barcodes), None),
        "barcodes": barcodes or None,
        "is_liquid": liq,
        "source": mapped["provenance"],
        "package_g": _package(mapped),
        "default_serving_g": _default_serving(liq, mapped.get("packSize")),
        "image_url": mapped.get("imageLargeURL") or mapped.get("imageURL"),
    }


def _has_numbers(mapped: dict) -> bool:
    """Whether what Open Food Facts answered has every number, and they add up."""
    if not mapped["hasNutrition"]:
        return False
    alcohol = mapped["alcohol"]
    limit = 0.0 if alcohol else alcohol_limit(mapped["name"])
    ok, expected = macros_consistent(**mapped["per100g"], alcohol=alcohol, alcohol_up_to=limit)
    if not ok:
        kcal = mapped["per100g"]["kcal"]
        logger.warning(f"⚠️ atwater gate: off '{mapped['name']}' kcal={kcal} vs expected≈{expected} — inconsistent")
    return ok


def _known_part(mapped: dict) -> dict:
    """An incomplete product without numbers that contradict each other."""
    numbers = dict.fromkeys(MACROS) if mapped["hasNutrition"] else usable_label(mapped["per100g"], mapped.get("name"))
    return {**mapped, "per100g": numbers}


def _question(known: dict) -> str:
    """The text to search a known product by."""
    brand = known.get("brand")
    name = strip_pack_size(strip_brand_from_name(known["name"], brand))
    return f"{brand} {name}" if brand else name


def _is_varus(known: Optional[dict]) -> bool:
    return bool(known) and known["provenance"] == "varus"


def _is_servable(row: Optional[dict], shops: list) -> bool:
    """Whether a stored row is a product of these shops with all its numbers, and they add up."""
    if not row or row.get("source") not in shops:
        return False
    numbers = {key: row.get(key) for key in MACROS}
    return None not in numbers.values() and usable_label(numbers, row.get("name")) == numbers


def _is_possible(row: dict) -> bool:
    """Whether a stored answer of Gemini has every number, and they can be true.

    Energy above the macros passes: the name in the row may not tell that the product has alcohol, and an answer that
    was good enough to be stored must not be asked for again each time.
    """
    numbers = {key: row.get(key) for key in MACROS}
    return None not in numbers.values() and macros_consistent(**numbers, alcohol_up_to=math.inf)[0]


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
        logger.warning(f"⚠️ {source} unavailable: {str(e) or type(e).__name__}")
    except Exception as e:
        logger.warning(f"⚠️ {source} error: {e}")
    return False, None


def _gemini_row(data: dict, code: Optional[str], known: dict, name: Optional[str]) -> Optional[dict]:
    """The products row of a Gemini answer, or None unless it is a named product with every number, and they add up.

    A product that a source knows keeps its name, brand and photo. `name` is for an answer that has none.
    A photo of VARUS is left out: apps that must not see VARUS get these rows too.
    """
    if not data.get("found"):
        return None
    own_name = _text(data.get("product_name"))
    name = known.get("name") or own_name or name
    brand = known.get("brand") or _text(data.get("brand"))
    numbers = {
        "kcal": _num(data.get("calories")),
        "protein": _num(data.get("protein")),
        "fat": _num(data.get("fat")),
        "carbs": _num(data.get("carbs")),
    }
    resolve_zero_macro(numbers)
    if not name or None in numbers.values():
        return None
    ok, expected = macros_consistent(**numbers, alcohol_up_to=alcohol_limit(f"{name} {own_name or ''}"))
    if not ok:
        logger.warning(f"⚠️ atwater gate: gemini '{name}' kcal={numbers['kcal']} vs expected≈{expected} — rejected")
        return None
    is_liquid = bool(data.get("is_liquid"))
    return {
        "slug": make_slug(brand, name),
        "name": name,
        "brand": brand,
        **numbers,
        "barcode": code,
        "is_liquid": is_liquid,
        "source": "gemini",
        "package_g": _package(known),
        "default_serving_g": _num(data.get("serving_g")) or None,
        "serving_name": _text(data.get("serving_name")),
        "image_url": None if _is_varus(known) else known.get("imageLargeURL") or known.get("imageURL"),
    }


class Lookup:
    """Search, product, barcode and AI lookups over all sources. Each answers with an HTTP status and a body."""

    def __init__(self, settings, db, zakaz, silpo, varus, off, gemini, picker):
        self.settings = settings
        self.db = db
        self.zakaz = zakaz
        self.silpo = silpo
        self.varus = varus
        self.off = off
        self.gemini = gemini
        self.picker = picker
        self._in_flight: dict[str, asyncio.Task] = {}
        self._choosing: set[asyncio.Task] = set()  # the loop holds a task only weakly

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
            "isLiquid": row.get("is_liquid"),
            "unit": _unit_for(row.get("is_liquid")),
            "packageG": row.get("package_g"),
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

    async def _db(self, query: Awaitable) -> Any:
        """The answer of the database, or None when it has none in time: a lookup can do without it."""
        return (await _attempt("database", _within(_now() + self.settings.database_timeout_seconds, query)))[1]

    async def _remembered(self, key: str) -> Tuple[bool, Optional[dict]]:
        """Whether Gemini has answered this question before, and the product if it found one."""
        alias = await self._db(self.db.get_query_alias(key))
        if not alias:
            return False, None
        if not alias["found"]:
            return self._alias_fresh(alias), None
        row = await self._db(self.db.get_product(alias["slug"]))
        if not row or not row.get("name") or not _is_possible(row):
            return False, None
        return True, row

    async def _ask_gemini(
        self, key: str, ask: Callable[[], Awaitable[dict]], code: Optional[str] = None, known: Optional[dict] = None,
        name: Optional[str] = None, remember_miss: bool = True,
    ) -> Optional[dict]:
        """The stored product Gemini found. The same question asked meanwhile shares the call, and the call ends and is
        saved even when everybody who asked has left."""

        async def answer() -> Optional[dict]:
            row = _gemini_row(await ask(), code, known or {}, name)
            if row:
                row["emoji"] = await self._emoji(row)
                row = await self._db(self.db.upsert_product(**row)) or row
            if row or remember_miss:
                await self._db(self.db.set_query_alias(key, row and row["slug"], found=bool(row)))
            return row

        def finished(task: asyncio.Task) -> None:
            self._in_flight.pop(key, None)
            if not task.cancelled() and task.exception():
                logger.warning(f"⚠️ gemini '{key}' error: {task.exception()}")

        task = self._in_flight.get(key)
        if not task:
            task = self._in_flight[key] = asyncio.create_task(answer())
            task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _emoji(self, row: dict) -> Optional[str]:
        """The emoji of a product that Gemini found, or None when it has a picture, as in app/backfill.py, or when
        app/emoji.py has no answer in its short time: the product is not held back for a decoration. The choice goes on
        by itself and is kept, so whoever saves the product gets the emoji a little later without another question."""
        if row["image_url"]:
            return None

        def finished(task: asyncio.Task) -> None:
            self._choosing.discard(task)
            if not task.cancelled() and task.exception():
                logger.warning(f"⚠️ emoji error: {type(task.exception()).__name__}")  # its text can name a product

        choice = asyncio.create_task(self.picker.pick(product_question(row["name"], row["brand"])))
        self._choosing.add(choice)
        choice.add_done_callback(finished)
        try:
            return await _within(_now() + self.settings.emoji_timeout_seconds, asyncio.shield(choice))
        except Exception:  # too late, or failed: `finished` says which failure
            return None

    async def _selected(self, mapped: dict, code: Optional[str] = None, scanned: Optional[str] = None) -> dict:
        row = _product_row(mapped, code)
        # The table keeps the old value of whatever is missing: a part of the numbers would mix two labels in one row.
        whole = None not in mapped["per100g"].values()
        await self._db(self.db.upsert_product(**row if whole else {**row, **dict.fromkeys(MACROS)}))
        return self._payload(row, cached=False, barcode=scanned)

    async def _zakaz_products(self, query: str, page: int, deadline: float) -> Tuple[list, bool]:
        return await _within(deadline, self.zakaz.search(query, self.settings.zakaz_search_limit, page=page)), True

    async def _silpo_products(self, query: str, deadline: float) -> Tuple[list, bool]:
        listed = await _within(deadline, self.silpo.search(query, self.settings.silpo_search_limit))
        return await self.silpo.enrich(listed, self.settings.silpo_enrich_top_k, deadline)

    async def _varus_products(self, query: str, deadline: float) -> Tuple[list, bool]:
        return await _within(deadline, self.varus.search(query, self.settings.varus_search_limit)), True

    async def _save_seen(self, products: list) -> None:
        for mapped in products:
            if not await self._db(self.db.upsert_product(**_product_row(mapped, None))):
                return

    async def search(self, q: str, page: int, contract: int, after_reply: Callable) -> Tuple[int, dict]:
        query = q.strip()
        deadline = _now() + self.settings.search_timeout_seconds
        shops = {"zakaz": self._zakaz_products(query, page, deadline)}
        if page <= 0:
            shops["silpo"] = self._silpo_products(query, deadline)
            if "varus" in _shops(contract):
                shops["varus"] = self._varus_products(query, deadline)
        answers = await asyncio.gather(*(_attempt(f"{shop} search", request) for shop, request in shops.items()))
        if not any(answered for answered, _ in answers):
            return 503, {"error": "sources_unavailable"}

        products, complete = {}, True
        for shop, (answered, found) in zip(shops, answers):
            products[shop], whole = found if answered else ([], False)
            complete = complete and whole
        after_reply(self._save_seen, products.get("silpo", []))
        items = [_search_item(u) for u in merge_results(*products.values())]
        body = {"query": q, "page": page, "count": len(items), "items": items}
        return 200, body if complete else {**body, "partial": True}

    async def _stored(self, code: str, shops: list) -> Optional[dict]:
        rows = await self._db(self.db.get_products_by_barcode(code, shops)) or []
        return next((row for row in rows if _is_servable(row, shops)), None)

    async def _by_code(
        self, code: str, contract: int, deadline: float, miss: dict, scanned: Optional[str] = None,
        by_digits: bool = False, known: Optional[dict] = None,
    ) -> Tuple[int, dict]:
        """zakaz, VARUS, then the shop products we have stored, then Open Food Facts, then Gemini."""
        shops = {"zakaz": asyncio.create_task(self.zakaz.find(code))}
        if "varus" in _shops(contract) and not _is_varus(known):
            shops["varus"] = asyncio.create_task(self.varus.find(code))
        off = [] if is_internal(code) else [asyncio.create_task(self.off.barcode(code))]
        asked, failed = int(bool(known)), 0
        try:
            for shop, request in shops.items():
                _, found = await _attempt(shop, _within(deadline, request))
                found = found or Found(asked=1, failed=1)
                if found.product:
                    return 200, await self._selected(found.product, code, scanned)
                asked, failed = asked + found.asked, failed + found.failed
                known = known or found.known
            stored = await self._stored(code, _shops(contract))
            if stored:
                return 200, self._payload(stored, cached=True, barcode=scanned)
            for request in off:
                answered, mapped = await _attempt("off", _within(deadline, request))
                asked, failed = asked + 1, failed + (not answered)
                if mapped and _has_numbers(mapped):
                    return 200, await self._selected(mapped, code, scanned)
                if mapped and mapped["name"]:
                    known = known or mapped
        finally:
            await drop([*shops.values(), *off])
        if known or (by_digits and not is_internal(code)):
            # Without VARUS the same code is another question, so a miss of one must not answer the other.
            key = slug_for(known) if _is_varus(known) else f"barcode:{code}"
            return await self._by_gemini(key, known, code, scanned, deadline, miss, asked, failed)
        return _miss(miss, asked, failed)

    async def _by_gemini(
        self, key: str, known: Optional[dict], code: Optional[str], scanned: Optional[str], deadline: float, miss: dict,
        asked: int, failed: int,
    ) -> Tuple[int, dict]:
        """By name when a source knows the product, otherwise by the digits."""
        remembered, row = await self._remembered(key)
        if not remembered and self.gemini.enabled:
            ask = (lambda: self.gemini.lookup(_question(known))) if known else (lambda: self.gemini.lookup_barcode(code))
            answer = self._ask_gemini(key, ask, code, known, remember_miss=not failed)
            answered, row = await _attempt("gemini", _within(deadline, answer))
            asked, failed = asked + 1, failed + (not answered)
        if row:
            body = self._payload(row, cached=False, barcode=scanned)
            if _is_varus(known) and not body["imageURL"]:
                body["imageURL"] = (await self._selected(_known_part(known), code, scanned))["imageURL"]
            return 200, body
        if known:
            fields = await self._selected(_known_part(known), code, scanned)
            miss = {**miss, "reason": "no_macros"}
            miss.update((key, fields[key]) for key in ("name", "brand", "barcode", "imageURL", "per100g"))
        return _miss(miss, asked, failed)

    async def product(self, slug: str, contract: int) -> Tuple[int, dict]:
        source, _, code = slug.partition(":")
        shops = _shops(contract)
        if source not in ("off", *shops) or not PRODUCT_CODE.fullmatch(code):
            return 404, {"found": False, "slug": slug, "reason": "unknown_slug"}
        deadline = _now() + self.settings.product_timeout_seconds
        miss = {"found": False, "slug": slug, "reason": "not_found"}
        if source in ("zakaz", "off"):
            return await self._by_code(gtin14(code), contract, deadline, miss)

        request = self.silpo.detail(code) if source == "silpo" else self.varus.product(code)
        answered, detail = await _attempt(source, _within(deadline, request))
        if not answered:
            stored = await self._db(self.db.get_product(slug))
            if _is_servable(stored, shops):
                return 200, self._payload(stored, cached=True)
            return _miss(miss, asked=1, failed=1)
        if detail and detail["hasNutrition"]:
            return 200, await self._selected(detail)
        if detail and detail["name"] and detail["barcodes"]:
            return await self._by_code(detail["barcodes"][0], contract, deadline, miss, known=detail)
        if detail and detail["name"]:
            return await self._by_gemini(slug, detail, None, None, deadline, miss, asked=1, failed=0)
        return 404, miss

    async def barcode(self, ean: str, contract: int) -> Tuple[int, dict]:
        scanned = gtin14(ean)
        miss = {"found": False, "barcode": scanned}
        if not PRODUCT_CODE.fullmatch(scanned):
            return 404, miss
        deadline = _now() + self.settings.barcode_timeout_seconds
        return await self._by_code(weighed_code(scanned) or scanned, contract, deadline, miss, scanned, by_digits=True)

    async def ai(self, q: str, refresh: bool) -> Tuple:
        """The status and the body, and the headers when there are any."""
        dish = find_dish(q)
        if dish:
            return 200, self._payload(dish, cached=True, query=q)
        if not self.gemini.enabled:
            return 503, {"found": False, "query": q, "reason": "ai_disabled"}
        question = q.strip()
        if not question:
            return 400, {"found": False, "query": q, "reason": "empty_query"}

        deadline = _now() + self.settings.ai_timeout_seconds
        key = question.lower()
        remembered, row = (False, None) if refresh else await self._remembered(key)
        if not remembered:
            try:
                row = await _within(deadline, self._ask_gemini(key, lambda: self.gemini.lookup(question), name=question))
            except TimeoutError:
                return 504, {"error": "timeout"}
            except Exception as e:
                if is_quota_error(e):
                    body = {"error": "rate_limited", "found": False, "query": q, "reason": "ai_rate_limited"}
                    return 429, body, {"Retry-After": str(max(1, math.ceil(retry_seconds(str(e), default=60.0))))}
                return 502, {"found": False, "query": q, "reason": "ai_error"}
        if not row:
            return 404, {"found": False, "query": q, "reason": "no_macros"}
        return 200, self._payload(row, cached=remembered, query=q)
