"""Accounts on a real Postgres, for the tests of the sign-in, the link and the sync. TEST_DATABASE_URL is a superuser."""
import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest

from app import migrate, sessions
from fake_apple import FakeApple

SERVER = os.environ.get("TEST_DATABASE_URL")
OPS = Path(__file__).resolve().parent.parent / "ops/firebase-exit"
sys.path.append(str(OPS))
from finish_restore import finish_restore  # noqa: E402, F401
from link import link, unlink  # noqa: E402, F401

SERVICE, MIGRATOR = "caloriest_api", "caloriest_migrator"


def database(name: str, server: str = "") -> str:
    return (server or SERVER).rsplit("/", 1)[0] + "/" + name


def run_psql(url: str, file: Path) -> None:
    parts = urlsplit(url)
    subprocess.run(["psql", "-Xq", "-f", file], check=True, stdout=subprocess.DEVNULL, env={
        **os.environ, "PGHOST": parts.hostname, "PGPORT": str(parts.port or 5432), "PGUSER": unquote(parts.username),
        "PGPASSWORD": unquote(parts.password or ""), "PGDATABASE": parts.path[1:]})


async def on_the_server(sql: str, server: str = "") -> None:
    admin = await asyncpg.connect(server or SERVER)
    try:
        await admin.execute(sql)
    finally:
        await admin.close()


async def create(name: str, server: str = "") -> str:
    """As production will be: made by the migrations, with the two roles."""
    await drop(name, server)
    await on_the_server(f"CREATE DATABASE {name}", server)
    url = database(name, server)
    run_psql(url, OPS / "roles.sql")
    await migrate.run("up", f"{url}?role={MIGRATOR}")
    return url


async def clone(name: str, template: str) -> str:
    await on_the_server(f"CREATE DATABASE {name} TEMPLATE {template}")
    return database(name)


async def drop(name: str, server: str = "") -> None:
    """The databases of the tests are in memory: each goes when its test is done."""
    await on_the_server(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)", server)


async def service_pool(url: str, **options) -> asyncpg.Pool:
    """Connections with the rights of the service."""
    return await asyncpg.create_pool(url, server_settings={"role": SERVICE}, **options)


@pytest.fixture(scope="session")
def template():
    if not SERVER:
        pytest.skip("TEST_DATABASE_URL is not set")
    name = f"template_{uuid.uuid4().hex}"
    asyncio.run(create(name))
    yield name
    asyncio.run(drop(name))


@pytest.fixture
def in_database(template):
    """Runs an async test function with a pool, which has all rights, on a database of its own."""

    def run(test):
        async def go():
            name = f"test_{uuid.uuid4().hex}"
            url = await clone(name, template)
            try:
                async with asyncpg.create_pool(url, min_size=1, max_size=6) as pool:
                    await asyncio.wait_for(test(pool), 60)
            finally:
                await drop(name)

        asyncio.run(go())

    return run


@pytest.fixture
def fake():
    return FakeApple()


class Files:
    """Photos of which a test decides what the first step does."""

    def __init__(self, set_aside=None):
        self.calls = []
        self._set_aside = set_aside

    async def set_aside(self, ids):
        self.calls.append(("aside", ids))
        if self._set_aside:
            await self._set_aside(ids)

    async def put_back(self, ids):
        self.calls.append(("back", ids))

    async def remove(self, ids):
        self.calls.append(("remove", ids))


async def start_session(pool, apple, *sheet, **more):
    """(user id, token), which is all that most tests ask for."""
    return (await sessions.start_session(pool, apple, *sheet, **more))[:2]


async def delete_account(pool, apple, token, files=None):
    return await sessions.delete_account(pool, apple, token, files or Files())


async def add_food(conn, user_id) -> uuid.UUID:
    food = uuid.uuid4()
    await conn.execute(
        "INSERT INTO foods (user_id, id, in_library, name, kcal_per_100, created_at) "
        "VALUES ($1, $2, true, 'Bread', 250, now())", user_id, food)
    return food


async def add_imported(conn, email="old@example.com", entries=3) -> uuid.UUID:
    """An account as the import leaves it: data, a revision, no Apple identity."""
    user = uuid.uuid4()
    await conn.execute("INSERT INTO users (id, email, revision) VALUES ($1, $2, 1)", user, email)
    await conn.execute("INSERT INTO imported_accounts (user_id, firebase_uid, revision) VALUES ($1, $2, 1)",
                       user, f"firebase-{user}")
    food = await add_food(conn, user)
    for day in range(entries):
        await conn.execute(
            "INSERT INTO diary_entries (user_id, id, day, meal, food_id, grams, kcal, created_at) "
            "VALUES ($1, $2, DATE '2026-12-01' + $3::int, 'lunch', $4, 100, 250, now())",
            user, uuid.uuid4(), day, food)
    return user


async def waits_for_a_lock(pool, task: asyncio.Task) -> None:
    """Returns when a connection of this database waits for a lock, so a race is made and not hoped for."""
    for _ in range(500):
        if await pool.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND wait_event_type = 'Lock'"):
            return
        assert not task.done(), f"it did not wait: {task}"
        await asyncio.sleep(0.01)
    raise AssertionError("nobody waits")
