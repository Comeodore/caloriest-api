import asyncio
import logging

logger = logging.getLogger(__name__)

KNOWN_COLLECTIONS = ("foods", "ingredients", "dishes", "diary")


def _is_quota_error(e) -> bool:
    m = str(e)
    return "RESOURCE_EXHAUSTED" in m or "429" in m


def _has_emoji(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _has_image(d) -> bool:
    v = d.get("imageURL")
    return isinstance(v, str) and bool(v.strip())


def _emoji_str(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def _norm_key(name, brand) -> str:
    n = (name or "").strip().lower()
    b = (brand or "").strip().lower()
    return b + "\x1f" + n


class _BudgetReached(Exception):
    pass


class _QuotaStop(Exception):
    pass


class EmojiResolver:
    def __init__(self, gemini):
        self._gemini = gemini
        self._cache = {}
        self.gemini_calls = 0

    def seed(self, name, brand, emoji):
        if _has_emoji(emoji):
            self._cache.setdefault(_norm_key(name, brand), emoji.strip())

    def has(self, name, brand) -> bool:
        return _norm_key(name, brand) in self._cache

    async def resolve(self, name, brand):
        key = _norm_key(name, brand)
        if key in self._cache:
            return self._cache[key], False
        emoji = await self._gemini.pick_emoji(name, brand)
        self.gemini_calls += 1
        self._cache[key] = emoji
        return emoji, True


class EmojiBackfiller:
    def __init__(self, firestore_client, gemini, *, collections, delay_seconds=2.0, max_per_run=0):
        self._fs = firestore_client
        self._gemini = gemini
        self._collections = {c for c in collections if c in KNOWN_COLLECTIONS}
        self._delay = delay_seconds
        self._max = max_per_run
        self._running = False
        self._force = False
        self._eff_delay = delay_seconds
        self.last_summary = None

    @property
    def running(self) -> bool:
        return self._running

    async def run(self, reason: str = "scheduled", force: bool = False, delay_override=None) -> dict:
        if self._running:
            return {"status": "already_running"}
        if not self._fs.enabled:
            return {"status": "firestore_unavailable"}
        if not self._gemini.enabled:
            return {"status": "gemini_disabled"}

        self._running = True
        self._force = force
        self._eff_delay = delay_override if (delay_override and delay_override > 0) else self._delay
        resolver = EmojiResolver(self._gemini)
        summary = {
            "status": "completed",
            "reason": reason,
            "force": force,
            "delay": self._eff_delay,
            "scanned": 0,
            "skipped_with_image": 0,
            "skipped_changed": 0,
            "gemini_calls": 0,
            "errors": 0,
            "updated": {"foods": 0, "ingredients": 0, "dishes": 0, "dish_ingredients": 0, "diary": 0},
        }
        logger.info(
            f"🎨 emoji backfill start (reason={reason}, force={force}, delay={self._eff_delay}s, "
            f"collections={sorted(self._collections)})"
        )
        try:
            for coll in ("foods", "ingredients"):
                if coll in self._collections:
                    await self._fill_flat(coll, resolver, summary)
            if "dishes" in self._collections:
                await self._fill_dishes(resolver, summary)
            if "diary" in self._collections:
                await self._fill_flat("diary", resolver, summary)
        except _BudgetReached:
            summary["status"] = "partial_max_reached"
        except _QuotaStop:
            summary["status"] = "stopped_rate_limited"
        finally:
            summary["gemini_calls"] = resolver.gemini_calls
            self.last_summary = summary
            self._force = False
            self._running = False
        logger.info(f"✅ emoji backfill done: {summary}")
        return summary

    def _load(self, coll):
        db = self._fs.client()
        return [(snap, snap.to_dict() or {}) for snap in db.collection_group(coll).stream()]

    async def _pick(self, resolver, name, brand, summary):
        name = (name or "").strip()
        if not name:
            return None
        if not resolver.has(name, brand) and self._max and resolver.gemini_calls >= self._max:
            raise _BudgetReached()
        try:
            emoji, called = await resolver.resolve(name, brand)
        except Exception as e:
            if _is_quota_error(e):
                logger.warning("⏹ emoji backfill stopping early — Gemini quota exhausted")
                raise _QuotaStop()
            summary["errors"] += 1
            logger.warning(f"⚠️ emoji pick failed '{name[:40]}': {e}")
            return None
        if called:
            await asyncio.sleep(self._eff_delay)
        return emoji

    async def _fill_flat(self, coll, resolver, summary):
        docs = await asyncio.to_thread(self._load, coll)
        if not self._force:
            for _, d in docs:
                resolver.seed(d.get("name"), d.get("brand"), d.get("emoji"))
        for snap, d in docs:
            summary["scanned"] += 1
            existing = _emoji_str(d.get("emoji"))
            if not self._force and existing:
                continue
            if _has_image(d):
                summary["skipped_with_image"] += 1
                continue
            emoji = await self._pick(resolver, d.get("name"), d.get("brand"), summary)
            if not emoji or emoji == existing:
                continue
            try:
                written = await asyncio.to_thread(self._fs.update_if_unchanged, snap, {"emoji": emoji})
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ {coll} update failed '{(d.get('name') or '')[:40]}': {type(e).__name__}")
                continue
            if written:
                summary["updated"][coll] += 1
            else:
                summary["skipped_changed"] += 1
        logger.info(f"🎨 [{coll}] scanned={len(docs)} updated={summary['updated'].get(coll, 0)}")

    async def _fill_dishes(self, resolver, summary):
        docs = await asyncio.to_thread(self._load, "dishes")
        if not self._force:
            for _, d in docs:
                resolver.seed(d.get("name"), None, d.get("emoji"))
                for ing in d.get("ingredients") or []:
                    if isinstance(ing, dict):
                        resolver.seed(ing.get("name"), ing.get("brand"), ing.get("emoji"))
        for snap, d in docs:
            summary["scanned"] += 1
            update = {}
            existing_dish = _emoji_str(d.get("emoji"))
            if self._force or not existing_dish:
                emoji = await self._pick(resolver, d.get("name"), None, summary)
                if emoji and emoji != existing_dish:
                    update["emoji"] = emoji
            new_list = []
            filled = 0
            for ing in d.get("ingredients") or []:
                if not isinstance(ing, dict):
                    new_list.append(ing)
                    continue
                existing_ing = _emoji_str(ing.get("emoji"))
                if not self._force and existing_ing:
                    new_list.append(ing)
                    continue
                if _has_image(ing):
                    summary["skipped_with_image"] += 1
                    new_list.append(ing)
                    continue
                emoji = await self._pick(resolver, ing.get("name"), ing.get("brand"), summary)
                if emoji and emoji != existing_ing:
                    ing = {**ing, "emoji": emoji}
                    filled += 1
                new_list.append(ing)
            if filled:
                update["ingredients"] = new_list
            if not update:
                continue
            try:
                written = await asyncio.to_thread(self._fs.update_if_unchanged, snap, update)
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ dish update failed '{(d.get('name') or '')[:40]}': {type(e).__name__}")
                continue
            if not written:
                summary["skipped_changed"] += 1
                continue
            summary["updated"]["dish_ingredients"] += filled
            if "emoji" in update:
                summary["updated"]["dishes"] += 1
        logger.info(
            f"🎨 [dishes] scanned={len(docs)} updated={summary['updated']['dishes']} "
            f"dish_ingredients={summary['updated']['dish_ingredients']}"
        )
