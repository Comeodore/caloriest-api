import asyncio
import hashlib
import uuid

import asyncpg
import pytest

from accounts import Files, add_food, add_imported, delete_account, link, start_session, unlink, waits_for_a_lock
from app import sessions
from app.apple import Identity
from app.photos import Photos
from app.sessions import Refused, Session, authenticate, lock_session, own_token


async def refused(call, code, status=401):
    with pytest.raises(Refused) as refusal:
        await call
    assert (refusal.value.status, refusal.value.code) == (status, code)


async def write(conn, token):
    """A write request: the lock, then the change, as in section 6 of the design."""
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


# -- signing in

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
                    assert refusal.code == "session_ended"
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
            old = await add_imported(conn, email="same@example.com")
        new, _ = await start_session(pool, fake.service(), *fake.sheet(email="same@example.com", email_verified=True))
        assert new != old and await users(pool) == 2
        assert await pool.fetchval("SELECT apple_sub FROM users WHERE id = $1", old) is None
    in_database(go)


def test_a_second_apple_id_is_another_account(in_database, fake):
    async def go(pool):
        first, token = await start_session(pool, fake.service(), *fake.sheet("person-1", email="same@example.com"))
        second, _ = await start_session(pool, fake.service(), *fake.sheet("person-1b", email="same@example.com"))
        assert first != second
        async with pool.acquire() as conn:
            assert (await authenticate(conn, token)).user_id == first
    in_database(go)


# -- the token

@pytest.mark.parametrize("header, token", [
    ("Bearer cal_x", "cal_x"), ("bearer   cal_x ", "cal_x"), ("Bearer cal_", "cal_"), ("Bearer eyJhbGci.e30.x", None), ("Bearer CAL_x", None),
    ("Basic cal_x", None), ("cal_x", None), ("Bearer x cal_x", None), ("Bearer", None), ("", None), (None, None)])
def test_the_first_characters_decide_whose_token_it_is(header, token):
    assert own_token(header) == token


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


