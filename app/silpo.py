import asyncio
import logging
import re
from typing import Optional, Tuple

import httpx

from app.nutrition import resolve_zero_macro, usable_label
from app.sources import SourceUnavailable, drop, get_json, retail_code

logger = logging.getLogger(__name__)

BASE_URL = "https://sf-ecom-api.silpo.ua"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"
_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_LIQUID_UNIT = re.compile(r"\d\s*(мл|ml|л|l)\b", re.IGNORECASE)
_SOLID_UNIT = re.compile(r"\d\s*(кг|kg|гр|г|g)\b", re.IGNORECASE)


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


def _is_liquid(display_ratio: Optional[str]) -> Optional[bool]:
    s = display_ratio or ""
    if _LIQUID_UNIT.search(s):
        return True
    if _SOLID_UNIT.search(s):
        return False
    return None


_PACK_RATIO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l|кг|kg|гр|г|g)\b", re.IGNORECASE)


def _pack_size(display_ratio: Optional[str]) -> Optional[float]:
    m = _PACK_RATIO.search(display_ratio or "")
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    return value * 1000 if m.group(2).lower() in ("л", "l", "кг", "kg") else value


IMAGE_BASE = "https://images.silpo.ua/products"
IMAGE_SIZE = "300x300"
IMAGE_SIZE_LARGE = "600x600"


def _image_url(item: dict, size: str = IMAGE_SIZE) -> Optional[str]:
    icon = (item.get("icon") or "").strip()
    return f"{IMAGE_BASE}/{size}/{icon}" if icon else None


def _map_list_item(item: dict) -> Optional[dict]:
    pid = item.get("id")
    if not pid:
        return None
    return {
        "provenance": "silpo",
        "id": pid,
        "slug": item.get("slug"),
        "ext": item.get("externalProductId"),
        "name": (item.get("title") or "").strip() or None,
        "brand": (item.get("brandTitle") or "").strip() or None,
        "displayRatio": item.get("displayRatio"),
        "isLiquid": _is_liquid(item.get("displayRatio")),
        "packSize": _pack_size(item.get("displayRatio")),
        "per100g": {"kcal": None, "protein": None, "fat": None, "carbs": None},
        "hasEnergy": False,
        "hasNutrition": False,
        "imageURL": _image_url(item),
        "imageLargeURL": _image_url(item, IMAGE_SIZE_LARGE),
    }


def _parse_nutrient(detail: dict) -> dict:
    per100 = {"kcal": None, "protein": None, "fat": None, "carbs": None}
    for group in detail.get("attributeGroups") or []:
        if group.get("key") != "nutrient":
            continue
        for attr in group.get("attributes") or []:
            key = (attr.get("attribute") or {}).get("key")
            value = (attr.get("value") or {}).get("title")
            if key == "calorie":
                head = str(value).split("/", 1)[0] if value is not None else None
                per100["kcal"] = _num(head)
            elif key == "proteins":
                per100["protein"] = _num(value)
            elif key == "fats":
                per100["fat"] = _num(value)
            elif key == "carbohydrates":
                per100["carbs"] = _num(value)
    return per100


def _barcodes(detail: dict) -> list:
    """The list mixes EAN codes with Silpo's own codes and those of whole cases."""
    codes = (retail_code(raw) for raw in detail.get("barcodes") or [])
    return list(dict.fromkeys(code for code in codes if code))


class SilpoClient:
    def __init__(self, timeout: float, branch_id: str, max_concurrent_detail: int = 5):
        self._branch = branch_id
        self._timeout = timeout
        self._sem = asyncio.Semaphore(max_concurrent_detail)
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "uk", "Accept": "application/json"},
            timeout=timeout,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def search(self, query: str, limit: int = 20) -> list:
        params = {"search": query, "limit": limit, "offset": 0}
        data = await get_json(self._client, f"/v1/uk/branches/{self._branch}/products", self._timeout, params)
        items = (data or {}).get("items") or []
        out = [m for m in (_map_list_item(i) for i in items) if m and m["name"]]
        logger.info(f"🟢 silpo search '{query}' -> {len(out)} items")
        return out

    async def detail(self, product_id: str) -> Optional[dict]:
        async with self._sem:
            path = f"/v1/uk/branches/{self._branch}/products/{product_id}"
            detail = await get_json(self._client, path, self._timeout)
        if not detail:
            return None
        name = (detail.get("title") or "").strip() or None
        label = _parse_nutrient(detail)
        derived = resolve_zero_macro(label)
        per100 = usable_label(label, name)
        return {
            "provenance": "silpo",
            "id": product_id,
            "slug": detail.get("slug"),
            "ext": detail.get("externalProductId"),
            "barcodes": _barcodes(detail),
            "name": name,
            "brand": (detail.get("brandTitle") or "").strip() or None,
            "country": (detail.get("countryOfOrigin") or None),
            "displayRatio": detail.get("displayRatio"),
            "isLiquid": _is_liquid(detail.get("displayRatio")),
            "packSize": _pack_size(detail.get("displayRatio")),
            "per100g": per100,
            "hasEnergy": label["kcal"] is not None,
            "hasNutrition": all(per100[k] is not None for k in ("kcal", "protein", "fat", "carbs")),
            "macrosDerived": derived,
            "imageURL": _image_url(detail),
            "imageLargeURL": _image_url(detail, IMAGE_SIZE_LARGE),
        }

    async def enrich(self, items: list, top_k: int, deadline: float) -> Tuple[list, bool]:
        """The first `top_k` items with their nutrition, and whether every one was answered by `deadline` (loop time)."""
        tasks = [asyncio.create_task(self.detail(item["id"])) for item in items[:top_k]]
        if not tasks:
            return [], True
        try:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            answered = [task for task in tasks if task.done() and not task.exception()]
        finally:
            await drop(tasks)
        if len(answered) < len(tasks):
            logger.warning(f"⚠️ silpo answered {len(answered)}/{len(tasks)} details")
        if not answered:
            raise SourceUnavailable("no detail answered")
        details = [task.result() for task in answered]
        return [d for d in details if d and d["hasNutrition"]], len(answered) == len(tasks)
