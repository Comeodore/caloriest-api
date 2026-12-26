"""The emoji that the service gives by itself to the products and recipes of the accounts.

A product gets one while it has neither an emoji nor a picture. A recipe always has the emoji that app/emoji.py chooses
for its name and main ingredients: no app lets the user choose it, and released ones copy the emoji of the first
ingredient into a new recipe. So a recipe with another emoji than the choice is corrected, also to none, and a renamed
one is chosen anew.

One way of working, started twice: for every account each night or when the operator asks (`run`), and for one account
a few seconds after a phone wrote a product or a recipe of it (`changed`, `work`). It reads the rows of an account,
asks while no answer is kept, and writes through Server.fill: only a row that is still as it was read, in one
transaction with one step of the revision, which is how the phones of the account hear of it. It never touches a
number or a name: an emoji only decorates. Both starts may meet in one account; the second to write finds the rows
changed and leaves them.
"""
import asyncio
import logging
import time

from app.emoji import product_question, recipe_question
from app.following import RECEIVED
from app.gemini import is_quota_error

logger = logging.getLogger(__name__)

# Not the received ones: they have what their author has (app/following.py).
_FOODS = f"SELECT id, name, brand, emoji, has_image FROM foods WHERE user_id = $1 AND id NOT IN ({RECEIVED['foods']}) ORDER BY id"
_RECIPES = f"SELECT id, name, emoji FROM recipes WHERE user_id = $1 AND id NOT IN ({RECEIVED['recipes']}) ORDER BY id"
_INGREDIENTS = """
    SELECT i.recipe_id, f.name, f.brand, i.grams, f.kcal_per_100 FROM recipe_ingredients i
    JOIN foods f ON (f.user_id, f.id) = (i.user_id, i.food_id) WHERE i.user_id = $1 ORDER BY i.recipe_id, i.position"""


class _Stop(Exception):
    """The run ends here with this status. What was found for the account at hand is still written."""

    def __init__(self, status: str):
        self.status = status


