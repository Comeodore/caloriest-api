import asyncio
import logging
from typing import Optional

from app.text import dedup_key
from app.zakaz import gtin14

logger = logging.getLogger(__name__)

SKIP_SOURCES = {"userCreated"}


def _has_image(d) -> bool:
    v = d.get("imageURL")
    return isinstance(v, str) and bool(v.strip())


def _clean(v) -> Optional[str]:
    s = (v or "").strip() if isinstance(v, str) else ""
    return s or None


class ImageResolver:
    def __init__(self, zakaz, silpo, db, public_base_url: str, delay_seconds: float):
        self._zakaz = zakaz
        self._silpo = silpo
        self._db = db
        self._base = public_base_url.rstrip("/")
        self._delay = delay_seconds
        self._by_barcode: dict = {}
        self._by_key: dict = {}
        self.lookups = 0

    def _url(self, slug: str) -> str:
        return f"{self._base}/v1/image/{slug}"

    async def _upsert(self, slug: str, name, brand, per100g: dict, barcode, is_liquid, source, image_url) -> None:
        await self._db.upsert_product(
            slug,
            name,
            brand,
            per100g.get("kcal"),
            per100g.get("protein"),
            per100g.get("fat"),
            per100g.get("carbs"),
            barcode=barcode,
            is_liquid=is_liquid,
            unit=None,
            source=source,
            image_url=image_url,
        )

    async def by_barcode(self, barcode) -> Optional[str]:
        ean = gtin14(_clean(barcode) or "")
        if not ean:
            return None
        if ean in self._by_barcode:
            return self._by_barcode[ean]
        url = None
        row = await self._db.get_product_by_barcode(ean)
        if row and row.get("image_url"):
            url = self._url(row["slug"])
        else:
            self.lookups += 1
            mapped = await self._zakaz.barcode(ean, require_macros=False)
            await asyncio.sleep(self._delay)
            if mapped and mapped.get("imageURL"):
                slug = f"zakaz:{mapped.get('ean') or ean}"
                await self._upsert(
                    slug,
                    mapped.get("name"),
                    mapped.get("brand"),
                    mapped["per100g"],
                    mapped.get("ean") or ean,
                    mapped.get("isLiquid"),
                    "zakaz",
                    mapped.get("imageLargeURL") or mapped["imageURL"],
                )
                url = self._url(slug)
        self._by_barcode[ean] = url
        return url

    async def by_name(self, name, brand) -> Optional[str]:
        name = _clean(name)
        if not name:
            return None
        brand = _clean(brand)
        key = dedup_key(name, brand)
        if not key:
            return None
        if key in self._by_key:
            return self._by_key[key]
        query = f"{brand} {name}".strip() if brand else name
        url = None

        self.lookups += 1
        zres = await self._zakaz.search(query, 10, require_macros=False)
        await asyncio.sleep(self._delay)
        for m in zres:
            if dedup_key(m.get("name"), m.get("brand")) == key and m.get("imageURL"):
                slug = f"zakaz:{m['ean']}"
                await self._upsert(
                    slug, m.get("name"), m.get("brand"), m["per100g"], m.get("ean"), m.get("isLiquid"), "zakaz",
                    m.get("imageLargeURL") or m["imageURL"]
                )
                url = self._url(slug)
                break

        if url is None:
            self.lookups += 1
            slist = await self._silpo.search(query, 10)
            await asyncio.sleep(self._delay)
            for m in slist:
                if dedup_key(m.get("name"), m.get("brand")) == key and m.get("imageURL"):
                    slug = f"silpo:{m['id']}"
                    await self._upsert(
                        slug, m.get("name"), m.get("brand"), m["per100g"], None, m.get("isLiquid"), "silpo",
                        m.get("imageLargeURL") or m["imageURL"]
                    )
                    url = self._url(slug)
                    break

        self._by_key[key] = url
        return url

    async def resolve(self, name, brand, barcode) -> Optional[str]:
        url = await self.by_barcode(barcode)
        if url:
            return url
        return await self.by_name(name, brand)


