"""One request, one answer: what app/sync.py says to right, wrong, strange and huge requests, and the life of a linked
account. Each test has a server with the rights of the service on a database of its own."""
import asyncio
import json
import random
import re
import shutil
import tempfile
import uuid

import pytest

from accounts import database, finish_restore, link, service_pool
from app.sync import MAX_CHANGE_BYTES
from fake_apple import proof
from phone import Phone
from simulator import restored, server_on


@pytest.fixture
def on_a_server(in_database):
    def run(test, **options):
        async def go(pool):
            url = await pool.fetchval("SELECT current_database()")
            services = await service_pool(database(url), min_size=1, max_size=4)
            with tempfile.TemporaryDirectory() as folder:
                await test(server_on(services, folder), pool, **options)
            await services.close()
        in_database(go)

    return run


def food(name="Food"):
    return {"id": str(uuid.uuid4()), "inLibrary": True, "name": name, "brand": None, "source": None,
            "catalogSlug": None, "hasImage": False, "emoji": None, "barcode": None, "isLiquid": False,
            "kcalPer100": 100, "proteinPer100": None, "fatPer100": None, "carbsPer100": None, "servingG": None,
            "packageG": None, "lastUsedInRecipeAt": None, "createdAt": "2026-01-01T00:00:00.000Z"}


def entry(food_id):
    return {"id": str(uuid.uuid4()), "day": "2026-01-01", "meal": "lunch", "foodId": food_id, "recipeId": None,
            "grams": 100, "kcal": 100, "proteinG": None, "fatG": None, "carbsG": None,
            "createdAt": "2026-01-01T00:00:00.000Z"}


def recipe(food_id):
    return {"id": str(uuid.uuid4()), "inLibrary": True, "name": "Soup", "description": None, "emoji": None,
            "photoId": None, "isLiquid": False, "cookedWeightG": 250.5, "createdAt": "2026-01-01T00:00:00.123Z",
            "isReceived": False, "authorName": None,
            "ingredients": [{"id": str(uuid.uuid4()), "foodId": food_id, "grams": 33.3}]}


class Client:
    """One account and its token."""

    def __init__(self, server, pool):
        self.server, self.pool = server, pool

    async def start(self):
        _, answer = await self.server.sign_in(proof(str(uuid.uuid4())))
        self.user, self.token = answer["userId"], answer["token"]
        self.epoch = str(await self.pool.fetchval("SELECT epoch FROM server_state"))
        return self

    async def revision(self):
        return await self.pool.fetchval("SELECT revision FROM users WHERE id = $1", uuid.UUID(self.user))

    async def change(self, **parts):
        return await self.server.change(self.token, json.dumps({
            "id": str(uuid.uuid4()), "epoch": self.epoch, "baseRevision": await self.revision(), **parts}))


