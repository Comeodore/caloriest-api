"""The emoji job of app/backfill.py against accounts in a real Postgres, with phones over the routes of the sync: what gets
an emoji, what is left alone, and how a phone hears of it."""
import asyncio
import uuid

import asyncpg
import pytest

from app import main
from app.backfill import EmojiBackfiller
from app.config import Settings
from test_answers import food, recipe
from test_new_app import WEIGHT, running  # noqa: F401

SHOP = "zakaz:04820000000017"


def numbered(number, name, **fields):
    """A product whose place in the order of the job is known: it goes through an account by id."""
    return {**food(name), "id": f"00000000-0000-4000-8000-{number:012}", **fields}


class Picker:
    """Stands in for Gemini: an emoji by name, or an exception to raise. `during[name]` runs while that question is on
    its way."""

    enabled = True

    def __init__(self, emoji):
        self.emoji, self.during, self.asked = emoji, {}, []

    async def pick_emoji(self, name, brand):
        self.asked.append((name, brand))
        if name in self.during:
            await self.during[name]()
        answer = self.emoji[name]
        if isinstance(answer, Exception):
            raise answer
        return answer


def emoji_job(picker, **options):
    return EmojiBackfiller(main.server, picker, delay_seconds=0, **options)


async def downloaded(phone, known):
    """What a phone that has `known` gets: the rows by table and id, and the revision. None when it has everything."""
    copy = await phone.client.get("/v1/data", headers=phone.headers, params={"epoch": phone.epoch, "knownRevision": known})
    if copy.status_code == 204:
        return None
    assert copy.status_code == 200, copy.text[:300]
    copy = copy.json()
    return {table: {row["id"]: row for row in copy["data"][table]} for table in ("foods", "recipes")}, copy["revision"]