class ImageBackfiller:
    def __init__(self, firestore_client, zakaz, silpo, db, *, public_base_url: str, delay_seconds: float = 0.15):
        self._fs = firestore_client
        self._zakaz = zakaz
        self._silpo = silpo
        self._db = db
        self._base = public_base_url
        self._delay = delay_seconds
        self._running = False
        self.last_summary = None

    @property
    def running(self) -> bool:
        return self._running

    def _load(self, coll):
        db = self._fs.client()
        return [(snap, snap.to_dict() or {}) for snap in db.collection_group(coll).stream()]

    async def run(self, reason: str = "forced") -> dict:
        if self._running:
            return {"status": "already_running"}
        if not self._fs.enabled:
            return {"status": "firestore_unavailable"}
        self._running = True
        resolver = ImageResolver(self._zakaz, self._silpo, self._db, self._base, self._delay)
        summary = {
            "status": "completed",
            "reason": reason,
            "scanned": 0,
            "retailer_lookups": 0,
            "skipped_changed": 0,
            "errors": 0,
            "updated": {"foods": 0, "ingredients": 0, "diary": 0, "dish_ingredients": 0},
            "unmatched": {"foods": 0, "ingredients": 0, "diary": 0, "dish_ingredients": 0},
        }
        logger.info(f"🖼️ image backfill start (reason={reason})")
        try:
            food_images = await self._fill_flat("foods", resolver, summary, collect_paths=True)
            await self._fill_flat("ingredients", resolver, summary)
            await self._fill_diary(resolver, summary, food_images)
            await self._fill_dishes(resolver, summary)
        except Exception as e:
            summary["status"] = "failed"
            summary["error"] = str(e)
            logger.warning(f"⚠️ image backfill aborted: {e}")
        finally:
            summary["retailer_lookups"] = resolver.lookups
            self.last_summary = summary
            self._running = False
        logger.info(f"✅ image backfill done: {summary}")
        return summary

    async def _fill_flat(self, coll, resolver, summary, collect_paths: bool = False) -> dict:
        images = {}
        docs = await asyncio.to_thread(self._load, coll)
        for snap, d in docs:
            summary["scanned"] += 1
            if _has_image(d):
                if collect_paths:
                    images[snap.reference.path] = d["imageURL"]
                continue
            if (d.get("source") or "") in SKIP_SOURCES:
                continue
            try:
                url = await resolver.resolve(d.get("name"), d.get("brand"), d.get("barcode"))
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ image resolve failed '{(d.get('name') or '')[:40]}': {e}")
                continue
            if not url:
                summary["unmatched"][coll] += 1
                continue
            try:
                written = await asyncio.to_thread(self._fs.update_if_unchanged, snap, {"imageURL": url})
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ {coll} update failed '{(d.get('name') or '')[:40]}': {type(e).__name__}")
                continue
            if not written:
                summary["skipped_changed"] += 1
                continue
            summary["updated"][coll] += 1
            if collect_paths:
                images[snap.reference.path] = url
        logger.info(f"🖼️ [{coll}] scanned={len(docs)} updated={summary['updated'][coll]} unmatched={summary['unmatched'][coll]}")
        return images

    async def _fill_diary(self, resolver, summary, food_images: dict) -> None:
        docs = await asyncio.to_thread(self._load, "diary")
        for snap, d in docs:
            summary["scanned"] += 1
            if _has_image(d):
                continue
            url = None
            food_id = _clean(d.get("foodId"))
            if food_id:
                user_path = snap.reference.parent.parent.path
                url = food_images.get(f"{user_path}/{food_id}")
            if not url and not food_id:
                try:
                    url = await resolver.by_name(d.get("name"), d.get("brand"))
                except Exception as e:
                    summary["errors"] += 1
                    logger.warning(f"⚠️ diary resolve failed '{(d.get('name') or '')[:40]}': {e}")
                    continue
            if not url:
                summary["unmatched"]["diary"] += 1
                continue
            try:
                written = await asyncio.to_thread(self._fs.update_if_unchanged, snap, {"imageURL": url})
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ diary update failed: {type(e).__name__}")
                continue
            if written:
                summary["updated"]["diary"] += 1
            else:
                summary["skipped_changed"] += 1
        logger.info(f"🖼️ [diary] scanned={len(docs)} updated={summary['updated']['diary']} unmatched={summary['unmatched']['diary']}")

    async def _fill_dishes(self, resolver, summary) -> None:
        docs = await asyncio.to_thread(self._load, "dishes")
        for snap, d in docs:
            summary["scanned"] += 1
            new_list = []
            filled = 0
            for ing in d.get("ingredients") or []:
                if not isinstance(ing, dict) or _has_image(ing):
                    new_list.append(ing)
                    continue
                try:
                    url = await resolver.resolve(ing.get("name"), ing.get("brand"), ing.get("barcode"))
                except Exception as e:
                    summary["errors"] += 1
                    logger.warning(f"⚠️ dish ingredient resolve failed '{(ing.get('name') or '')[:40]}': {e}")
                    new_list.append(ing)
                    continue
                if url:
                    ing = {**ing, "imageURL": url}
                    filled += 1
                else:
                    summary["unmatched"]["dish_ingredients"] += 1
                new_list.append(ing)
            if not filled:
                continue
            try:
                written = await asyncio.to_thread(self._fs.update_if_unchanged, snap, {"ingredients": new_list})
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ dish update failed '{(d.get('name') or '')[:40]}': {type(e).__name__}")
                continue
            if written:
                summary["updated"]["dish_ingredients"] += filled
            else:
                summary["skipped_changed"] += 1
        logger.info(f"🖼️ [dishes] dish_ingredients updated={summary['updated']['dish_ingredients']} unmatched={summary['unmatched']['dish_ingredients']}")