def test_an_apple_identity_token_is_no_session(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            await refused(authenticate(conn, fake.token()), "invalid_token")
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


# -- the race: the old phone writes while the new one signs in

async def race(pool, fake, check):
    """The old phone's write starts while a sign-in is not committed yet. Returns (was it written, its refusal)."""
    user, old = await start_session(pool, fake.service(), *fake.sheet())
    async with pool.acquire() as new_phone, pool.acquire() as old_phone:
        signing_in = new_phone.transaction()
        await signing_in.start()
        await sessions.sign_in(new_phone, Identity("person-1", None), "refresh")

        async def late_write():
            async with old_phone.transaction():
                await check(old_phone, user, old)
                await add_food(old_phone, user)
        late = asyncio.create_task(late_write())
        await waits_for_a_lock(pool, late)
        await signing_in.commit()
        try:
            await late
        except Refused as refusal:
            return await foods(pool), refusal.code
        return await foods(pool), None


def test_race_one_statement_lets_the_old_phone_write(in_database, fake):
    """The hole. It looks right: it checks the hash and takes the lock. But it reads `sessions` as it was before
    it began to wait."""
    async def one_statement(conn, user, token):
        if not await conn.fetchval(
                "SELECT true FROM users u JOIN sessions s ON s.user_id = u.id "
                "WHERE u.id = $1 AND s.token_hash = $2 FOR UPDATE OF u", user, sessions.token_hash(token)):
            raise Refused(401, "session_ended")

    async def go(pool):
        assert await race(pool, fake, one_statement) == (1, None)
    in_database(go)


def test_race_a_check_before_the_transaction_lets_the_old_phone_write(in_database, fake):
    """The way of the service today: a dependency checks the token, and the route writes later."""
    async def go(pool):
        user, old = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as conn:
            checked = await authenticate(conn, old)
            await start_session(pool, fake.service(), *fake.sheet())
            copy = await foods(pool)
            async with conn.transaction():
                await conn.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", checked.user_id)
                await add_food(conn, checked.user_id)
        assert (copy, await foods(pool)) == (0, 1)
    in_database(go)


def test_race_lock_session_closes_it(in_database, fake):
    async def go(pool):
        assert await race(pool, fake, lambda conn, user, token: lock_session(conn, token)) == (0, "session_ended")
    in_database(go)


def test_race_the_other_order_the_new_phone_sees_the_write(in_database, fake):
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
        assert await foods(pool) == 1           # before the new phone has a token to ask for its copy
    in_database(go)


def test_many_writes_against_many_sign_ins(in_database, fake):
    """No order chosen: after each sign-in, nothing of an older token may appear."""
    async def go(pool):
        apple = fake.service()
        _, token = await start_session(pool, apple, *fake.sheet())
        for _ in range(40):
            async def late(token=token):
                async with pool.acquire() as conn:
                    await write(conn, token)
            writes = [asyncio.create_task(late()) for _ in range(3)]
            _, token = await start_session(pool, apple, *fake.sheet())
            copy = await foods(pool)
            for result in await asyncio.gather(*writes, return_exceptions=True):
                assert result is None or (isinstance(result, Refused) and result.code == "session_ended")
            assert await foods(pool) == copy
    in_database(go)


def test_lock_session_refuses_to_be_used_wrongly(in_database, fake):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as conn:
            with pytest.raises(RuntimeError, match="transaction"):
                await lock_session(conn, token)
            with pytest.raises(RuntimeError, match="READ COMMITTED"):
                async with conn.transaction(isolation="repeatable_read"):
                    await lock_session(conn, token)
    in_database(go)


# -- signing out

def test_sign_out(in_database, fake):
    async def go(pool):
        _, old = await start_session(pool, fake.service(), *fake.sheet())
        _, new = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as conn:
            await sessions.sign_out(conn, old)          # the replaced phone signs out: the new one stays
            await authenticate(conn, new)
            await sessions.sign_out(conn, new)
            await sessions.sign_out(conn, new)
            await refused(authenticate(conn, new), "session_ended")
        assert await users(pool) == 1
    in_database(go)


# -- confirming, and deleting the account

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


def test_confirming_with_an_ended_session(in_database, fake):
    async def go(pool):
        _, old = await start_session(pool, fake.service(), *fake.sheet())
        await start_session(pool, fake.service(), *fake.sheet())
        await refused(sessions.confirm_session(pool, fake.service(), old, *fake.sheet()), "session_ended")
        await refused(delete_account(pool, fake.service(), old), "session_ended")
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
        # The answer was lost and the phone repeats it.
        await refused(delete_account(pool, fake.service(), token), "account_deleted", 410)
    in_database(go)


@pytest.mark.parametrize("answer", [
    TimeoutError(), ConnectionError(), (500, None), (503, None), (400, {"error": "invalid_client"}),
    (400, {"error": "invalid_request"}), (400, None)])
def test_deletion_when_apple_does_not_revoke(in_database, fake, answer):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        fake.revoke_answer = answer
        assert await delete_account(pool, fake.service(), token) == {
            "deleted": True, "appleRevoked": False}
        assert await users(pool) == 0
    in_database(go)


def test_deletion_when_a_file_stays(in_database, fake):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())

        async def broken(ids):
            raise PermissionError("photo")
        await refused(delete_account(pool, fake.service(), token, Files(broken)), "deletion_incomplete", 503)
        assert await users(pool) == 1 and fake.revoked == []
        await delete_account(pool, fake.service(), token)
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


def test_the_same_person_after_a_deletion(in_database, fake):
    async def go(pool):
        old, token = await start_session(pool, fake.service(), *fake.sheet())
        await add_food(pool, old)
        await delete_account(pool, fake.service(), token)
        new, new_token = await start_session(pool, fake.service(), *fake.sheet())
        assert new != old and await foods(pool) == 0
        async with pool.acquire() as conn:
            assert await authenticate(conn, new_token) == Session(new, 0)
            await refused(authenticate(conn, token), "account_deleted", 410)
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


