import logging

from app.text import dedup_key, strip_brand_from_name, strip_pack_size

logger = logging.getLogger(__name__)


def _unify(item: dict) -> dict:
    prov = item["provenance"]
    if prov == "zakaz":
        slug = f"zakaz:{item['ean']}"
    else:
        slug = f"silpo:{item['id']}"
    name = strip_pack_size(strip_brand_from_name(item.get("name"), item.get("brand")))
    return {
        "slug": slug,
        "source": prov,
        "name": name,
        "brand": item.get("brand"),
        "kcal100": item["per100g"].get("kcal"),
        "isLiquid": item.get("isLiquid"),
        "packSize": item.get("packSize"),
        "per100g": item["per100g"],
        "barcode": item.get("ean"),
        "weight": item.get("weight"),
        "imageURL": item.get("imageURL"),
        "raw": item,
    }


def merge_results(zakaz_items: list, silpo_items: list) -> list:
    seen = set()
    out = []
    dropped = 0
    for item in zakaz_items:
        u = _unify(item)
        key = dedup_key(u["name"], u["brand"])
        if key and key in seen:
            dropped += 1
            continue
        if key:
            seen.add(key)
        out.append(u)
    for item in silpo_items:
        u = _unify(item)
        key = dedup_key(u["name"], u["brand"])
        if key and key in seen:
            dropped += 1
            continue
        if key:
            seen.add(key)
        out.append(u)
    logger.info(f"🔀 merged zakaz={len(zakaz_items)} silpo={len(silpo_items)} -> {len(out)} (deduped {dropped})")
    return out
