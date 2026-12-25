"""The emoji that the service gives by itself, every night, to the products and recipes of the accounts that have none.

The job reads the rows of every account, asks Gemini while it holds nothing, and writes through Server.fill: only a row
that is still as it was read, and one transaction with one step of the revision for an account, which is how its phones
hear of it. It never touches a number: an emoji only decorates.
"""
import asyncio
import logging
from typing import Optional

logger = logging.getLogger(__name__)


def _is_quota_error(e) -> bool:
    m = str(e)
    return "RESOURCE_EXHAUSTED" in m or "429" in m


def _clean(v) -> Optional[str]:
    s = (v or "").strip() if isinstance(v, str) else ""
    return s or None


def _norm_key(name, brand) -> str:
    n = (name or "").strip().lower()
    b = (brand or "").strip().lower()
    return b + "\x1f" + n


class _Stop(Exception):
    """The run ends here with this status. What was found for the account at hand is still written."""

    def __init__(self, status: str):
        self.status = status


class EmojiResolver:
    def __init__(self, gemini):
        self._gemini = gemini
        self._cache = {}
        self.gemini_calls = 0

    def seed(self, name, brand, emoji):
        if _clean(emoji):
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
    """A product gets an emoji when it has neither an emoji nor a picture, a recipe when it has no emoji. The same name
    and brand get the same emoji in every account, and Gemini is asked once for them. `force` picks every emoji anew.
    One run at a time, account after account; `last_summary` is what the status route shows."""

    def __init__(self, server, gemini, *, delay_seconds=2.0, max_per_run=0):
        self._server = server
        self._gemini = gemini
        self._delay = delay_seconds
        self._max = max_per_run
        self._running = False
        self._force = False
        self._eff_delay = delay_seconds
        self._resolver = None
        self.last_summary = None

    @property
    def running(self) -> bool:
        return self._running

    async def run(self, reason: str = "scheduled", force: bool = False, delay_override=None) -> dict:
        if self._running:
            return {"status": "already_running"}
        if not self._gemini.enabled:
            return {"status": "gemini_disabled"}
        self._running = True
        self._force = force
        self._eff_delay = delay_override if (delay_override and delay_override > 0) else self._delay
        self._resolver = EmojiResolver(self._gemini)
        summary = {
            "status": "completed",
            "reason": reason,
            "force": force,
            "delay": self._eff_delay,
            "scanned": 0,
            "skipped_with_image": 0,
            "skipped": 0,
            "gemini_calls": 0,
            "errors": 0,
            "updated": {"foods": 0, "recipes": 0},
        }
        logger.info(f"🎨 emoji backfill start (reason={reason}, force={force}, delay={self._eff_delay}s)")
        try:
            for user_id, rows in (await self._accounts()).items():
                fills = []
                try:
                    await self._look(rows, fills, summary)
                except _Stop:
                    await self._write(user_id, fills, summary)
                    raise
                await self._write(user_id, fills, summary)
        except _Stop as stop:
            summary["status"] = stop.status
        except Exception as e:
            summary["status"] = "failed"
            logger.warning(f"⚠️ emoji backfill aborted: {type(e).__name__}")  # its text can name a product
        finally:
            summary["gemini_calls"] = self._resolver.gemini_calls
            self.last_summary = summary
            self._running = False
        logger.info(f"✅ emoji backfill done: {summary}")
        return summary

    async def _accounts(self) -> dict:
        """{user id: [(table, row)]}, in the order they are worked on."""
        pool = self._server.pool
        tables = {
            "foods": await pool.fetch("SELECT user_id, id, name, brand, emoji, has_image FROM foods ORDER BY user_id, id"),
            "recipes": await pool.fetch(
                "SELECT user_id, id, name, NULL AS brand, emoji, false AS has_image FROM recipes ORDER BY user_id, id"
            ),
        }
        accounts = {}
        for table, rows in tables.items():
            for row in rows:
                if not self._force:
                    self._resolver.seed(row["name"], row["brand"], row["emoji"])
                accounts.setdefault(row["user_id"], []).append((table, row))
        return accounts

    async def _look(self, rows, fills: list, summary: dict) -> None:
        """Adds to `fills` what Server.fill should write for these rows of one account."""
        for table, row in rows:
            summary["scanned"] += 1
            existing = _clean(row["emoji"])
            if not self._force and existing:
                continue
            if row["has_image"]:
                summary["skipped_with_image"] += 1
                continue
            emoji = await self._pick(row["name"], row["brand"], summary)
            if not emoji or emoji == existing:
                continue
            was = {"name": row["name"], "emoji": row["emoji"]}
            if table == "foods":
                was |= {"brand": row["brand"], "hasImage": False}
            fills.append((table, row["id"], was, {"emoji": emoji}))

    async def _pick(self, name, brand, summary):
        resolver = self._resolver
        if not resolver.has(name, brand) and self._max and resolver.gemini_calls >= self._max:
            raise _Stop("partial_max_reached")
        try:
            emoji, called = await resolver.resolve(name, brand)
        except Exception as e:
            if _is_quota_error(e):
                logger.warning("⏹ emoji backfill stopping early — Gemini quota exhausted")
                raise _Stop("stopped_rate_limited")
            summary["errors"] += 1
            logger.warning(f"⚠️ emoji pick failed: {type(e).__name__}")
            return None
        if called:
            await asyncio.sleep(self._eff_delay)
        return emoji

    async def _write(self, user_id, fills: list, summary: dict) -> None:
        """`skipped` counts the rows that were edited or deleted meanwhile, and those the schema refused."""
        if not fills:
            return
        try:
            written = await self._server.fill(user_id, fills)
        except Exception as e:
            summary["errors"] += 1
            logger.warning(f"⚠️ emoji backfill: an account was not written: {type(e).__name__}")
            return
        for (table, *_), done in zip(fills, written):
            if done:
                summary["updated"][table] += 1
            else:
                summary["skipped"] += 1
