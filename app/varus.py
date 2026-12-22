import json
import logging
import re
from typing import List, Optional, Tuple

import httpx

from app.nutrition import alcohol_limit, resolve_zero_macro, usable_label
from app.sources import Found, SourceUnavailable, get_json, gtin14, has_check_digit, is_internal, retail_code

logger = logging.getLogger(__name__)

BASE_URL = "https://varus.ua"
SEARCH_PATH = "/api/catalog/vue_storefront_catalog_2/product_v2/_search"
IMAGE_SIZE = 300
IMAGE_SIZE_LARGE = 1140
_FIELDS = "sku,name,barCode,brand_data.name,energyKcal,protein,fat,carb,weight,volume,fv_image_timestamp"
_MACROS = ("protein", "fat", "carb")
_NO_BRAND = "без бренду"
_SKU = re.compile(r"[A-Za-z0-9]{1,64}")

_PER_100 = r"100\s*(?:гр|г|мл)\.?"
_AMOUNT = rf"(\d+(?:[.,]\d+)?)\s*(?:(ккал|кдж|гр|г)\.?(?:\s*/?\s*{_PER_100})?|/\s*{_PER_100})?"
_ONE_AMOUNT = re.compile(_AMOUNT)
_TWO_AMOUNTS = re.compile(rf"{_AMOUNT}[\s,;/(~]*{_AMOUNT}[\s)*]*")
_NAME_SIZE = re.compile(r"\d\s*(мл|л|кг|гр|г)\b", re.IGNORECASE)

# Names here begin with the kind of the product, so chips with sea salt do not count as salt.
_MAY_BE_EMPTY = re.compile(
    r"(?:напій|вода|чай|кава|сіль|сода|лід|розпушувач|амоній|стевія|підсолоджувач|цукрозамінник|замінник цукру"
    r"|цукор динний)\b",
    re.IGNORECASE,
)
_SAYS_ALCOHOL = re.compile(r"(?<!без)алкогольн|спиртн", re.IGNORECASE)


def _amounts(text) -> dict:
    """Unit -> number of a text such as "550 ккал/100г". Empty for anything not plainly per 100 g or 100 ml."""
    s = str(text if text is not None else "").strip().lower()
    m = _ONE_AMOUNT.fullmatch(s) or _TWO_AMOUNTS.fullmatch(s)
    if not m:
        return {}
    groups = m.groups()
    found = {unit or "": float(value.replace(",", ".")) for value, unit in zip(groups[::2], groups[1::2])}
    if len(groups) > 2 and set(found) != {"ккал", "кдж"}:
        return {}
    return found


def _grams(text) -> Optional[float]:
    found = _amounts(text)
    return found.get("г", found.get("гр", found.get("")))


def _numbers(item: dict, name: str) -> Tuple[dict, List[str]]:
    """What the label says per 100 g where it is possible, and the macros it left out because they are zero."""
    macros = {"protein": _grams(item.get("protein")), "fat": _grams(item.get("fat")), "carbs": _grams(item.get("carb"))}
    energy = _amounts(item.get("energyKcal"))
    kcal = energy.get("ккал", energy.get(""))
    if kcal is None and None not in macros.values():
        # This field says kJ mostly by mistake, about a number in kcal. usable_label tells by the macros which it is.
        kcal = energy.get("кдж")
    label = {"kcal": kcal, **macros}
    derived = resolve_zero_macro(label)
    per100 = usable_label(label, name)
    if all(value == 0 for value in per100.values()) and not _may_be_empty(name):
        logger.warning(f"⚠️ varus label has zero for everything: '{name}'")
        per100 = dict.fromkeys(per100)
    return per100, derived


def _may_be_empty(name: str) -> bool:
    """Whether a product of this name can really have no energy. The shop also writes zeros for spices and vodka."""
    return bool(_MAY_BE_EMPTY.match(name)) and not alcohol_limit(name) and not _SAYS_ALCOHOL.search(name)


def _size(v) -> Optional[float]:
    try:
        return float(v) or None
    except (TypeError, ValueError):
        return None


def _is_own(code: str) -> bool:
    """Whether a GTIN-14 has the prefix VARUS gives its own brand. Its weighed goods have 21 to 27."""
    return code.startswith("020")


def _ean(item: dict) -> Optional[str]:
    digits = str(item.get("barCode") or "").strip()
    if not (digits.isascii() and digits.isdigit()):
        return None
    code = gtin14(digits)
    if len(digits) == 13 and _is_own(code) and has_check_digit(code):
        return code
    return retail_code(digits)


