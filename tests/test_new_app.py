"""The routes of accounts and the sync over HTTP, on a real Postgres with the rights of the service: every answer of the
protocol, a session on the routes of photos and shares, and what a build from before the accounts hears."""
import os
import uuid

import asyncpg

from accounts import add_imported, database, finish_restore, link
from app import main
from app.sync import MAX_CHANGE_BYTES, MAX_COPY_BYTES
from conftest import OLD_BUILD
from test_answers import food, recipe

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SHARE = {"v": 1, "d": [{"n": "Борщ"}]}
WEIGHT = {"weights": [{"day": "2026-01-01", "kg": 70.5}]}


def test_a_day_of_a_phone(running):
    async def scenario(phone, pool):
        anna = phone()
        answer = await anna.sign_in()
        assert set(answer) == {"userId", "token", "localCopy"} and answer["localCopy"] == "erase"
        assert await anna.change(inserts=WEIGHT) == {"revision": 1}
        copy = await anna.ask("GET", "/v1/data", 200, params={"epoch": anna.epoch, "knownRevision": 0})
        assert (copy["revision"], copy["data"]["weights"]) == (1, WEIGHT["weights"]) and set(copy) == {"epoch", "revision", "lineage", "data"}
        assert await anna.ask("GET", "/v1/data", 204, params={"epoch": anna.epoch, "knownRevision": 1}) is None
        same = {"id": str(uuid.uuid4()), "epoch": anna.epoch, "baseRevision": 1, "inserts": {}}
        for _ in range(2):      # the first answer was lost
            assert await anna.ask("POST", "/v1/changes", 200, json=same) == {"revision": 2}
        assert await anna.ask("DELETE", "/v1/session", 200) == {}
        assert await anna.ask("GET", "/v1/data", 401) == {"code": "session_ended"}
    running(scenario)


def test_the_answers_to_a_change(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts=WEIGHT)
        assert await anna.change(409, inserts=WEIGHT) == {"code": "stale", "revision": 1}
        assert await anna.change(409, base=5, inserts=WEIGHT) == {"code": "server_behind"}
        assert await anna.change(422, base=1, inserts={"weights": [{"day": "2026-01-01", "kg": 900}]}) == {
            "code": "refused", "reason": "weights_kg_check"}
        too_large = {"code": "refused", "reason": "too_large"}
        assert await anna.ask("POST", "/v1/changes", 422, content=b"x" * (MAX_CHANGE_BYTES + 1)) == too_large
        assert await anna.ask("POST", "/v1/changes", 422, content=b"\xff{") == {"code": "refused", "reason": "not_json"}
        assert await anna.ask("GET", "/v1/data", 422, params={"knownRevision": "x"}) == {"code": "refused", "reason": "knownRevision"}
        assert await anna.ask("GET", "/v1/data", 422, params={"knownRevision": "9" * 5000}) == {"code": "refused", "reason": "knownRevision"}
        for version, status, said in (("1", 426, {"code": "app_too_old", "oldest": 2}), ("3", 503, {"code": "unavailable"})):
            for method, path in (("POST", "/v1/changes"), ("GET", "/v1/data"), ("POST", "/v1/data")):
                assert await anna.ask(method, path, status, headers={"X-Caloriest-Contract": version}) == said
        for wrong in ("", "Bearer", "Bearer nonsense", "Bearer cal_nonsense"):
            for method, path in (("POST", "/v1/changes"), ("GET", "/v1/data"), ("POST", "/v1/data")):
                assert await anna.ask(method, path, 401, headers={"Authorization": wrong}) == {"code": "invalid_token"}
    running(scenario)