class EmojiBackfiller:
    """`force` is the operator's: every product without a picture gets the choice too, whatever emoji it has. It still
    reads the kept answers; a new prompt version is what asks everything anew. `dry_run` chooses and keeps the answers
    as any run and counts what it would write, but writes no row of a user. One `run` at a time; `last_summary` is what
    the status route shows of it."""

    def __init__(self, server, picker, *, delay_seconds=2.0, max_per_run=0, after_change_seconds=3.0):
        self._server = server
        self._picker = picker
        self._delay = delay_seconds
        self._max = max_per_run
        self._after_change = after_change_seconds
        self._running = False
        self._due = {}  # user id: when its turn comes, the next turn first
        self._wake = None  # of `work`, while it runs
        self._at_work = None  # the account that `work` looks at now
        self.last_summary = None

    @property
    def running(self) -> bool:
        return self._running

    @property
    def waiting(self) -> int:
        """The accounts that `changed` named and `work` has not finished. One that was named again while `work` looks at
        it is one account."""
        return len({*self._due, self._at_work} - {None})

    async def run(self, reason: str = "scheduled", force: bool = False, delay_override=None, dry_run: bool = False) -> dict:
        if self._running:
            return {"status": "already_running"}
        if not self._picker.enabled:
            return {"status": "gemini_disabled"}
        self._running = True
        delay = delay_override if (delay_override and delay_override > 0) else self._delay
        logger.info(f"🎨 emoji backfill start (reason={reason}, force={force}, dry_run={dry_run}, delay={delay}s)")
        try:
            self.last_summary = await self._look_at(None, reason=reason, force=force, dry_run=dry_run, delay=delay)
        finally:
            self._running = False
        logger.info(f"✅ emoji backfill done: {self.last_summary}")
        return self.last_summary

    def changed(self, user_id) -> None:
        """A product or a recipe of this account was written. Its turn comes `after_change_seconds` after the last such
        call, so one look serves a row of quick changes, and nobody waits for it."""
        self._due.pop(user_id, None)
        self._due[user_id] = time.monotonic() + self._after_change
        if self._wake:
            self._wake.set()

    async def work(self) -> None:
        """Looks at the accounts that `changed` named, one at a time, for as long as the service runs."""
        self._wake = asyncio.Event()
        try:
            while True:
                self._wake.clear()
                if not self._due:
                    await self._wake.wait()
                user_id, due = next(iter(self._due.items()))
                if (early := due - time.monotonic()) > 0:
                    await asyncio.sleep(early)
                    continue  # a change meanwhile has moved its turn
                del self._due[user_id]
                self._at_work = user_id
                try:
                    await self._after_change_of(user_id)
                finally:
                    self._at_work = None
        finally:
            self._wake = None

    async def _after_change_of(self, user_id) -> None:
        if not self._picker.enabled:
            return
        summary = await self._look_at([user_id], reason="change", force=False, dry_run=False, delay=self._delay)
        if summary["status"] != "completed" or summary["gemini_calls"] or summary["errors"] or any(summary["updated"].values()):
            logger.info(f"🎨 emoji after a change: {summary}")

    async def _look_at(self, user_ids, **how) -> dict:
        """Account after account; None is every account. Never raises: the summary says how it went. An account that
        cannot be read or asked about is an error of the run, which goes on with the next one."""
        summary = {
            "status": "completed",
            **how,
            "scanned": 0,
            "skipped_with_image": 0,
            "skipped": 0,
            "gemini_calls": 0,
            "errors": 0,
            "updated": {"foods": 0, "recipes": 0},
        }
        if user_ids is None:
            try:
                user_ids = [row["id"] for row in await self._server.pool.fetch("SELECT id FROM users ORDER BY id")]
            except Exception as e:
                summary["status"] = "failed"
                logger.warning(f"⚠️ emoji backfill: the accounts were not listed: {type(e).__name__}")
                return summary
        for user_id in user_ids:
            fills = []
            try:
                await self._look(user_id, fills, summary)
            except _Stop as stop:
                summary["status"] = stop.status
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"⚠️ emoji backfill: an account was not read: {type(e).__name__}")  # the text may name a product
            await self._write(user_id, fills, summary)  # also what was found before the stop or the error
            if summary["status"] != "completed":
                break
        return summary

    async def _rows(self, user_id):
        """The products and the recipes of an account and what each recipe is made of, as they were at one moment."""
        async with self._server.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            foods, recipes = await db.fetch(_FOODS, user_id), await db.fetch(_RECIPES, user_id)
            made_of = {}
            for recipe_id, *ingredient in await db.fetch(_INGREDIENTS, user_id):
                made_of.setdefault(recipe_id, []).append(ingredient)
        return foods, recipes, made_of

    async def _look(self, user_id, fills: list, summary: dict) -> None:
        """Adds to `fills` what Server.fill should write for the rows of one account."""
        foods, recipes, made_of = await self._rows(user_id)
        for row in foods:
            summary["scanned"] += 1
            if row["emoji"] and not summary["force"]:
                continue
            if row["has_image"]:
                summary["skipped_with_image"] += 1
                continue
            was = {"name": row["name"], "brand": row["brand"], "emoji": row["emoji"], "hasImage": False}
            await self._choose("foods", row, was, product_question(row["name"], row["brand"]), fills, summary)
        for row in recipes:
            summary["scanned"] += 1
            was = {"name": row["name"], "emoji": row["emoji"]}
            await self._choose("recipes", row, was, recipe_question(row["name"], made_of.get(row["id"], ())), fills, summary)

    async def _choose(self, table, row, was, question, fills: list, summary: dict) -> None:
        """A row gets the answer whenever it differs from what it has, also the answer "none". No answer changes nothing."""
        try:
            known, emoji = await self._picker.kept(question)
            if not known:
                if self._max and summary["gemini_calls"] >= self._max:
                    raise _Stop("partial_max_reached")
                if summary["gemini_calls"]:
                    await asyncio.sleep(summary["delay"])  # between two questions: the last answer is written at once
                summary["gemini_calls"] += 1
                emoji = await self._picker.ask(question)
        except _Stop:
            raise
        except Exception as e:
            if is_quota_error(e):
                logger.warning("⏹ emoji backfill stopping early — Gemini quota exhausted")
                raise _Stop("stopped_rate_limited")
            summary["errors"] += 1
            logger.warning(f"⚠️ emoji pick failed: {type(e).__name__}")
            return
        if emoji != row["emoji"]:
            fills.append((table, row["id"], was, {"emoji": emoji}))

    async def _write(self, user_id, fills: list, summary: dict) -> None:
        """`skipped` counts the rows that were edited or deleted meanwhile, and those the schema refused."""
        if not fills:
            return
        if summary["dry_run"]:
            written = [True] * len(fills)
        else:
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
