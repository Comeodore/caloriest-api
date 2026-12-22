import logging
from typing import Optional

import httpx

from app.nutrition import KJ_PER_KCAL, alcohol_grams, resolve_zero_macro
from app.sources import get_json

logger = logging.getLogger(__name__)

BASE_URL = "https://world.openfoodfacts.org"
USER_AGENT = "Caloriest/1.0 (hello@caloriest.app)"
FIELDS = "product_name,brands,nutriments,nutrition_data_per,image_front_url"


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) else None


class OpenFoodFactsClient:
    def __init__(self, timeout: float):
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=timeout,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def barcode(self, ean: str) -> Optional[dict]:
        data = await get_json(self._client, f"/api/v2/product/{ean}.json", self._timeout, {"fields": FIELDS})
        if not data or data.get("status") != 1:
            logger.info(f"🌍 OFF barcode {ean} not found")
            return None
        product = data.get("product") or {}
        nutriments = product.get("nutriments") or {}

        kcal = _num(nutriments.get("energy-kcal_100g"))
        if kcal is None:
            kj = _num(nutriments.get("energy-kj_100g"))
            if kj is None:
                kj = _num(nutriments.get("energy_100g"))
            kcal = round(kj / KJ_PER_KCAL, 1) if kj is not None else None
        name = (product.get("product_name") or "").strip() or None
        if kcal is None and not name:
            logger.info(f"🌍 OFF barcode {ean} has neither energy nor a name -> miss")
            return None

        per100 = {
            "kcal": kcal,
            "protein": _num(nutriments.get("proteins_100g")),
            "fat": _num(nutriments.get("fat_100g")),
            "carbs": _num(nutriments.get("carbohydrates_100g")),
        }
        alcohol = alcohol_grams(_num(nutriments.get("alcohol_100g")) or 0.0)
        derived = resolve_zero_macro(per100, alcohol)

        per_unit = (product.get("nutrition_data_per") or "").strip().lower()
        is_liquid = True if per_unit == "100ml" else (False if per_unit == "100g" else None)
        brand = (product.get("brands") or "").split(",")[0].strip() or None
        logger.info(f"🌍 OFF barcode {ean} found")
        return {
            "provenance": "off",
            "ean": ean,
            "name": name,
            "brand": brand,
            "per100g": per100,
            "alcohol": alcohol,
            "isLiquid": is_liquid,
            "hasEnergy": kcal is not None,
            "hasNutrition": all(per100[k] is not None for k in ("kcal", "protein", "fat", "carbs")),
            "macrosDerived": derived,
            "imageURL": (product.get("image_front_url") or "").strip() or None,
        }
