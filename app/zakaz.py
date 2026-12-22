import asyncio
import logging
import re
from typing import Optional

import httpx

from app.nutrition import resolve_zero_macro, usable_label

logger = logging.getLogger(__name__)

BASE_URL = "https://stores-api.zakaz.ua"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"
_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_LIQUID_UNIT = re.compile(r"\b(мл|ml|л|l)\b", re.IGNORECASE)


def gtin14(code) -> str:
    c = (code or "").strip()
    return c.zfill(14) if c.isdigit() and len(c) <= 14 else c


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
        "brand": (brand or "").strip() or None,
        "per100g": per100,
        "isLiquid": _is_liquid(item),
        "weight": _num(item.get("weight")),
        "packSize": _num(item.get("volume")) or _num(item.get("weight")),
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
        try:
            r = await self._client.get(
                f"/stores/{self._search_store}/products/search/",
                params=params,
            )
            if r.status_code != 200:
                logger.warning(f"⚠️ zakaz search '{query}' status {r.status_code}")
                return []
            results = (r.json() or {}).get("results") or []
        except Exception as e:
            logger.warning(f"⚠️ zakaz search '{query}' error: {e}")
            return []
        gate = "hasNutrition" if require_macros else "hasEnergy"
        out = []
        for item in results[:limit]:
            mapped = _map_product(item, self._search_store)
            if mapped and mapped[gate] and mapped["name"]:
                out.append(mapped)
        logger.info(f"🛒 zakaz search '{query}' -> {len(out)}/{len(results)} usable ({gate})")
        return out

    async def _product_in_store(self, store_id: str, ean: str) -> Optional[dict]:
        try:
            r = await self._client.get(f"/stores/{store_id}/products/{ean}/")
            if r.status_code != 200:
                return None
            product = (r.json() or {}).get("product")
            if not product:
                return None
            return _map_product(product, store_id)
        except Exception as e:
            logger.warning(f"⚠️ zakaz product {store_id}/{ean} error: {e}")
            return None

    async def barcode(self, ean: str, require_macros: bool = True) -> Optional[dict]:
        code = gtin14(ean)
        gate = "hasNutrition" if require_macros else "hasEnergy"
        for store_id in self._barcode_stores:
            mapped = await self._product_in_store(store_id, code)
            if mapped and mapped[gate]:
                logger.info(f"🔎 zakaz barcode {code} found in store {store_id}")
                return mapped
        logger.info(f"🔎 zakaz barcode {code} not found (checked {len(self._barcode_stores)} stores)")
        return None
