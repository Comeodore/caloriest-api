import asyncio
import hashlib
import uuid

import asyncpg
import pytest

from accounts import Files, add_account_without_sign_in, add_food, delete_account, link, start_session, unlink, waits_for_a_lock
from app import sessions
from app.apple import Identity
from app.photos import Photos
from app.sessions import Refused, Session, authenticate, lock_session


async def refused(call, code, status=401):
    with pytest.raises(Refused) as refusal:
        await call
    assert (refusal.value.status, refusal.value.body["code"]) == (status, code)


async def write(conn, token):
    async with conn.transaction():
        session = await lock_session(conn, token)
        await add_food(conn, session.user_id)
        await conn.execute("UPDATE users SET revision = revision + 1 WHERE id = $1", session.user_id)


async def foods(pool):
    return await pool.fetchval("SELECT count(*) FROM foods")


async def users(pool):
    return await pool.fetchval("SELECT count(*) FROM users")


async def age_sign_in(pool, minutes):
    await pool.execute("UPDATE sessions SET signed_in_at = signed_in_at - $1 * interval '1 minute'", minutes)


def test_first_and_second_sign_in(in_database, fake):
    async def go(pool):
        apple = fake.service()
        first_id, old = await start_session(pool, apple, *fake.sheet())
        async with pool.acquire() as conn:
            assert await authenticate(conn, old) == Session(first_id, 0)
            second_id, new = await start_session(pool, apple, *fake.sheet())
            assert second_id == first_id and new != old
            await refused(authenticate(conn, old), "session_ended")
            assert (await authenticate(conn, new)).user_id == first_id
        assert await pool.fetchval("SELECT count(*) FROM sessions") == 1
    in_database(go)


def test_only_the_hash_is_stored(in_database, fake):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        assert await pool.fetchval("SELECT token_hash FROM sessions") == hashlib.sha256(token.encode()).digest()
        assert token.split("_", 2)[2] not in str(await pool.fetch("SELECT s::text, u::text FROM sessions s, users u"))
    in_database(go)


def test_two_first_sign_ins_of_one_person_at_once(in_database, fake):
    async def go(pool):
        apple = fake.service()
        results = await asyncio.gather(*(start_session(pool, apple, *fake.sheet()) for _ in range(6)))
        assert len({user for user, _ in results}) == 1 and await users(pool) == 1
        async with pool.acquire() as conn:
            alive = 0
            for _, token in results:
                try:
                    await authenticate(conn, token)
                    alive += 1
                except Refused as refusal:
                    assert refusal.body["code"] == "session_ended"
        assert alive == 1
    in_database(go)


def test_apple_failures(in_database, fake):
    async def go(pool):
        apple = fake.service()
        token, code, nonce = fake.sheet()
        await refused(start_session(pool, apple, token, "made-up", nonce), "apple_refused")
        fake.token_answer = TimeoutError()
        await refused(start_session(pool, apple, token, code, nonce), "apple_unavailable", 503)
        assert await users(pool) == 0
        fake.token_answer = None                     # the code was not used: the same request may be repeated
        await start_session(pool, apple, token, code, nonce)
    in_database(go)


def test_a_replayed_sign_in_request_does_not_end_the_session(in_database, fake):
    async def go(pool):
        apple, sheet = fake.service(), fake.sheet()
        _, token = await start_session(pool, apple, *sheet)
        await refused(start_session(pool, apple, *sheet), "apple_refused")
        async with pool.acquire() as conn:
            await authenticate(conn, token)
    in_database(go)