async def wrong_content(server, pool):
    """Content is refused with a 422, whatever is wrong with it, and nothing is written."""
    client = await Client(server, pool).start()
    good = food()
    assert (await client.change(inserts={"foods": [good]}))[0] == 200
    entry_id = entry(good["id"])
    assert (await client.change(inserts={"diaryEntries": [entry_id]}))[0] == 200
    before = await client.revision()
    raw = lambda text: server.change(client.token, text)
    patch = lambda **fields: client.change(updates={"foods": [{"id": good["id"], **fields}]})
    cases = {
        "not JSON": raw("{"), "a list": raw("[]"), "NaN": raw('{"id": NaN}'), "deep": raw("[" * 100_000),
        "too many bytes": raw("x" * (MAX_CHANGE_BYTES + 1)), "no envelope": raw("{}"),
        "too many rows": client.change(deletes={"foods": [str(uuid.uuid4()) for _ in range(5001)]}),
        "unknown table": client.change(inserts={"users": [{}]}), "a profile delete": client.change(deletes={"profiles": [""]}),
        "unknown field": patch(userId=client.user), "a snake_case field": patch(kcal_per_100=1), "no field": patch(),
        "createdAt": patch(createdAt="2026-01-01T00:00:00.000Z"), "half a group": patch(kcalPer100=1),
        "four decimals": patch(servingG=1.25), "a number in quotes": patch(servingG="1"), "a boolean number": patch(servingG=True),
        "a huge exponent": raw(json.dumps({"id": str(uuid.uuid4()), "epoch": client.epoch, "baseRevision": before, "updates": {
            "foods": [{"id": good["id"], "servingG": 0}]}}).replace('"servingG": 0', '"servingG": 1e999999999')),
        "a tiny exponent": raw(json.dumps({"id": str(uuid.uuid4()), "epoch": client.epoch, "baseRevision": before, "updates": {
            "foods": [{"id": good["id"], "servingG": 0}]}}).replace('"servingG": 0', '"servingG": 1e-999999999')),
        "an exponent beyond Decimal": raw('{"id": 1e99999999999999999999}'),
        "a negative one": raw('{"id": 1e-99999999999999999999}'), "a number of 5,000 digits": raw('{"id": ' + "9" * 5000 + "}"),
        "insert instead of inserts": client.change(insert={"weights": [{"day": "2026-01-01", "kg": 70}]}),
        "an unknown name beside good ones": client.change(inserts={"weights": [{"day": "2026-01-01", "kg": 70}]}, note="x"),
        "an unknown name in an ingredient": client.change(inserts={"recipes": [{**recipe(good["id"]), "ingredients": [
            {**recipe(good["id"])["ingredients"][0], "note": "x"}]}]}),
        "24:00": client.change(inserts={"foods": [{**food(), "createdAt": "2026-01-01T24:00:00.000Z"}]}),
        "a slug too long for the index": client.change(inserts={"foods": [
            {**food(), "catalogSlug": "gemini-" + "".join(chr(random.Random(n).randrange(0x20000, 0x2a000)) for n in range(990))}]}),
        "a null name": patch(name=None), "an empty name": patch(name=""), "a NUL": patch(name="a\0b"),
        "half a character": patch(name="\ud800"), "a long name": patch(name="x" * 5_000_00),
        "capital letters in an id": client.change(updates={"foods": [{"id": good["id"].upper(), "name": "x"}]}),
        "microseconds": client.change(inserts={"foods": [{**food(), "createdAt": "2026-01-01T00:00:00.123456Z"}]}),
        "a missing row": client.change(updates={"foods": [{"id": str(uuid.uuid4()), "name": "x"}]}),
        "an entry of nothing": client.change(inserts={"diaryEntries": [entry(str(uuid.uuid4()))]}),
        "a delete with history": client.change(deletes={"foods": [good["id"]]}),
        "an id that exists": client.change(inserts={"foods": [good]}),
        "a recipe without ingredients": client.change(inserts={"recipes": [{**recipe(good["id"]), "ingredients": []}]}),
        "a photo that is not there": client.change(inserts={"recipes": [{**recipe(good["id"]), "photoId": "nothing"}]}),
        "a day that is not": client.change(inserts={"weights": [{"day": "2026-02-30", "kg": 70}]}),
        "infinity as a day": client.change(inserts={"weights": [{"day": "infinity", "kg": 70}]}),
        "one row twice": client.change(updates={"foods": [{"id": good["id"], "name": "a"}, {"id": good["id"], "name": "b"}]}),
    }
    for name, case in cases.items():
        status, answer = await case
        assert (status, answer.get("code")) == (422, "refused"), (name, status, answer)
    for photo_id in ("a\0b", "\ud800", None, 5, "", "../x", "a" * 65):
        status, answer = await server.delete_photo(client.token, photo_id)
        assert (status, answer) == (422, {"code": "refused", "reason": "photoId"}), photo_id
    assert await client.revision() == before