def _spellings(code: str) -> List[str]:
    """How the shop may write a code from gtin14(): it does not pad. Empty for a code that is not one of its goods."""
    if not code.isdigit() or len(code) != 14 or (is_internal(code) and not _is_own(code)):
        return []
    return [code[-length:] for length in (8, 12, 13) if not code[:-length].strip("0")]


def _is_liquid(name: str, volume: Optional[float], weight: Optional[float]) -> Optional[bool]:
    # The name first: some "1 л" cartons carry only a weight, and some "900 г" ones a volume as well.
    sizes = _NAME_SIZE.findall(name)
    if sizes:
        return sizes[-1].lower() in ("мл", "л")
    if volume:
        return True
    if weight:
        return False
    return None


def _image_url(item: dict, size: int) -> Optional[str]:
    if not item.get("fv_image_timestamp"):
        return None
    return f"{BASE_URL}/img/product/{size}/{size}/{item['sku']}"


def _map_product(item: dict) -> Optional[dict]:
    sku = str(item.get("sku") or "")
    if not _SKU.fullmatch(sku):
        return None
    name = (item.get("name") or "").strip()
    per100, derived = _numbers(item, name)
    brand = ((item.get("brand_data") or {}).get("name") or "").strip()
    ean = _ean(item)
    weight, volume = _size(item.get("weight")), _size(item.get("volume"))
    liquid = _is_liquid(name, volume, weight)
    return {
        "provenance": "varus",
        "id": sku,
        "ean": ean,
        "barcodes": [ean] if ean else [],
        "name": name or None,
        "brand": brand if brand and brand.lower() != _NO_BRAND else None,
        "per100g": per100,
        "isLiquid": liquid,
        "weight": weight,
        "packSize": (volume or weight) if liquid else (weight or volume),
        "hasNutrition": all(per100[k] is not None for k in ("kcal", "protein", "fat", "carbs")),
        "macrosDerived": derived,
        "imageURL": _image_url(item, IMAGE_SIZE),
        "imageLargeURL": _image_url(item, IMAGE_SIZE_LARGE),
    }


class VarusClient:
    def __init__(self, timeout: float):
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"Accept-Language": "uk", "Accept": "application/json"},
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _find(self, query: dict, size: int) -> list:
        params = {
            "request": json.dumps({"query": query}, ensure_ascii=False, separators=(",", ":")),
            "size": size,
            "_source_include": _FIELDS,
        }
        data = await get_json(self._client, SEARCH_PATH, self._timeout, params)
        if data is None:  # nothing found is an empty list here
            raise SourceUnavailable("status 404")
        try:
            if data.get("timed_out") or data.get("_shards", {}).get("failed"):
                raise SourceUnavailable("partial answer")
            products = [_map_product(hit["_source"]) for hit in data["hits"]["hits"]]
        except (KeyError, TypeError, AttributeError) as e:
            raise SourceUnavailable("unexpected answer") from e
        return [product for product in products if product and product["name"]]

    async def search(self, query: str, limit: int = 30) -> list:
        # More than half of the catalogue has no nutrition; without the filter it would use up the limit.
        # One macro may be missing, because resolve_zero_macro can still fill it.
        found = await self._find(
            {
                "bool": {
                    "must": [{"match": {"name": {"query": query, "operator": "and"}}}],
                    "filter": [
                        {"exists": {"field": "energyKcal"}},
                        {
                            "bool": {
                                "should": [{"exists": {"field": field}} for field in _MACROS],
                                "minimum_should_match": 2,
                            }
                        },
                    ],
                }
            },
            limit,
        )
        out = [product for product in found if product["hasNutrition"]]
        logger.info(f"🟠 varus search '{query}' -> {len(out)}/{len(found)} usable")
        return out

    async def find(self, ean: str) -> Found:
        """The product with this barcode, or at least its name. A code VARUS cannot have is not asked."""
        code = gtin14(ean)
        spellings = _spellings(code)
        if not spellings:
            return Found()
        same = [p for p in await self._find({"terms": {"barCode": spellings}}, 10) if p["ean"] == code]
        complete = next((p for p in same if p["hasNutrition"]), None)
        logger.info(f"🔎 varus barcode {code} {'found' if complete else 'known by name' if same else 'not found'}")
        return Found(product=complete, known=None if complete else next(iter(same), None), asked=1)

    async def product(self, sku: str) -> Optional[dict]:
        if not _SKU.fullmatch(sku):
            return None
        return next((p for p in await self._find({"term": {"sku": sku}}, 10) if p["id"] == sku), None)