def test_an_equal_email_does_not_link(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_account_without_sign_in(conn, email="same@example.com")
        new, _ = await start_session(pool, fake.service(), *fake.sheet(email="same@example.com", email_verified=True))
        assert new != old and await users(pool) == 2
        assert await pool.fetchval("SELECT apple_sub FROM users WHERE id = $1", old) is None
    in_database(go)


@pytest.mark.parametrize("token, code", [
    ("", "invalid_token"), ("cal_", "invalid_token"), ("cal_" + "0" * 80, "invalid_token"), ("cal_" + "0" * 32 + "_" + "é" * 43, "invalid_token"),
    ("eyJhbGciOiJSUzI1NiJ9.e30.c2ln", "invalid_token"), ("cal_" + "0" * 32 + "_" + "a" * 43, "session_ended")])
def test_tokens_that_open_nothing(in_database, token, code):
    async def go(pool):
        async with pool.acquire() as conn:
            for call in (authenticate, lock_session):
                async with conn.transaction():
                    await refused(call(conn, token), code)
    in_database(go)


def test_the_id_inside_the_token_proves_nothing(in_database, fake):
    async def go(pool):
        victim, _ = await start_session(pool, fake.service(), *fake.sheet("victim"))
        _, own = await start_session(pool, fake.service(), *fake.sheet("thief"))
        forged = f"cal_{victim.hex}_{own.split('_', 2)[2]}"
        async with pool.acquire() as conn:
            await refused(authenticate(conn, forged), "session_ended")
            async with conn.transaction():
                await refused(lock_session(conn, forged), "session_ended")
            await sessions.sign_out(conn, forged)
        assert await pool.fetchval("SELECT count(*) FROM sessions") == 2
    in_database(go)


def test_a_replaced_phone_writes_nothing_after_the_new_sign_in(in_database, fake):
    async def go(pool):
        _, old = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as new_phone, pool.acquire() as old_phone:
            signing_in = new_phone.transaction()
            await signing_in.start()
            await sessions.sign_in(new_phone, Identity("person-1", None), "refresh")
            late = asyncio.create_task(write(old_phone, old))
            await waits_for_a_lock(pool, late)
            await signing_in.commit()
            await refused(late, "session_ended")
        assert await foods(pool) == 0
    in_database(go)


def test_the_new_phone_sees_a_write_that_came_before_its_sign_in(in_database, fake):
    async def go(pool):
        user, old = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as old_phone:
            writing = old_phone.transaction()
            await writing.start()
            await lock_session(old_phone, old)
            await add_food(old_phone, user)
            new = asyncio.create_task(start_session(pool, fake.service(), *fake.sheet()))
            await waits_for_a_lock(pool, new)
            await writing.commit()
            await new
        assert await foods(pool) == 1           # written before the new phone has a token to ask for its copy
    in_database(go)


def test_sign_out(in_database, fake):
    async def go(pool):
        _, old = await start_session(pool, fake.service(), *fake.sheet())
        _, new = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as conn:
            await sessions.sign_out(conn, old)
            await authenticate(conn, new)
            await sessions.sign_out(conn, new)
            await sessions.sign_out(conn, new)
            await refused(authenticate(conn, new), "session_ended")
        assert await users(pool) == 1
    in_database(go)


def test_confirming_keeps_the_token(in_database, fake):
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        await age_sign_in(pool, 60)
        await refused(delete_account(pool, fake.service(), token), "reauth_required")
        assert await users(pool) == 1
        await sessions.confirm_session(pool, fake.service(), token, *fake.sheet())
        assert await delete_account(pool, fake.service(), token) == {
            "deleted": True, "appleRevoked": True}
        assert await users(pool) == 0
    in_database(go)


def test_confirming_takes_the_new_refresh_token(in_database, fake):
    """The one of the first sign-in may be revoked since, and a deletion would revoke nothing."""
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        stored = "SELECT apple_refresh_token FROM users"
        first = await pool.fetchval(stored)
        await sessions.confirm_session(pool, fake.service(), token, *fake.sheet())
        second = await pool.fetchval(stored)
        assert second != first
        await delete_account(pool, fake.service(), token)
        assert fake.revoked == [second]
    in_database(go)


def test_confirming_with_another_apple_id_changes_nothing(in_database, fake):
    """With POST /v1/session for this, the phone would get a new empty account and delete that one."""
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        await age_sign_in(pool, 60)
        await refused(sessions.confirm_session(pool, fake.service(), token, *fake.sheet("person-2")),
                      "different_apple_account", 409)
        assert await users(pool) == 1
        await refused(delete_account(pool, fake.service(), token), "reauth_required")
    in_database(go)


def test_deletion_takes_everything_of_this_user_only(in_database, fake):
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        other, other_token = await start_session(pool, fake.service(), *fake.sheet("person-2"))
        for owner, photo in ((user, "photo-of-this-user"), (other, "photo-of-the-other")):
            await add_food(pool, owner)
            await pool.execute("INSERT INTO recipe_images (id, size_bytes, user_id) VALUES ($1, 1, $2)", photo, owner)
        files = []

        async def delete_files(ids):
            files.extend(ids)
            assert await users(pool) == 2       # not committed yet: a failure here brings the rows back
        stored = await pool.fetchval("SELECT apple_refresh_token FROM users WHERE id = $1", user)
        await delete_account(pool, fake.service(), token, Files(delete_files))
        assert files == ["photo-of-this-user"] and fake.revoked == [stored]
        assert await pool.fetch("SELECT user_id FROM foods") == [(other,)]
        assert await pool.fetchval("SELECT user_id FROM deleted_accounts") == user
        async with pool.acquire() as conn:
            await refused(authenticate(conn, token), "account_deleted", 410)
            await authenticate(conn, other_token)
        await refused(delete_account(pool, fake.service(), token), "account_deleted", 410)
    in_database(go)


@pytest.mark.parametrize("answer", [
    TimeoutError(), (500, None), (400, {"error": "invalid_client"})])
def test_deletion_when_apple_does_not_revoke(in_database, fake, answer):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        fake.revoke_answer = answer
        assert await delete_account(pool, fake.service(), token) == {
            "deleted": True, "appleRevoked": False}
        assert await users(pool) == 0
    in_database(go)


def test_a_late_request_cannot_bring_the_account_back(in_database, fake):
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        deleting = asyncio.Event()

        async def slow_files(ids):
            deleting.set()
            await waits_for_a_lock(pool, late)

        async def late_write():
            await deleting.wait()
            async with pool.acquire() as conn:
                await write(conn, token)
        late = asyncio.create_task(late_write())
        await delete_account(pool, fake.service(), token, Files(slow_files))
        await refused(late, "account_deleted", 410)
        with pytest.raises(asyncpg.ForeignKeyViolationError):     # even a route that forgot the lock
            await add_food(pool, user)
        assert await users(pool) == 0 and await foods(pool) == 0
    in_database(go)


def test_a_sign_in_during_a_deletion_makes_a_new_account(in_database, fake):
    async def go(pool):
        old, token = await start_session(pool, fake.service(), *fake.sheet())
        started = []

        async def slow_files(ids):
            started.append(asyncio.create_task(start_session(pool, fake.service(), *fake.sheet())))
            await waits_for_a_lock(pool, started[0])
        await delete_account(pool, fake.service(), token, Files(slow_files))
        new, _ = await started[0]
        assert new != old and await users(pool) == 1
    in_database(go)


async def sign_in_with(pool, fake, local_user, sub="person-1"):
    return await sessions.start_session(pool, fake.service(), *fake.sheet(sub), local_user={"id": str(local_user)})


def test_the_id_of_a_held_copy_opens_and_makes_nothing(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            unclaimed = await add_account_without_sign_in(conn)
        other, _ = await start_session(pool, fake.service(), *fake.sheet("person-2"))
        free = uuid.uuid4()
        for number, owned in enumerate((unclaimed, other, free)):
            user, _, local_copy = await sign_in_with(pool, fake, owned, f"thief-{number}")
            assert user not in (unclaimed, other, free) and local_copy == "keep"
        assert await pool.fetchval("SELECT apple_sub FROM users WHERE id = $1", unclaimed) is None
    in_database(go)


def test_a_linked_copy_is_told_to_move_only_to_its_own_target(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            target = await add_account_without_sign_in(conn)
            source, _ = await start_session(pool, fake.service(), *fake.sheet())
            assert await link(conn, source, target, lambda text, answer: True)
        assert (await sign_in_with(pool, fake, source)).local_copy == "move"
        assert (await sign_in_with(pool, fake, source, "person-2")).local_copy == "erase"
        async with pool.acquire() as conn:
            assert await unlink(conn, target, lambda text, answer: True)
        assert (await sign_in_with(pool, fake, source)).local_copy == "erase"
    in_database(go)


@pytest.mark.parametrize("wrong", [
    {}, "x", {"id": "x"}, {"id": None}])
def test_a_wrong_held_copy_does_not_use_up_the_code(in_database, fake, wrong):
    async def go(pool):
        sheet = fake.sheet()
        await refused(start_session(pool, fake.service(), *sheet, local_user=wrong), "refused", 422)
        await start_session(pool, fake.service(), *sheet)
    in_database(go)


def test_a_connection_that_dies_while_the_files_go(in_database, fake):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        await pool.execute("ALTER DATABASE " + await pool.fetchval("SELECT current_database()")
                           + " SET idle_in_transaction_session_timeout = '200ms'")
        await pool.expire_connections()

        async def slow(ids):
            await asyncio.sleep(0.6)
        await refused(delete_account(pool, fake.service(), token, Files(slow)), "deletion_incomplete", 503)
        assert await users(pool) == 1 and fake.revoked == []
        await delete_account(pool, fake.service(), token)
        assert await users(pool) == 0
    in_database(go)


def test_a_file_that_cannot_be_moved_leaves_every_file_and_row(in_database, fake, tmp_path):
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        photos = Photos(tmp_path)
        photos.prepare()
        for name in ("one", "two", "three"):
            await photos.write(name, b"x")
            await pool.execute("INSERT INTO recipe_images (id, size_bytes, user_id) VALUES ($1, 1, $2)", name, user)
        (photos.deleting / "two.jpg").mkdir()       # a rename onto a folder fails
        (photos.deleting / "two.jpg" / "x").touch()
        await refused(delete_account(pool, fake.service(), token, photos), "deletion_incomplete", 503)
        assert {path.name for path in tmp_path.glob("*.jpg")} == {"one.jpg", "two.jpg", "three.jpg"}
        assert await pool.fetchval("SELECT count(*) FROM recipe_images") == 3
        (photos.deleting / "two.jpg" / "x").unlink()
        (photos.deleting / "two.jpg").rmdir()
        await delete_account(pool, fake.service(), token, photos)
        assert not list(tmp_path.glob("**/*.jpg"))
    in_database(go)


def test_a_connection_that_dies_in_the_commit(in_database, fake):
    """The server committed and only the answer was lost, so no file is put back."""
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        files = Files()
        original = asyncpg.transaction.Transaction.__aexit__

        async def dies(self, *args):
            await original(self, *args)
            if ("aside", []) in files.calls and args[0] is None:
                files.calls.append(("lost",))
                asyncpg.transaction.Transaction.__aexit__ = original
                raise asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
        asyncpg.transaction.Transaction.__aexit__ = dies
        try:
            await refused(delete_account(pool, fake.service(), token, files), "deletion_incomplete", 503)
        finally:
            asyncpg.transaction.Transaction.__aexit__ = original
        assert ("lost",) in files.calls and ("back", []) not in files.calls and await users(pool) == 0
        await refused(delete_account(pool, fake.service(), token), "account_deleted", 410)
    in_database(go)