async def half_a_copy(server, pool):
    """After a restore. A table that is not named would be emptied, so every one has to be."""
    client = await Client(server, pool).start()
    assert (await client.change(inserts={"weights": [{"day": "2026-01-01", "kg": 70}]}))[0] == 200
    await pool.execute("UPDATE users SET lineage = jsonb_build_object($2::text, revision) WHERE id = $1", uuid.UUID(client.user), client.epoch)
    tables = {table: [] for table in ("foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries")}
    envelope = {"epoch": client.epoch, "lineage": {client.epoch: 5}}
    for name, copy in {"no data": envelope, "empty data": {**envelope, "data": {}}, "an unknown name": {**envelope, "data": tables, "x": 1},
                       **{f"no {table}": {**envelope, "data": {t: r for t, r in tables.items() if t != table}} for table in tables}}.items():
        status, answer = await server.replace(client.token, json.dumps(copy))
        assert (status, answer["code"]) == (422, "refused"), (name, status)
    assert await pool.fetchval("SELECT count(*) FROM weights WHERE user_id = $1", uuid.UUID(client.user)) == 1
    assert (await server.replace(client.token, json.dumps({**envelope, "data": tables})))[0] == 200


async def definite_answers(server, pool):
    client = await Client(server, pool).start()
    good = food()
    assert await client.change(deletes={"diaryEntries": [str(uuid.uuid4())]}) == (200, {"revision": 1}), "a missing delete"
    assert await client.change(inserts={"foods": [good], "weights": [{"day": "2026-01-01", "kg": 70}]}) == (200, {"revision": 2})
    assert await client.change(inserts={"weights": [{"day": "2026-01-01", "kg": 71.5}]}) == (200, {"revision": 3}), "a weight again"
    soup = recipe(good["id"])
    assert (await client.change(inserts={"recipes": [soup]}))[0] == 200
    # Everything comes back as it was sent: numbers, milliseconds, nulls, the ids and the order of the ingredients.
    status, copy = await server.data(client.token, client.epoch)
    assert json.loads(json.dumps(copy["data"]))["recipes"] == [soup] and copy["data"]["foods"] == [good], copy
    assert copy["data"]["weights"] == [{"day": "2026-01-01", "kg": 71.5}]
    # null clears, an absent field stays.
    assert (await client.change(updates={"recipes": [{"id": soup["id"], "cookedWeightG": None}]}))[0] == 200
    _, copy = await server.data(client.token, client.epoch)
    assert copy["data"]["recipes"] == [{**soup, "cookedWeightG": None}]

    assert (await server.data(client.token, client.epoch, 5))[0] == 204
    assert (await server.data(client.token, client.epoch))[0] == 200, "without knownRevision: always the whole copy"
    assert (await server.data(client.token, str(uuid.uuid4()), 5))[1]["code"] == "epoch_changed"
    ahead = await server.data(client.token, client.epoch, 6), await client.change(baseRevision=6, deletes={"weights": []})
    assert all((status, body["code"]) == (409, "server_behind") for status, body in ahead), ahead
    assert (await server.change("nonsense", "{}"))[0] == 422 and (await server.data("nonsense"))[1]["code"] == "invalid_token"
    assert (await server.data(client.token[:-1] + "B"))[1]["code"] == "session_ended"


async def limits(server, pool):
    """The largest real change: a product corrected together with 4,999 past entries."""
    client = await Client(server, pool).start()
    good = food()
    entries = [entry(good["id"]) for _ in range(4_999)]
    assert (await client.change(inserts={"foods": [good], "diaryEntries": entries}))[0] == 200
    started = asyncio.get_running_loop().time()
    status, answer = await client.change(updates={"foods": [{"id": good["id"], "name": "New"}], "diaryEntries": [
        {"id": row["id"], "grams": 100.5, "kcal": 90.125, "proteinG": 1, "fatG": 2, "carbsG": 3} for row in entries]})
    assert status == 200, answer
    print(f"     5,000 updates in one change: {asyncio.get_running_loop().time() - started:.2f} s")