# -- the copy a phone already holds

async def sign_in_with(pool, fake, local_user, sub="person-1"):
    return await sessions.start_session(pool, fake.service(), *fake.sheet(sub), local_user={"id": str(local_user)})


def test_the_id_of_a_held_copy_opens_and_makes_nothing(in_database, fake):
    """Whoever knows an id knows an id."""
    async def go(pool):
        async with pool.acquire() as conn:
            imported = await add_imported(conn)
        other, _ = await start_session(pool, fake.service(), *fake.sheet("person-2"))
        free = uuid.uuid4()
        for number, owned in enumerate((imported, other, free)):
            user, _, local_copy = await sign_in_with(pool, fake, owned, f"thief-{number}")
            assert user not in (imported, other, free) and local_copy == "keep"
        assert await pool.fetchval("SELECT apple_sub FROM users WHERE id = $1", imported) is None
    in_database(go)


def test_the_id_of_a_deleted_account_stays_dead(in_database, fake):
    async def go(pool):
        old, token = await start_session(pool, fake.service(), *fake.sheet())
        await delete_account(pool, fake.service(), token)
        user, _, local_copy = await sign_in_with(pool, fake, old)
        assert user != old and local_copy == "erase"
    in_database(go)


def test_a_linked_copy_is_told_to_move_only_to_its_own_target(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            target = await add_imported(conn)
            source, _ = await start_session(pool, fake.service(), *fake.sheet())
            assert await link(conn, source, target, lambda text, answer: True)
        assert (await sign_in_with(pool, fake, source)).local_copy == "move"
        assert (await sign_in_with(pool, fake, source, "person-2")).local_copy == "erase"
        async with pool.acquire() as conn:
            assert await unlink(conn, target, lambda text, answer: True)
        assert (await sign_in_with(pool, fake, source)).local_copy == "erase"
    in_database(go)


@pytest.mark.parametrize("wrong", [
    {}, "x", 5, [], {"id": "x"}, {"id": None}, {"id": 1}, {"id": str(uuid.uuid4()).upper() + "A"}])
def test_a_wrong_held_copy_does_not_use_up_the_code(in_database, fake, wrong):
    async def go(pool):
        sheet = fake.sheet()
        await refused(start_session(pool, fake.service(), *sheet, local_user=wrong), "refused", 422)
        await start_session(pool, fake.service(), *sheet)
    in_database(go)


# -- the rest of the order

def test_sign_out_waits_for_a_change_on_its_way(in_database, fake):
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        async with pool.acquire() as writer, pool.acquire() as conn:
            writing = writer.transaction()
            await writing.start()
            await lock_session(writer, token)
            leaving = asyncio.create_task(sessions.sign_out(conn, token))
            await waits_for_a_lock(pool, leaving)
            await writing.commit()
            await leaving
            await refused(authenticate(conn, token), "session_ended")
    in_database(go)


def test_the_database_objects_before_a_file_is_deleted(in_database, fake):
    """A deferred rule would speak at the COMMIT, when the files are gone already."""
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        await pool.execute("CREATE TABLE forgotten (user_id uuid REFERENCES users (id) DEFERRABLE INITIALLY DEFERRED)")
        await pool.execute("INSERT INTO forgotten VALUES ($1)", user)
        deleted = []

        async def delete_files(ids):
            deleted.append(ids)
        await refused(delete_account(pool, fake.service(), token, Files(delete_files)), "deletion_incomplete", 503)
        assert deleted == [] and await users(pool) == 1
    in_database(go)


def test_a_connection_that_dies_while_the_files_go(in_database, fake):
    """idle_in_transaction_session_timeout of the service's role."""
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


# -- the files of a deletion

def test_a_file_that_cannot_be_moved_leaves_every_file_and_row(in_database, fake, tmp_path):
    """The second of three fails: the first comes back. Before, it was deleted and its recipe pointed at nothing."""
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
    """The server committed and the answer was lost: the phone hears 503, and nothing is put back."""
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