def test_a_copy_goes_back_after_a_restore(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        async with pool.acquire() as conn:
            await finish_restore(conn)
        old = anna.epoch
        assert await anna.change(401, inserts=WEIGHT) == {"code": "session_ended"}
        await anna.sign_in()
        assert await anna.ask("GET", "/v1/data", 409, params={"epoch": old, "knownRevision": 4}) == {
            "code": "epoch_changed", "epoch": anna.epoch, "restoredFrom": {old: 0}}
        rows = {table: [] for table in ("foods", "recipes", "profiles", "dailyTargets", "diaryEntries")}
        copy = {"epoch": anna.epoch, "lineage": {old: 4}, "data": {**rows, **WEIGHT}}
        assert await anna.ask("POST", "/v1/data", 422, json={**copy, "data": WEIGHT}) == {"code": "refused", "reason": "data"}
        given = await anna.ask("POST", "/v1/data", 200, json=copy)
        assert given["revision"] == 5 and given["data"]["weights"] == WEIGHT["weights"]
        assert await anna.ask("POST", "/v1/data", 409, json=copy) == {"code": "replace_not_allowed"}
    running(scenario)


def test_a_body_that_is_too_large_is_not_read_to_its_end(running):
    async def scenario(phone, pool):
        anna, sent = phone(), []
        await anna.sign_in()

        async def endless():
            while True:
                sent.append(1)
                yield b"x" * 1_000_000
        for path, limit, status in (("/v1/changes", MAX_CHANGE_BYTES, 422), ("/v1/data", MAX_COPY_BYTES, 413)):
            sent.clear()
            assert await anna.ask("POST", path, status, content=endless()) == {"code": "refused", "reason": "too_large"}
            assert len(sent) <= limit / 1_000_000 + 2
            sent.clear()
            assert await anna.ask("POST", path, 401, content=endless(), headers={"Authorization": ""}) == {"code": "invalid_token"}
            assert not sent, "somebody without a session made the service read"
        assert (await anna.ask("POST", "/v1/session", 413, content=endless()))["reason"] == "too_large"
    running(scenario)


def test_the_answers_to_a_sign_in(running, fake):
    async def scenario(phone, pool):
        anna = phone()
        refused = {"code": "refused", "reason": "envelope"}
        for wrong in ([], {}, {**anna.sheet(), "code": None}, {**anna.sheet(), "nonce": 5}):
            assert await anna.ask("POST", "/v1/session", 422, json=wrong) == refused
        assert await anna.ask("POST", "/v1/session", 422, content=b"{") == {"code": "refused", "reason": "not_json"}
        assert await anna.ask("POST", "/v1/session", 422, json={**anna.sheet(), "localUser": "x"}) == {"code": "refused", "reason": "localUser"}
        assert await anna.ask("POST", "/v1/session", 401, json={**anna.sheet(), "code": "made-up"}) == {"code": "apple_refused"}
        fake.token_answer = TimeoutError()
        assert await anna.ask("POST", "/v1/session", 503, json=anna.sheet()) == {"code": "apple_unavailable"}
        fake.token_answer = None
        await anna.sign_in()
        again = await phone().sign_in(localUser={"id": anna.user})
        assert (again["userId"], again["localCopy"]) == (anna.user, "erase")
        assert await anna.ask("GET", "/v1/data", 401) == {"code": "session_ended"}
    running(scenario)


def test_an_account_is_confirmed_and_deleted(running, fake, photo_folder):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts=WEIGHT)
        photo = (await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]
        await anna.ask("POST", "/v1/recipe-share", 200, json=SHARE)
        await pool.execute("UPDATE sessions SET signed_in_at = now() - interval '11 minutes'")
        assert await anna.ask("DELETE", "/v1/account", 401) == {"code": "reauth_required"}
        assert await anna.ask("POST", "/v1/session/confirm", 409, json=anna.sheet("boris")) == {"code": "different_apple_account"}
        assert await anna.ask("POST", "/v1/session/confirm", 200, json=anna.sheet()) == {}
        blocked = photo_folder / f"deleting/{photo}.jpg"
        (blocked / "x").mkdir(parents=True)     # a rename onto a folder fails
        assert await anna.ask("DELETE", "/v1/account", 503) == {"code": "deletion_incomplete"}
        assert (photo_folder / f"{photo}.jpg").exists() and (await anna.ask("GET", "/v1/data", 200))["revision"] == 1
        (blocked / "x").rmdir()
        blocked.rmdir()
        assert await anna.ask("DELETE", "/v1/account", 200) == {"deleted": True, "appleRevoked": True}
        assert not list(photo_folder.rglob("*.jpg")) and len(fake.revoked) == 1
        for method, path in (("DELETE", "/v1/account"), ("GET", "/v1/data"), ("POST", "/v1/changes"), ("GET", "/v1/search?q=x")):
            assert await anna.ask(method, path, 410) == {"code": "account_deleted"}
        for table in ("users", "weights", "recipe_images", "recipe_shares"):
            assert await pool.fetchval(f"SELECT count(*) FROM {table}") == 0
    running(scenario)