async def fuzz(server, pool, count):
    """Good changes with one place of them broken: always an answer, never an exception."""
    generator = random.Random(1)
    client = await Client(server, pool).start()
    junk = [None, True, -1, 0, 1.5, 1e308, 10 ** 400, "", "x", "\0", "2026-01-01", [], [[]], {}, {"id": 1}, [None], ["x"]]
    seen = {}

    def places(value, path=()):
        yield path
        for key in value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ():
            yield from places(value[key], (*path, key))

    for number in range(count):
        good = food()
        change = {"id": str(uuid.uuid4()), "epoch": client.epoch, "baseRevision": await client.revision(), "inserts": {
            "foods": [good], "recipes": [recipe(good["id"])], "diaryEntries": [entry(good["id"])], "weights": [
                {"day": "2026-01-01", "kg": 70}]}, "updates": {}, "deletes": {"foods": [str(uuid.uuid4())]}}
        path = generator.choice(list(places(change))[1:])
        target = change
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = generator.choice(junk)
        if number % 4 == 0:
            copy = {"epoch": client.epoch, "lineage": {client.epoch: 10 ** 6}, "data": change["inserts"]}
            copy[generator.choice(list(copy))] = generator.choice(junk)
            status, _ = await server.replace(client.token, json.dumps(copy))
            assert status in (409, 422), copy
        status, answer = await server.change(client.token, json.dumps(change))
        assert status in (200, 409, 422), (status, answer, path)
        seen[status] = seen.get(status, 0) + 1
    print(f"     {count} broken changes: {seen}")


RAW_JUNK = ["1e99999999999999999999", "-1e99999999999999999999", "1e-99999999999999999999", "1E+400", "-0", "0.00000000000000000001",
            "9" * 400, "9" * 5000, "NaN", "-Infinity", '"\\ud800"', '"\\u0000"', '"\\udc00\\ud800"', "tru", "", "[", "}", '{"a":1,"a":2}', "\ud800", "\0",
            '"2026-01-01T24:00:00.000Z"', '"9999-12-31T23:59:59.999Z"', '"0000-01-01"', '"infinity"', "[[[[[]]]]]", "true", "null", '""']


async def raw_fuzz(server, pool, count):
    """Bodies as text, so also what json.dumps never writes, to every request that takes something from outside."""
    generator = random.Random(2)
    client = await Client(server, pool).start()
    good, seen = food(), {}
    value = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?|true|false|null')
    for number in range(count):
        rows = {"foods": [good], "recipes": [recipe(good["id"])], "profiles": [], "dailyTargets": [],
                "weights": [{"day": "2026-01-01", "kg": 70}], "diaryEntries": [entry(good["id"])]}
        change = json.dumps({"id": str(uuid.uuid4()), "epoch": client.epoch, "baseRevision": await client.revision(), "inserts": rows})
        copy = json.dumps({"epoch": client.epoch, "lineage": {client.epoch: 10 ** 6}, "data": rows})

        def broken(text):
            for _ in range(generator.randint(1, 2)):
                place = generator.choice(list(value.finditer(text)) or [None])
                if place is None or generator.random() < 0.1:
                    cut = generator.randrange(len(text) + 1)
                    text = text[:cut] + generator.choice(RAW_JUNK) + text[cut + generator.randrange(3):]
                else:
                    text = text[:place.start()] + generator.choice(RAW_JUNK) + text[place.end():]
            return text
        junk = generator.choice([None, 5, [], {}, "\0", "\ud800", "x" * 100, client.epoch, {"id": "\0"}, {"id": None}, {"id": client.user}])
        for name, call in {
                "change": server.change(client.token, broken(change)), "copy": server.replace(client.token, broken(copy)),
                "photo": server.delete_photo(client.token, junk), "localUser": server.sign_in(proof("fuzz"), junk),
                "epoch": server.data(client.token, junk, 0), "token": server.data(str(junk)), "sign-out": server.sign_out(str(junk))}.items():
            status, _ = await call      # an exception is a 500
            assert status in (200, 204, 401, 409, 422), (name, status)
            seen[status] = seen.get(status, 0) + 1
    print(f"     {count} rounds of broken text: {seen}")


async def sync(phone, server):
    for _ in range(30):
        request = phone.next_request()
        if request is None:
            return
        if request["kind"] == "data":
            status, body = await server.data(request["token"], request["epoch"], request["knownRevision"], request["contract"])
        else:
            status, body = await getattr(server, request["kind"])(request["token"], request["body"], request["contract"])
        phone.receive(request, status, json.loads(json.dumps(body)))
        if status == 204:
            return
    raise AssertionError("the queue is blocked")