def test_the_emoji_job_fills_what_has_neither_and_the_phone_downloads_it(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        soup, bread = food("Борщ"), {**food("Хліб"), "inLibrary": False}
        dish = recipe(soup["id"])
        assert await anna.change(inserts={"foods": [soup, bread], "recipes": [dish]}) == {"revision": 1}

        summary = await emoji_job(Picker({"Борщ": "🍲", "Хліб": "🍞", "Soup": "🥣"})).run()

        assert (summary["status"], summary["updated"]) == ("completed", {"foods": 2, "recipes": 1})
        assert (summary["scanned"], summary["gemini_calls"], summary["skipped"], summary["errors"]) == (3, 3, 0, 0)
        rows, revision = await downloaded(anna, known=1)
        # Only the emoji is new, and the account moved one step for all three rows.
        assert rows["foods"] == {soup["id"]: {**soup, "emoji": "🍲"}, bread["id"]: {**bread, "emoji": "🍞"}}
        assert rows["recipes"] == {dish["id"]: {**dish, "emoji": "🥣"}}
        assert revision == 2
        # A change that the phone made before it heard of the emoji is sent again on top of the download.
        assert await anna.change(409, base=1, inserts=WEIGHT) == {"code": "stale", "revision": 2}
        assert await anna.change(base=2, inserts=WEIGHT) == {"revision": 3}
    running(scenario)


def test_the_emoji_job_leaves_what_has_a_picture_or_an_emoji(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        chosen = {**food("Сир"), "emoji": "🧀"}
        dish = {**recipe(chosen["id"]), "emoji": "🥗"}
        await anna.change(inserts={"foods": [pictured, chosen], "recipes": [dish]})
        picker = Picker({})

        summary = await emoji_job(picker).run()

        assert (summary["status"], summary["updated"]) == ("completed", {"foods": 0, "recipes": 0})
        assert (summary["skipped_with_image"], summary["errors"], picker.asked) == (1, 0, [])
        assert await downloaded(anna, known=1) is None  # nothing was written, so no phone downloads anything
    running(scenario)


def test_the_emoji_job_asks_once_for_a_name_and_brand(running):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        hers = [{**food("Кефір"), "brand": "Ферма"}, {**food("Рис"), "emoji": "🍚"}]
        his = [{**food("кефір "), "brand": "ФЕРМА"}, food("Рис"), food("Кефір")]
        await anna.change(inserts={"foods": hers})
        await boris.change(inserts={"foods": his})
        picker = Picker({"Кефір": "🥛", "кефір ": "🥛"})

        summary = await emoji_job(picker).run()

        # The kefir of the brand once for both accounts, the one without a brand once, and rice has its emoji already.
        assert sorted(brand is None for _, brand in picker.asked) == [False, True]
        assert (summary["gemini_calls"], summary["updated"]["foods"]) == (2, 4)
        rows, _ = await downloaded(boris, known=1)
        assert {row["name"]: row["emoji"] for row in rows["foods"].values()} == {"кефір ": "🥛", "Рис": "🍚", "Кефір": "🥛"}
        assert (await downloaded(anna, known=1))[0]["foods"][hers[0]["id"]]["emoji"] == "🥛"
    running(scenario)


def test_the_emoji_job_keeps_what_the_phone_changed_meanwhile(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        renamed, deleted, chosen, same = food("Борщ"), food("Рис"), food("Сир"), food("Хліб")
        base = (await anna.change(inserts={"foods": [renamed, deleted, chosen, same]}))["revision"]

        def meanwhile(**parts):
            async def change():
                nonlocal base
                base = (await anna.change(base=base, **parts))["revision"]
            return change

        picker = Picker({"Борщ": "🍲", "Рис": "🍚", "Сир": "🫕", "Хліб": "🍞"})
        picker.during["Борщ"] = meanwhile(updates={"foods": [{"id": renamed["id"], "name": "Борщ червоний"}]})
        picker.during["Рис"] = meanwhile(deletes={"foods": [deleted["id"]]})
        picker.during["Сир"] = meanwhile(updates={"foods": [{"id": chosen["id"], "emoji": "🧀"}]})

        summary = await emoji_job(picker).run()

        assert (summary["updated"]["foods"], summary["skipped"], summary["errors"]) == (1, 3, 0)
        rows, revision = await downloaded(anna, known=1)
        assert rows["foods"] == {
            renamed["id"]: {**renamed, "name": "Борщ червоний"},
            chosen["id"]: {**chosen, "emoji": "🧀"},
            same["id"]: {**same, "emoji": "🍞"},
        }
        assert revision == 5  # three changes of the phone, then one step of the job
    running(scenario)


def test_the_emoji_job_writes_what_it_found_before_it_had_to_stop(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        first, second, third = numbered(1, "Борщ"), numbered(2, "Рис"), numbered(3, "Сир")
        await anna.change(inserts={"foods": [first, second, third]})
        out_of_quota = Picker({"Борщ": "🍲", "Рис": RuntimeError("429 RESOURCE_EXHAUSTED"), "Сир": "🧀"})

        summary = await emoji_job(out_of_quota).run()

        assert (summary["status"], summary["updated"]["foods"]) == ("stopped_rate_limited", 1)
        assert out_of_quota.asked == [("Борщ", None), ("Рис", None)]
        rows, revision = await downloaded(anna, known=1)
        assert ([rows["foods"][food["id"]]["emoji"] for food in (first, second, third)], revision) == (["🍲", None, None], 2)

        limited = Picker({"Рис": "🍚", "Сир": "🧀"})
        summary = await emoji_job(limited, max_per_run=1).run()

        assert (summary["status"], summary["updated"]["foods"], limited.asked) == ("partial_max_reached", 1, [("Рис", None)])
        rows, revision = await downloaded(anna, known=2)
        assert ([rows["foods"][food["id"]]["emoji"] for food in (first, second, third)], revision) == (["🍲", "🍚", None], 3)
    running(scenario)


def test_the_emoji_job_picks_every_emoji_anew_when_forced(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        old = {**food("Хліб"), "emoji": "🍞"}
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        await anna.change(inserts={"foods": [old, pictured]})

        summary = await emoji_job(Picker({"Хліб": "🥖"})).run(reason="forced", force=True)

        assert (summary["updated"]["foods"], summary["skipped_with_image"], summary["errors"]) == (1, 1, 0)
        rows, _ = await downloaded(anna, known=1)
        assert rows["foods"] == {old["id"]: {**old, "emoji": "🥖"}, pictured["id"]: pictured}
    running(scenario)


def test_the_emoji_job_does_nothing_without_gemini(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts={"foods": [food("Борщ")]})
        picker = Picker({})
        picker.enabled = False

        assert await emoji_job(picker).run() == {"status": "gemini_disabled"}
        assert await downloaded(anna, known=1) is None
    running(scenario)


def test_an_account_that_cannot_be_written_is_an_error_and_names_nothing(running, caplog):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts={"foods": [food("Борщ домашній")]})

        class Locked:
            pool = main.server.pool

            async def fill(self, user_id, fills):
                raise asyncpg.LockNotAvailableError("canceling statement due to lock timeout: Борщ домашній")

        summary = await EmojiBackfiller(Locked(), Picker({"Борщ домашній": "🍲"}), delay_seconds=0).run()

        assert (summary["status"], summary["updated"]["foods"], summary["skipped"], summary["errors"]) == ("completed", 0, 0, 1)
        assert await downloaded(anna, known=1) is None
        assert "Борщ" not in caplog.text and anna.user not in caplog.text
        assert await main.server.fill(uuid.uuid4(), [("foods", uuid.uuid4(), {}, {"emoji": "🍲"})]) == [False]  # an account that is gone
    running(scenario)


@pytest.mark.parametrize("setting, runs", [(None, ["scheduled"]), ("false", [])])
def test_the_nightly_start_can_be_turned_off(monkeypatch, setting, runs):
    """deploy.sh tries a new container beside the running one with BACKFILL_ENABLED=false. BACKFILL_COLLECTIONS, which
    the server still has in its .env, switches nothing."""
    monkeypatch.setenv("BACKFILL_COLLECTIONS", "")
    monkeypatch.delenv("BACKFILL_ENABLED", raising=False)
    if setting:
        monkeypatch.setenv("BACKFILL_ENABLED", setting)
    started = []

    class Job:
        running = False

        async def run(self, reason):
            started.append(reason)

    class NoShares:
        async def delete_expired_shares(self):
            return 0

    async def nothing():
        pass

    monkeypatch.setattr(main.settings, "backfill_enabled", Settings(_env_file=None, database_url="unused").backfill_enabled)
    monkeypatch.setattr(main.settings, "backfill_start_hour", 0)
    monkeypatch.setattr(main.settings, "backfill_end_hour", 24)
    monkeypatch.setattr(main.settings, "backfill_check_interval_seconds", 0)
    monkeypatch.setattr(main, "backfiller", Job())
    monkeypatch.setattr(main, "db", NoShares())
    monkeypatch.setattr(main, "_clean_up", nothing)

    async def a_few_rounds():
        scheduler = asyncio.create_task(main._emoji_scheduler())
        await asyncio.sleep(0.05)
        scheduler.cancel()
        await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(a_few_rounds())

    assert started == runs  # once a night, however often the scheduler looks