def test_photos_and_shares_of_a_session(running):
    async def scenario(phone, pool):
        anna, boris = phone(), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        assert await anna.ask("GET", "/v1/product?slug=none:1", 404) is not None
        photo = await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG)
        assert photo["url"].endswith(photo["id"])
        copy = (await boris.ask("POST", f"/v1/recipe-image/{photo['id']}/copy", 200))["id"]
        owners = {row["id"]: str(row["user_id"]) for row in await pool.fetch("SELECT id, user_id FROM recipe_images")}
        assert owners == {photo["id"]: anna.user, copy: boris.user}
        product = food()
        await anna.change(inserts={"foods": [product], "recipes": [{**recipe(product["id"]), "photoId": photo["id"]}]})
        for path in (f"/v1/recipe-image/{photo['id']}", "/v1/recipe-image"):
            assert await anna.ask("DELETE", path, 409) == {"code": "photo_in_use"}
        assert await boris.ask("DELETE", f"/v1/recipe-image/{photo['id']}", 200) == {"deleted": False}
        assert await boris.ask("DELETE", f"/v1/recipe-image/{copy}", 200) == {"deleted": True}
        assert (await anna.client.get(f"/v1/recipe-image/{photo['id']}")).content == JPEG
        await anna.ask("POST", "/v1/recipe-share", 200, json=SHARE)
        assert await boris.ask("DELETE", "/v1/recipe-share", 200) == {"deleted": 0}
        assert await anna.ask("DELETE", "/v1/recipe-share", 200) == {"deleted": 1}
        await phone().sign_in()     # another phone of the same person
        for method, path in (("GET", "/v1/search?q=x"), ("POST", "/v1/recipe-image"), ("POST", "/v1/recipe-share"), ("DELETE", "/v1/recipe-share"),
                             ("DELETE", "/v1/recipe-image"), ("DELETE", f"/v1/recipe-image/{photo['id']}"), ("DELETE", "/v1/account")):
            assert await anna.ask(method, path, 401) == {"code": "session_ended"}
        assert await pool.fetchval("SELECT count(*) FROM recipe_images WHERE user_id = $1", uuid.UUID(anna.user)) == 1
    running(scenario)