async def queue_over_a_new_copy(server, pool):
    """Two cases the seeded runs meet once in thousands: a waiting change needs a product that is gone."""
    client = await Client(server, pool).start()
    with tempfile.TemporaryDirectory() as folder:
        phone = Phone(f"{folder}/phone.sqlite")
        phone.signed_in("person", {"userId": client.user, "token": client.token, "localCopy": "erase"})
        await sync(phone, server)
        save = lambda change_id=None, **parts: phone.save(
            change_id or str(uuid.uuid4()), "test", {"inserts": {}, "updates": {}, "deletes": {}, **parts})

        # An old file: its second change was applied long ago and the product deleted since, the third was never sent.
        product, meal, applied = food(), entry(None), str(uuid.uuid4())
        meal["foodId"] = product["id"]
        await client.change(id=applied, inserts={"foods": [product]})
        await client.change(deletes={"foods": [product["id"]]})
        save(inserts={"weights": [{"day": "2026-01-01", "kg": 70}]})
        save(applied, inserts={"foods": [product]})
        save(inserts={"diaryEntries": [meal]})
        await sync(phone, server)
        rows = phone.rows()
        assert meal["id"] in rows["diaryEntries"] and not rows["foods"][product["id"]]["inLibrary"], "the entry was lost"

        # Both sides stop using a product and delete it, and the phone edited the recipe before that.
        old, new = food("Old"), food("New")
        soup = recipe(old["id"])
        save(inserts={"foods": [old, new], "recipes": [soup]})
        await sync(phone, server)
        now_new = [{**soup["ingredients"][0], "foodId": new["id"]}]
        save(updates={"recipes": [{"id": soup["id"], "cookedWeightG": 700, "ingredients": soup["ingredients"]}]})
        save(updates={"recipes": [{"id": soup["id"], "ingredients": now_new}]})
        save(deletes={"foods": [old["id"]]})
        status, _ = await client.change(updates={"recipes": [{"id": soup["id"], "ingredients": now_new}]},
                                        deletes={"foods": [old["id"]]})
        assert status == 200  # the references are checked at the end of a change
        await sync(phone, server)
        rows = phone.rows()
        assert rows["recipes"][soup["id"]]["cookedWeightG"] == 700, "the edit was lost"
        _, copy = await server.data(client.token)
        assert {row["id"]: row for row in copy["data"]["foods"]} == rows["foods"]
        phone.db.close()


async def a_restored_backup(server, pool):
    """The phone that is ahead of the backup gives its copy back. Without a new epoch, another phone that wrote as often
    would have made it hear "nothing is new"."""
    with tempfile.TemporaryDirectory() as folder:
        phone, sign_in, save = person_with(server, folder)
        user = uuid.UUID((await sign_in())[0]["userId"])
        await sync(phone, server)
        for day in (1, 2, 3):
            save(weights=[weighed(day, 60 + day)])
        await sync(phone, server)
        full = phone.rows()
        await pool.execute("DELETE FROM weights WHERE user_id = $1 AND day > '2026-01-01'", user)     # the dump
        await pool.execute("UPDATE users SET revision = 1 WHERE id = $1", user)
        async with pool.acquire() as db:
            await finish_restore(db)
        await sync(phone, server)
        assert phone.token is None, "a session of before works"
        await sign_in()
        await sync(phone, server)
        _, copy = await server.data(phone.token)
        assert phone.rows() == full and len(copy["data"]["weights"]) == 3, "acknowledged weights are missing"
        phone.db.close()


