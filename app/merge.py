import logging

from app.sources import gtin14
from app.text import dedup_key, strip_brand_from_name, strip_pack_size

logger = logging.getLogger(__name__)


def _unify(item: dict) -> dict:
    prov = item["provenance"]
    if prov == "zakaz":
        slug = f"zakaz:{item['ean']}"
    else:
        slug = f"silpo:{item['id']}"
    codes = [gtin14(item.get("ean")), *(item.get("barcodes") or [])]
    name = strip_pack_size(strip_brand_from_name(item.get("name"), item.get("brand")))
    return {
        "slug": slug,
        "source": prov,
        "name": name,
        "brand": item.get("brand"),
        "kcal100": item["per100g"].get("kcal"),
        "isLiquid": item.get("isLiquid"),
        "packSize": item.get("packSize"),
        "byWeight": item.get("byWeight"),
        "per100g": item["per100g"],
        "barcodes": [code for code in codes if code],
        "weight": item.get("weight"),
        "imageURL": item.get("imageURL"),
        "raw": item,
    }


def merge_results(zakaz_items: list, silpo_items: list) -> list:
    """Both lists without repeats: a product repeats another when they share a barcode or a name."""
    seen = set()
    out = []
    dropped = 0
    for item in [*zakaz_items, *silpo_items]:
        u = _unify(item)
        key = dedup_key(u["name"], u["brand"])
        marks = {*u["barcodes"], f"name {key}"} if key else {*u["barcodes"]}
        if marks & seen:
            dropped += 1
        else:
            out.append(u)
        seen |= marks
    logger.info(f"🔀 merged zakaz={len(zakaz_items)} silpo={len(silpo_items)} -> {len(out)} (deduped {dropped})")
    return out