def test_the_database_is_away(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        name = await pool.fetchval("SELECT current_database()")
        async with pool.acquire() as conn:
            await conn.execute("SELECT FROM users WHERE id = $1", uuid.UUID(anna.user))
            async with conn.transaction():      # somebody holds the row for longer than the limit
                await conn.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", uuid.UUID(anna.user))
                full, main.server.pool = main.server.pool, await asyncpg.create_pool(
                    database(name), min_size=1, max_size=1, server_settings={"role": "caloriest_api", "lock_timeout": "100ms"})
                assert await anna.change(503, inserts=WEIGHT) == {"code": "unavailable"}
        await main.server.pool.close()
        with monkeypatch.context() as away:
            away.setattr(main.db, "_pool", await asyncpg.create_pool(database(name), min_size=0, host="127.0.0.1", port=1))
            for method, path in (("GET", "/v1/data"), ("POST", "/v1/changes"), ("GET", "/v1/search?q=x"), ("DELETE", "/v1/session")):
                assert await anna.ask(method, path, 503) == {"code": "unavailable"}
            assert await anna.ask("DELETE", "/v1/account", 503) == {"code": "deletion_incomplete"}
        main.server.pool = full
        assert await anna.change(inserts=WEIGHT) == {"revision": 1}
    running(scenario)


CALLERS_ROUTES = [
    ("GET", "/v1/search?q=x", {}), ("GET", "/v1/product?slug=zakaz:1", {}), ("GET", "/v1/barcode/1", {}), ("GET", "/v1/ai?q=x", {}),
    ("POST", "/v1/recipe-share", {"json": SHARE}), ("DELETE", "/v1/recipe-share", {}), ("POST", "/v1/recipe-image", {"content": JPEG}),
    ("POST", "/v1/recipe-image/{photo}/copy", {}), ("DELETE", "/v1/recipe-image/{photo}", {}), ("DELETE", "/v1/recipe-image", {}),
    ("DELETE", "/v1/account", {})]


def test_a_build_from_before_the_accounts_is_told_to_update(running, photo_folder):
    """Its token is not a session: the same answer on every route that takes a caller, and nothing is changed."""
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts=WEIGHT)
        photo = (await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]
        await anna.ask("POST", "/v1/recipe-share", 200, json=SHARE)
        counts = "SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM weights), (SELECT count(*) FROM recipe_images), (SELECT count(*) FROM recipe_shares)"
        before = await pool.fetchrow(counts)
        for method, path, more in CALLERS_ROUTES:
            answer = await anna.client.request(method, path.format(photo=photo), headers=OLD_BUILD, **more)
            assert (answer.status_code, answer.json()) == (426, {"code": "app_too_old", "oldest": 2}), (method, path)
        assert await pool.fetchrow(counts) == before and [path.name for path in photo_folder.rglob("*.jpg")] == [f"{photo}.jpg"]
    running(scenario)


def test_the_imported_account_gets_its_person(running):
    async def scenario(phone, pool):
        anna = phone()
        temporary = await anna.sign_in()
        async with pool.acquire() as conn:
            target = await add_imported(conn)
            assert await link(conn, uuid.UUID(temporary["userId"]), target, lambda text, answer: True)
        assert await anna.ask("GET", "/v1/data", 401) == {"code": "session_ended"}
        answer = await anna.sign_in(localUser={"id": temporary["userId"]})
        assert (answer["userId"], answer["localCopy"]) == (str(target), "move")
        assert len((await anna.ask("GET", "/v1/data", 200))["data"]["diaryEntries"]) == 3
    running(scenario)


def test_nothing_personal_is_logged(running, caplog):
    async def scenario(phone, pool):
        anna = phone()
        sheet = anna.sheet()
        await anna.sign_in()
        await anna.change(422, inserts={"weights": [{"day": "2026-01-01", "kg": 900.25}]})
        await anna.ask("POST", "/v1/session", 401, json={**sheet, "code": "a-made-up-code"})
        await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG)
        await anna.ask("DELETE", "/v1/account", 200)
        said = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("app"))
        for secret in (anna.user, anna.token, sheet["identityToken"], "a-made-up-code", "900.25", "anna@"):
            assert secret not in said
    caplog.set_level("DEBUG")
    running(scenario)


def test_the_nightly_clean_up(running, photo_folder):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts=WEIGHT)
        await anna.change(base=1, deletes={"weights": ["2026-01-01"]})
        await pool.execute("UPDATE applied_changes SET applied_at = now() - interval '91 days' WHERE revision = 1")
        photo = (await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]
        for name in ("deleting/left", "aside/old"):
            (photo_folder / f"{name}.jpg").write_bytes(JPEG)
        os.utime(photo_folder / "aside/old.jpg", (0, 0))
        await main.db.set_query_alias("a miss", None, False)
        await pool.execute("UPDATE gemini_queries SET created_at = now() - interval '2 days'")
        await main._clean_up()
        assert [row["revision"] for row in await pool.fetch("SELECT revision FROM applied_changes")] == [2]
        assert [path.name for path in photo_folder.rglob("*.jpg")] == [f"{photo}.jpg"]
        assert await pool.fetchval("SELECT count(*) FROM gemini_queries") == 0
    running(scenario)


def test_the_deployed_service_has_no_test_route():
    assert not [route.path for route in main.app.routes if "test" in route.path]