async def a_refused_whole_copy(server, pool):
    """The phone is ahead after a restore and the server does not take its copy: too large, or a rule. The phone stops and
    says why. It does not repeat the request for ever, and does not download, because its copy is the newer one."""
    with tempfile.TemporaryDirectory() as folder:
        for status, answer, said in ((413, None, "too_large"), (422, {"code": "refused", "reason": "foods_name_check"}, "foods_name_check"),
                                     (426, {"code": "app_too_old", "oldest": 3}, "app_too_old")):
            phone, sign_in, save = person_with(server, folder)
            await sign_in()
            await sync(phone, server)
            save(weights=[weighed(1, 60)])
            await sync(phone, server)
            save(weights=[weighed(2, 61)])
            rows, queue, user = phone.rows(), phone.queue(), phone.state["userId"]
            await pool.execute("DELETE FROM weights WHERE user_id = $1", uuid.UUID(user))    # the restored backup
            await pool.execute("UPDATE users SET revision = 0 WHERE id = $1", uuid.UUID(user))
            async with pool.acquire() as db:
                await restored(db, server)
            await sync(phone, server)
            await sign_in()
            for _ in range(2):      # the change hears epoch_changed, then the phone wants to give its copy back
                request = phone.next_request()
                if request["kind"] == "replace":
                    phone.receive(request, status, answer)
                else:
                    phone.receive(request, *(await server.change(request["token"], request["body"], request["contract"])))
            assert phone.stopped == said and phone.next_request() is None, (phone.stopped, said)
            assert (phone.rows(), phone.queue()) == (rows, queue) and phone.token, "nothing is lost"
            phone.restart()         # the next start asks once more, and this time the server takes it
            await sync(phone, server)
            assert phone.rows() == rows and not phone.queue()
            phone.db.close()


async def an_old_file_that_repeats(server, pool):
    """The phone gets an old copy of its database back, whose queue was sent long ago."""
    with tempfile.TemporaryDirectory() as folder:
        # The change was applied after one that the old file has not seen: its revision is not the next one.
        phone, sign_in, save = person_with(server, folder)
        await sign_in()
        await sync(phone, server)
        save(weights=[weighed(1, 60)])
        old = phone.path + ".old"
        shutil.copy(phone.path, old)
        user = uuid.UUID(phone.state["userId"])
        async with pool.acquire() as db, db.transaction():
            await server._apply(db, user, {"inserts": {"weights": [weighed(9, 80)]}})
            await server.raise_revision(db, user)
        await sync(phone, server)
        phone.db.close()
        shutil.copy(old, phone.path)
        phone.open()
        await sync(phone, server)
        assert set(phone.rows()["weights"]) == {"2026-01-01", "2026-01-09"}, phone.rows()["weights"]
        phone.db.close()

        # The photo of a waiting recipe was lost with a restore, so the recipe went without it. The old file still has it.
        phone, sign_in, save = person_with(server, folder)
        await sign_in()
        await sync(phone, server)
        product = food()
        save(foods=[product], recipes=[{**recipe(product["id"]), "photoId": "lost-with-a-restore"}])
        old = phone.path + ".old"
        shutil.copy(phone.path, old)
        await sync(phone, server)
        assert not phone.queue() and [row["photoId"] for row in phone.rows()["recipes"].values()] == [None]
        phone.db.close()
        shutil.copy(old, phone.path)
        phone.open()
        await sync(phone, server)
        _, copy = await server.data(phone.token)
        shown = [row["photoId"] for row in phone.rows()["recipes"].values()]
        assert shown == [row["photoId"] for row in copy["data"]["recipes"]] == [None], (shown, "the phone and the server differ")
        phone.db.close()


def person_with(server, folder, name=None):
    """A phone, and the two things its user does."""
    person = name or str(uuid.uuid4())
    phone = Phone(f"{folder}/{uuid.uuid4()}.sqlite")

    async def sign_in(who=person):
        _, answer = await server.sign_in(proof(who), phone.local_user(who))
        return answer, phone.signed_in(who, answer)

    def save(section="inserts", **tables):
        phone.save(str(uuid.uuid4()), "test", {"inserts": {}, "updates": {}, "deletes": {}, section: tables})
    return phone, sign_in, save


PROFILE = {"displayName": "Onboarding", "sex": "female", "dateOfBirth": "1990-05-05", "heightCm": 170, "activity": "light",
           "goal": "maintain", "targetWeightKg": None, "pacePercent": None, "manualKcal": None, "manualProteinG": None,
           "manualFatG": None, "manualCarbsG": None}
TARGET = {"kcal": 1500, "proteinG": 1, "fatG": 1, "carbsG": 1}
weighed = lambda day, kg: {"day": f"2026-01-{day:02}", "kg": kg}


