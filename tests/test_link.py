import asyncio
import uuid

import asyncpg
import pytest

from accounts import Files, add_food, add_imported, database, delete_account, start_session, waits_for_a_lock
from app.sessions import authenticate, lock_session
from test_sessions import refused

import link as command  # ops/firebase-exit, which accounts.py put on the path
from link import LinkRefused, account_code, choose_source, link, unlink


def yes(text, answer):
    return True


def no(text, answer):
    return False


async def sign_in(pool, fake, sub, **claims):
    return await start_session(pool, fake.service(), *fake.sheet(sub, **claims))


async def entries(pool, user):
    return await pool.fetchval("SELECT count(*) FROM diary_entries WHERE user_id = $1", user)


async def link_refused(pool, source, target, reason, confirm=no):
    before = await pool.fetch("SELECT u::text FROM users u ORDER BY id")
    async with pool.acquire() as conn:
        with pytest.raises(LinkRefused, match=reason):
            await link(conn, source, target, confirm)
    assert await pool.fetch("SELECT u::text FROM users u ORDER BY id") == before


def test_both_accounts_one_after_the_other(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            olds = [await add_imported(conn, "first@example.com", 3), await add_imported(conn, "second@example.com", 5)]
        for sub, old, count in (("person-1", olds[0], 3), ("person-2", olds[1], 5)):
            temporary, token = await sign_in(pool, fake, sub)
            shown = []
            async with pool.acquire() as conn:
                assert await choose_source(conn, None) == temporary
                assert await link(conn, temporary, old, lambda text, answer: shown.append((text, answer)) or True)
                await refused(authenticate(conn, token), "session_ended")     # not "account_deleted"
                user, new_token = await sign_in(pool, fake, sub)
                assert user == old and await entries(pool, user) == count
                await authenticate(conn, new_token)
            text, answer = shown[0]
            assert answer in ("first@example.com", "second@example.com")
            assert account_code(temporary) in text and f"diary_entries {count}" in text and "2026-12-01" in text
        assert await pool.fetchval("SELECT count(*) FROM users") == 2
        assert await pool.fetchval("SELECT count(*) FROM account_links") == 2
    in_database(go)


def test_the_refresh_token_moves_with_the_identity(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_imported(conn, "old@example.com")
        temporary, _ = await sign_in(pool, fake, "person-1", email="relay@example.com")
        stored = await pool.fetchrow("SELECT apple_sub, apple_refresh_token FROM users WHERE id = $1", temporary)
        async with pool.acquire() as conn:
            await link(conn, temporary, old, yes)
        row = await pool.fetchrow("SELECT * FROM users WHERE id = $1", old)
        assert (row["apple_sub"], row["apple_refresh_token"]) == tuple(stored)
        assert row["email"] == "old@example.com" and row["revision"] == 1
    in_database(go)


def test_refusals(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old, other = await add_imported(conn), await add_imported(conn, "other@example.com")
            empty = uuid.uuid4()
            await conn.execute("INSERT INTO users (id) VALUES ($1)", empty)
            await conn.execute("INSERT INTO imported_accounts VALUES ($1, 'firebase-empty', 0)", empty)
        fresh, _ = await sign_in(pool, fake, "person-1")
        used, _ = await sign_in(pool, fake, "person-2")
        await add_food(pool, used)
        cleared, _ = await sign_in(pool, fake, "person-3")
        await pool.execute("UPDATE users SET revision = 2 WHERE id = $1", cleared)
        aged, _ = await sign_in(pool, fake, "person-4")
        await pool.execute("UPDATE users SET created_at = now() - interval '25 hours' WHERE id = $1", aged)
        await link_refused(pool, fresh, fresh, "same account")
        await link_refused(pool, fresh, uuid.uuid4(), "target does not exist")
        await link_refused(pool, uuid.uuid4(), old, "source does not exist")
        await link_refused(pool, fresh, used, "already has an Apple identity")
        await link_refused(pool, fresh, empty, "holds no data")
        await link_refused(pool, other, old, "it is an imported account")
        await link_refused(pool, used, old, "holds data")
        await link_refused(pool, cleared, old, "was used")
        await link_refused(pool, aged, old, "24 hours")
        async with pool.acquire() as conn:
            assert await link(conn, fresh, old, no) is False
            assert await conn.fetchval("SELECT count(*) FROM account_links") == 0
            assert await link(conn, fresh, old, yes)
        again, _ = await sign_in(pool, fake, "person-5")
        await link_refused(pool, again, old, "already has an Apple identity")
    in_database(go)


def test_any_data_of_the_source_counts(in_database, fake):
    """Also a photo or a share, which no change of the diary would show, and tables that do not exist yet."""
    async def go(pool):
        await pool.execute("CREATE TABLE later (owner uuid REFERENCES users (id) ON DELETE CASCADE)")
        async with pool.acquire() as conn:
            old = await add_imported(conn)
        for number, insert in enumerate((
                "INSERT INTO recipe_images (id, size_bytes, user_id) VALUES ('p', 1, $1)",
                "INSERT INTO recipe_shares (token, v, payload, expires_at, user_id) VALUES ('t', 1, '{}', now(), $1)",
                "INSERT INTO weights (user_id, day, kg) VALUES ($1, '2026-12-23', 70)",
                "INSERT INTO later (owner) VALUES ($1)")):
            source, _ = await sign_in(pool, fake, f"person-{number}")
            await pool.execute(insert, source)
            await link_refused(pool, source, old, "holds data")
    in_database(go)


def test_two_fresh_accounts_at_once(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_imported(conn)
            with pytest.raises(LinkRefused, match="0 fresh"):
                await choose_source(conn, None)
            first, _ = await sign_in(pool, fake, "person-1")
            second, _ = await sign_in(pool, fake, "person-2")
            with pytest.raises(LinkRefused, match="2 fresh"):
                await choose_source(conn, None)
            assert await choose_source(conn, account_code(second).lower()) == second
            assert await choose_source(conn, str(first)) == first
            with pytest.raises(LinkRefused, match="0 fresh"):
                await choose_source(conn, "0000-0000")
            shown = []
            await link(conn, second, old, lambda text, answer: shown.append(text))
            assert "CAREFUL: 1 more fresh account(s)" in shown[0] and account_code(first) in shown[0]
    in_database(go)


def test_a_wrong_link_and_its_repair(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            first, second = await add_imported(conn, "first@example.com", 3), await add_imported(conn, "second@example.com", 5)
            temporary, _ = await sign_in(pool, fake, "person-2")
            await link(conn, temporary, first, yes)                # it is the second person: wrong
            user, token = await sign_in(pool, fake, "person-2")
            assert user == first
            assert await unlink(conn, first, no) is False
            assert await unlink(conn, first, yes)
            await refused(authenticate(conn, token), "session_ended")
            assert await entries(pool, first) == 3
            again, _ = await sign_in(pool, fake, "person-2")       # a new empty account, and the right link
            assert again not in (first, second, temporary)
            await link(conn, again, second, yes)
            assert (await sign_in(pool, fake, "person-2"))[0] == second
            owner, _ = await sign_in(pool, fake, "person-1")
            await link(conn, owner, first, yes)
            assert (await sign_in(pool, fake, "person-1"))[0] == first
            rows = await conn.fetch("SELECT target_id, unlinked_at IS NULL AS open FROM account_links ORDER BY linked_at")
            assert [tuple(row) for row in rows] == [(first, False), (second, True), (first, True)]
    in_database(go)


def test_unlink_does_not_hide_what_the_wrong_person_wrote(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_imported(conn)
            temporary, _ = await sign_in(pool, fake, "wrong-person")
            await link(conn, temporary, old, yes)
            _, token = await sign_in(pool, fake, "wrong-person")
            async with conn.transaction():
                await lock_session(conn, token)
                await add_food(conn, old)
                await conn.execute("UPDATE users SET revision = revision + 1 WHERE id = $1", old)
            with pytest.raises(LinkRefused, match="1 change"):
                await unlink(conn, old, yes)
            assert await unlink(conn, old, yes, accept_changes=True)
    in_database(go)


def test_unlink_only_what_was_linked_here(in_database, fake):
    """An account made in the app has no other way in: without its Apple identity it is lost."""
    async def go(pool):
        own, _ = await sign_in(pool, fake, "person-1")
        async with pool.acquire() as conn:
            for user in (own, await add_imported(conn), uuid.uuid4()):
                with pytest.raises(LinkRefused, match="not linked by this command"):
                    await unlink(conn, user, yes)
    in_database(go)


# -- the phone does something at the same moment

def test_link_while_the_phone_is_writing(in_database, fake):
    """The onboarding is committed while the operator reads the question. The link waits, looks again, refuses."""
    async def go(pool):
        async with pool.acquire() as conn, pool.acquire() as phone:
            old = await add_imported(conn)
            temporary, token = await sign_in(pool, fake, "person-1")
            writing = phone.transaction()
            await writing.start()
            await lock_session(phone, token)
            await add_food(phone, temporary)
            linking = asyncio.create_task(link(conn, temporary, old, yes))
            await waits_for_a_lock(pool, linking)
            await writing.commit()
            with pytest.raises(LinkRefused, match="holds data"):
                await linking
            await authenticate(phone, token)
            assert await phone.fetchval("SELECT count(*) FROM account_links") == 0
    in_database(go)


async def during_the_link(pool, fake, call):
    """Starts `call(token)` when the link has done its work and has not committed yet."""
    async with pool.acquire() as conn:
        old = await add_imported(conn)
        temporary, token = await sign_in(pool, fake, "person-1")
        outer = conn.transaction()
        await outer.start()
        await link(conn, temporary, old, yes)
        waiting = asyncio.create_task(call(token))
        await waits_for_a_lock(pool, waiting)
        await outer.commit()
    return old, waiting


def test_a_write_of_the_phone_that_waits_for_the_link(in_database, fake):
    async def go(pool):
        async def write(token):
            async with pool.acquire() as conn, conn.transaction():
                session = await lock_session(conn, token)
                await add_food(conn, session.user_id)
        _, waiting = await during_the_link(pool, fake, write)
        await refused(waiting, "session_ended")
        assert await pool.fetchval("SELECT count(*) FROM foods") == 1       # the imported one
    in_database(go)


def test_a_sign_in_that_waits_for_the_link_gets_the_imported_account(in_database, fake):
    async def go(pool):
        old, waiting = await during_the_link(pool, fake, lambda token: sign_in(pool, fake, "person-1"))
        user, _ = await waiting
        assert user == old and await pool.fetchval("SELECT count(*) FROM users") == 1
    in_database(go)


def test_a_deletion_that_waits_for_the_link_deletes_nothing(in_database, fake):
    async def go(pool):
        old, waiting = await during_the_link(
            pool, fake, lambda token: delete_account(pool, fake.service(), token))
        await refused(waiting, "session_ended")
        assert await entries(pool, old) == 3 and fake.revoked == []
    in_database(go)


def test_the_link_does_not_wait_for_ever(in_database, fake, monkeypatch):
    monkeypatch.setattr(command, "LOCK_TIMEOUT", "100ms")

    async def go(pool):
        async with pool.acquire() as conn, pool.acquire() as phone:
            old = await add_imported(conn)
            temporary, token = await sign_in(pool, fake, "person-1")
            async with phone.transaction():
                await lock_session(phone, token)
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await link(conn, temporary, old, yes)
            assert await link(conn, temporary, old, yes)
    in_database(go)


def test_two_operators_at_once(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn, pool.acquire() as another:
            old = await add_imported(conn)
            first, _ = await sign_in(pool, fake, "person-1")
            second, _ = await sign_in(pool, fake, "person-2")
            results = await asyncio.gather(link(conn, first, old, yes), link(another, second, old, yes),
                                           return_exceptions=True)
        assert sorted(str(type(result).__name__) for result in results) == ["LinkRefused", "bool"]
    in_database(go)


def test_a_linked_account_can_be_deleted_and_says_so(in_database, fake):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_imported(conn)
            temporary, first_token = await sign_in(pool, fake, "person-1")
            await link(conn, temporary, old, yes)
            _, token = await sign_in(pool, fake, "person-1")
            # Uploaded by the old build after the import: it carries the Firebase uid and no user_id.
            await conn.execute("INSERT INTO recipe_images (id, size_bytes, owner_uid) VALUES ('late-photo', 1, $1)",
                               f"firebase-{old}")
            files = []

            async def delete_files(ids):
                files.extend(ids)
            await delete_account(pool, fake.service(), token, Files(delete_files))
            assert files == ["late-photo"] and await conn.fetchval("SELECT count(*) FROM recipe_images") == 0
            await refused(authenticate(conn, token), "account_deleted", 410)
            await refused(authenticate(conn, first_token), "session_ended")
    in_database(go)


def test_the_command_line(in_database, fake, monkeypatch, capsys):
    async def go(pool):
        async with pool.acquire() as conn:
            old = await add_imported(conn, "old@example.com")
            await sign_in(pool, fake, "person-1")
            address = await conn.fetchval("SELECT current_database()")
        monkeypatch.setenv("DATABASE_URL", database(address))

        async def run(typed, *argv):
            monkeypatch.setattr("builtins.input", lambda question: typed)
            return await command.main(command.arguments(list(argv)))
        linked = "SELECT apple_sub FROM users WHERE id = $1"
        assert await run("", "list") == 0
        assert await run("yes", "link", "--target", str(old)) == 1
        assert await run("old@example.com", "link", "--target", str(old)) == 0
        assert await pool.fetchval(linked, old) == "person-1"
        assert await run("", "link", "--target", str(old)) == 1
        assert await run("old@example.com", "unlink", "--target", str(old)) == 0
        assert await pool.fetchval(linked, old) is None
        out = capsys.readouterr()
        assert "imported" in out.out and "Nothing was changed." in out.out and "Refused: 0 fresh" in out.err
    in_database(go)
