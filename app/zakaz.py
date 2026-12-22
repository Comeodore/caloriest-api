import asyncio
import logging
import re
from typing import Optional

import httpx

from app.nutrition import resolve_zero_macro, usable_label
from app.sources import Found, SourceUnavailable, drop, get_json, gtin14

logger = logging.getLogger(__name__)

BASE_URL = "https://stores-api.zakaz.ua"
NOVUS_STORE = "482010105"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"
_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_LIQUID_UNIT = re.compile(r"\b(мл|ml|л|l)\b", re.IGNORECASE)


def _num(v) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _NUM.search(str(v))
    if not m:
        return None
    try:
        return float(m.group().replace(",", "."))
    except ValueError:
        return None


def _nutrition(nf: Optional[dict]) -> dict:
    nf = nf or {}
    return {
        "kcal": _num(nf.get("ingredient_energy")),
        "protein": _num(nf.get("ingredient_protein")),
        "fat": _num(nf.get("ingredient_fat")),
        "carbs": _num(nf.get("ingredient_carbohydrates")),
    }


def _is_liquid(item: dict) -> Optional[bool]:
    unit = (item.get("unit") or "").strip().lower()
    if unit in ("мл", "ml", "л", "l"):
        return True
    if unit in ("г", "g", "гр", "кг", "kg"):
        return False
    volume = item.get("volume")
    if isinstance(volume, str) and _LIQUID_UNIT.search(volume):
        return True
    if isinstance(volume, (int, float)) and volume > 0:
        return True
    if _num(item.get("weight")):
        return False
    return None


_IMG_SIZES = ("s350x350", "s150x150", "s1350x1350")
_IMG_SIZES_LARGE = ("s1350x1350", "s350x350", "s150x150")


def _image_url(item: dict, sizes: tuple = _IMG_SIZES) -> Optional[str]:
    img = item.get("img") or {}
    if not isinstance(img, dict):
        return None
    for key in sizes:
        url = img.get(key)
        if url:
            return url
    return None


def _map_product(item: dict, store_id: str) -> Optional[dict]:
    name = (item.get("title") or "").strip() or None
    label = _nutrition(item.get("nutrition_facts"))
    derived = resolve_zero_macro(label)
    per100 = usable_label(label, name)
    producer = item.get("producer") or {}
    brand = producer.get("trademark") if isinstance(producer, dict) else None
    ean = item.get("ean")
    return {
        "provenance": "zakaz",
        "store": store_id,
        "ean": ean,
        "slug": ean,
        "name": name,
        "isKnown": bool(name) and gtin14(name) != gtin14(ean),
        "brand": (brand or "").strip() or None,
        "per100g": per100,
        "isLiquid": _is_liquid(item),
        "weight": _num(item.get("weight")),
        "packSize": _num(item.get("volume")) or _num(item.get("weight")),
        "byWeight": (item.get("unit") or "").strip().lower() in ("кг", "kg"),
        "country": (item.get("country") or None),
        "hasEnergy": label["kcal"] is not None,
        "hasNutrition": all(per100[k] is not None for k in ("kcal", "protein", "fat", "carbs")),
        "macrosDerived": derived,
        "imageURL": _image_url(item),
        "imageLargeURL": _image_url(item, _IMG_SIZES_LARGE),
    }


class ZakazClient:
    def __init__(self, timeout: float, search_store: str, barcode_stores: list):
        self._search_store = search_store
        self._barcode_stores = barcode_stores
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "uk", "Accept": "application/json"},
            timeout=timeout,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def search(self, query: str, limit: int = 30, page: int = 0, require_macros: bool = True) -> list:
        params = {"q": query}
        if page and page > 0:
            params["page"] = page + 1  # zakaz counts from 1
        data = await get_json(self._client, f"/stores/{self._search_store}/products/search/", self._timeout, params)
        results = (data or {}).get("results") or []
        gate = "hasNutrition" if require_macros else "hasEnergy"
        out = []
        for item in results[:limit]:
            mapped = _map_product(item, self._search_store)
            if mapped and mapped[gate] and mapped["name"]:
                out.append(mapped)
        logger.info(f"🛒 zakaz search '{query}' -> {len(out)}/{len(results)} usable ({gate})")
        return out

    async def _product_in_store(self, store_id: str, ean: str) -> Optional[dict]:
        data = await get_json(self._client, f"/stores/{store_id}/products/{ean}/", self._timeout)
        product = (data or {}).get("product")
        return _map_product({**product, "ean": product.get("ean") or ean}, store_id) if product else None

    async def find(self, ean: str, require_macros: bool = True) -> Found:
        """Asks every store at once. The first one in their order that has the product complete gives the answer.

        zakaz answers for any code, with the code as the title. Another title means that the product is real.
        """
        code = gtin14(ean)
        gate = "hasNutrition" if require_macros else "hasEnergy"
        stores = [NOVUS_STORE] if code.startswith("novus") else self._barcode_stores
        found = Found(asked=len(stores))
        tasks = [asyncio.create_task(self._product_in_store(store_id, code)) for store_id in stores]
        try:
            for store_id, task in zip(stores, tasks):
                try:
                    mapped = await task
                except Exception as e:
                    logger.warning(f"⚠️ zakaz store {store_id} unavailable for {code}: {e}")
                    found.failed += 1
                    continue
                if mapped and mapped[gate]:
                    logger.info(f"🔎 zakaz barcode {code} found in store {store_id}")
                    found.product = mapped
                    return found
                if mapped and mapped["isKnown"] and not found.known:
                    found.known = mapped
        finally:
            await drop(tasks)
        logger.info(f"🔎 zakaz barcode {code} not found ({found.asked - found.failed}/{found.asked} stores answered)")
        return found

    async def barcode(self, ean: str, require_macros: bool = True) -> Optional[dict]:
        found = await self.find(ean, require_macros)
        if not found.product and found.failed:
            raise SourceUnavailable(f"{found.failed} of {found.asked} stores did not answer")
        return found.product