async def imported_account(server, pool):
    user = uuid.uuid4()
    async with pool.acquire() as db, db.transaction():
        await db.execute("INSERT INTO users (id, email) VALUES ($1, 'test@example.com')", user)
        await server._apply(db, user, {"inserts": {"weights": [weighed(1, 80)], "profiles": [{**PROFILE, "displayName": "Imported"}],
                                                   "dailyTargets": [{"firstDay": "2026-01-01", **TARGET, "kcal": 2000}]}})
        await server.raise_revision(db, user)
    return user


async def link_them(server, pool, source, target):
    async with pool.acquire() as db:
        assert await link(db, uuid.UUID(source), target, lambda text, answer: True)


async def unsent_changes_and_a_link(server, pool):
    """The person already used the empty account, and nothing of it was sent when the operator linked it."""
    with tempfile.TemporaryDirectory() as folder:
        phone, sign_in, save = person_with(server, folder)
        temporary = (await sign_in())[0]["userId"]
        await sync(phone, server)
        save(profiles=[PROFILE], weights=[weighed(1, 60)], dailyTargets=[{"firstDay": "2026-01-05", **TARGET}])
        save(weights=[weighed(2, 61)])
        save("updates", profiles=[{"displayName": "Edited"}])
        save("deletes", weights=["2026-01-01"])     # its own weight of a day that the imported account has too
        save(weights=[weighed(3, 62)])
        save(weights=[weighed(3, 63)])
        product = food("Unsent")
        save(foods=[product], diaryEntries=[entry(product["id"])])
        imported = await imported_account(server, pool)
        await link_them(server, pool, temporary, imported)
        await sync(phone, server)
        assert phone.token is None and len(phone.queue()) == 7, "it hears session_ended and keeps everything"
        answer, said = await sign_in()
        assert (answer["userId"], answer["localCopy"], said) == (str(imported), "move", "ready"), (answer, said)
        phone.restart()                             # killed before the download
        await sync(phone, server)
        rows = phone.rows()
        assert {day: row["kg"] for day, row in rows["weights"].items()} == {"2026-01-01": 80, "2026-01-02": 61, "2026-01-03": 63}, rows["weights"]
        assert rows["profiles"][""]["displayName"] == "Imported" and list(rows["dailyTargets"]) == ["2026-01-01"]
        assert product["id"] in rows["foods"] and len(rows["diaryEntries"]) == 1 and not phone.queue()
        _, copy = await server.data(phone.token)
        assert len(copy["data"]["weights"]) == 3 and copy["data"]["diaryEntries"], "the server has it too"
        phone.db.close()


async def another_person_on_a_phone_with_unsent_changes(server, pool):
    with tempfile.TemporaryDirectory() as folder:
        phone, sign_in, save = person_with(server, folder)
        await sign_in()
        await sync(phone, server)
        save(weights=[weighed(1, 60)])
        before = phone.rows()
        assert (await sign_in("somebody else " + folder))[1] == "ask"
        assert phone.token is None and phone.rows() == before and len(phone.queue()) == 1
        assert (await sign_in())[1] == "ready"      # the owner signs in: everything is sent
        await sync(phone, server)
        assert not phone.queue() and phone.rows() == before
        assert (await sign_in("somebody else " + folder))[1] == "ready" and not phone.is_ready, "nothing unsent, nothing to ask"
        phone.db.close()


