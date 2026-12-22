import itertools
import logging

from app.sources import gtin14, is_internal
from app.text import dedup_key, strip_brand_from_name, strip_pack_size

logger = logging.getLogger(__name__)


def slug_for(item: dict) -> str:
    """zakaz and Open Food Facts are asked by barcode, the other shops by their own number."""
    prov = item["provenance"]
    return f"{prov}:{item['ean'] if prov in ('zakaz', 'off') else item['id']}"


def _unify(item: dict) -> dict:
    prov = item["provenance"]
    codes = [gtin14(item.get("ean")), *(item.get("barcodes") or [])]
    name = strip_pack_size(strip_brand_from_name(item.get("name"), item.get("brand")))
    return {
        "slug": slug_for(item),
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


def merge_results(*shops: list) -> list:
    """The products of all shops without repeats: a product repeats another when they share a barcode or a name."""
    seen = set()
    out = []
    dropped = 0
    for item in itertools.chain(*shops):
        u = _unify(item)
        key = dedup_key(u["name"], u["brand"])
        # The own code of one shop can be another product in the next one.
        marks = {f"{u['source']} {code}" if is_internal(code) else code for code in u["barcodes"]}
        if key:
            marks.add(f"name {key}")
        if marks & seen:
            dropped += 1
        else:
            out.append(u)
        seen |= marks
    logger.info(f"🔀 merged {'+'.join(str(len(items)) for items in shops)} -> {len(out)} (deduped {dropped})")
    return out