async def a_link_that_a_restore_lost(server, pool):
    """The backup was made after the import and before the link. The phone keeps what may be the only full copy, the operator
    links once more, and the copy goes back."""
    with tempfile.TemporaryDirectory() as folder:
        phone, sign_in, save = person_with(server, folder)
        imported = await imported_account(server, pool)
        await link_them(server, pool, (await sign_in())[0]["userId"], imported)
        await sign_in()
        await sync(phone, server)
        save(weights=[weighed(2, 79.5)])
        await sync(phone, server)
        save(weights=[weighed(3, 79)])
        await sync(phone, server)   # nothing unsent: then only the answer "keep" protects the copy
        full = phone.rows()

        async with pool.acquire() as db:
            async with db.transaction():
                await db.execute("DELETE FROM account_links WHERE target_id = $1", imported)
                await db.execute("DELETE FROM weights WHERE user_id = $1 AND day > '2026-01-01'", imported)
                await db.execute("DELETE FROM applied_changes WHERE user_id = $1", imported)
                await db.execute("UPDATE users SET apple_sub = NULL, apple_refresh_token = NULL, apple_linked_at = NULL,"
                                 " revision = 1, lineage = '{}' WHERE id = $1", imported)
            await finish_restore(db)

        await sync(phone, server)
        answer, said = await sign_in()
        assert said == "keep" and phone.token is None and phone.rows() == full, "the only full copy stays"
        await link_them(server, pool, answer["userId"], imported)
        answer, said = await sign_in()
        assert (answer["userId"], said) == (str(imported), "ready")
        await sync(phone, server)
        assert phone.rows() == full and not phone.queue()
        _, copy = await server.data(phone.token)
        assert len(copy["data"]["weights"]) == 3, copy
        phone.db.close()


@pytest.mark.parametrize("case", [
    wrong_content, half_a_copy, definite_answers, limits, queue_over_a_new_copy, a_restored_backup, a_refused_whole_copy,
    an_old_file_that_repeats, unsent_changes_and_a_link, another_person_on_a_phone_with_unsent_changes, a_link_that_a_restore_lost],
    ids=lambda case: case.__name__)
def test_answers(on_a_server, case):
    on_a_server(case)


@pytest.mark.parametrize("contract, answer", [(1, (426, {"code": "app_too_old", "oldest": 2})), (4, (503, {"code": "unavailable"}))])
def test_another_contract(on_a_server, contract, answer):
    async def case(server, pool):
        client = await Client(server, pool).start()
        assert await server.change(client.token, "{}", contract) == answer
        assert await server.data(client.token, contract=contract) == answer
        assert await server.replace(client.token, "{}", contract) == answer
    on_a_server(case)


def test_broken_changes_get_an_answer(on_a_server):
    on_a_server(fuzz, count=1500)


def test_broken_text_gets_an_answer(on_a_server):
    on_a_server(raw_fuzz, count=500)


def test_changes_that_arrive_together(on_a_server):
    """Eight at once on one base: one is applied. One change eight times at once: every answer is the same."""
    async def case(server, pool):
        for _ in range(20):
            client = await Client(server, pool).start()
            answers = await asyncio.gather(*(client.change(baseRevision=0, inserts={"weights": [weighed(day, 70)]}) for day in range(1, 9)))
            assert sorted(status for status, _ in answers) == [200] + [409] * 7, answers
            same = {"id": str(uuid.uuid4()), "baseRevision": 1, "inserts": {"foods": [food()]}}
            assert await asyncio.gather(*(client.change(**same) for _ in range(8))) == [(200, {"revision": 2})] * 8
            assert await pool.fetchval("SELECT count(*) FROM foods WHERE user_id = $1", uuid.UUID(client.user)) == 1
    on_a_server(case)


def test_a_copy_is_given_back_once(on_a_server):
    async def case(server, pool):
        client = await Client(server, pool).start()
        old_epoch = client.epoch
        async with pool.acquire() as db:
            await restored(db, server)
        # The session is over, and the same person signs in again.
        person = await pool.fetchval("SELECT apple_sub FROM users WHERE id = $1", uuid.UUID(client.user))
        _, answer = await server.sign_in(proof(person))
        status, changed = await server.data(answer["token"], old_epoch, 5)
        assert (status, changed["code"], changed["restoredFrom"]) == (409, "epoch_changed", {old_epoch: 0})
        rows = {table: [] for table in ("recipes", "profiles", "dailyTargets", "weights", "diaryEntries")}
        copy = json.dumps({"epoch": changed["epoch"], "lineage": {old_epoch: 5}, "data": {**rows, "foods": [food()]}})
        answers = await asyncio.gather(*(server.replace(answer["token"], copy) for _ in range(4)))
        assert sorted(status for status, _ in answers) == [200, 409, 409, 409]
        assert {body["code"] for status, body in answers if status == 409} == {"replace_not_allowed"}
    on_a_server(case)
