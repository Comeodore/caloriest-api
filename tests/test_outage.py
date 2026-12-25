"""What the service answers while the database refuses, and while it hangs."""
import asyncio
import os
import time

import pytest

from app import main
from app.db import Database, DatabaseUnavailable

DSN = os.environ.get("TEST_DATABASE_URL")
LIMIT = 0.3
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SHARE = {"v": 1, "d": [{"n": "Борщ"}]}
ID = "a" * 22
ROUTES = [
    ("GET", "/v1/status", {}),
    ("GET", "/v1/image/zakaz:1", {}),
    ("POST", "/v1/recipe-share", {"json": SHARE}),
    ("GET", f"/v1/recipe-share/{ID}", {}),
    ("DELETE", "/v1/recipe-share", {}),
    ("POST", "/v1/recipe-image", {"content": JPEG}),
    ("GET", f"/v1/recipe-image/{ID}", {}),
    ("DELETE", f"/v1/recipe-image/{ID}", {}),
    ("DELETE", "/v1/recipe-image", {}),
    ("POST", f"/v1/recipe-image/{ID}/copy", {}),
]


class Link:
    """The connection to Postgres. While `answering` is not set it takes everything and passes on nothing."""

    def __init__(self):
        self.answering = asyncio.Event()
        self.answering.set()

    async def __aenter__(self):
        host, port = DSN.rsplit("@", 1)[1].split("/")[0].split(":")
        self._target = host, int(port)
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.db = Database(DSN.replace("@" + ":".join(map(str, self._target)), f"@127.0.0.1:{port}"), LIMIT)
        await self.db.connect()
        return self

    async def __aexit__(self, *failure):
        self.answering.set()
        await self.db.close()
        self._server.close()

    async def _serve(self, reader, writer):
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(*self._target)
            await asyncio.gather(self._pass(reader, upstream_writer), self._pass(upstream_reader, writer))
        except OSError:
            pass

    async def _pass(self, reader, writer):
        while data := await reader.read(65536):
            await self.answering.wait()
            writer.write(data)
        writer.close()


def unavailable(method):
    """Every route that takes a caller looks for the session first, and a session hears `code`."""
    return 503, {"error" if method == "GET" else "code": "unavailable"}


async def timed(call):
    """The result of the call and its seconds. A call that never ends is left behind: waiting for it would hang too."""
    started = time.monotonic()
    task = asyncio.ensure_future(call)
    await asyncio.wait([task], timeout=3)
    assert task.done(), "no answer in 3 seconds"
    return (task.exception() or task.result()), time.monotonic() - started


@pytest.mark.parametrize("method, path, body", ROUTES, ids=lambda value: value if isinstance(value, str) else "")
def test_a_database_that_refuses(api, db, signed_in, photo_folder, method, path, body):
    db.down = True
    answer = api.request(method, path, headers=signed_in("ann"), **body)

    assert (answer.status_code, answer.json()) == unavailable(method)
    assert list(photo_folder.glob("**/*.jpg*")) == []


def test_health(api, db):
    assert (api.get("/healthz").status_code, api.get("/healthz").json()) == (200, {"ok": True})

    db.down = True
    sick = api.get("/healthz", headers={})
    assert (sick.status_code, sick.json()) == (503, {"ok": False, "error": "unavailable"})


def test_a_database_error_that_is_no_outage_stays_an_error(api, db, monkeypatch):
    async def broken():
        raise ValueError("a bug")

    monkeypatch.setattr(db, "count", broken)
    assert api.get("/v1/status").status_code == 500
    assert api.get("/healthz").json() == {"ok": False, "error": "unavailable"}


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")
class TestHanging:
    def test_every_route_answers_in_time(self, api, signed_in, monkeypatch, photo_folder):
        async def scenario(client):
            async with Link() as link:
                monkeypatch.setattr(main, "db", link.db)
                assert (await client.get("/healthz")).json() == {"ok": True}
                link.answering.clear()
                answers = {}
                for method, path, body in [*ROUTES, ("GET", "/healthz", {})]:
                    answer, seconds = await timed(client.request(method, path, headers=signed_in("ann"), **body))
                    answers[method, path] = answer.status_code, answer.json(), seconds < LIMIT * 2
                link.answering.set()
                return answers, (await client.get("/healthz")).status_code

        answers, afterwards = api.run(scenario)
        assert answers.pop(("GET", "/healthz")) == (503, {"ok": False, "error": "unavailable"}, True)
        assert answers == {(method, path): (*unavailable(method), True) for method, path, _ in ROUTES}
        assert afterwards == 200
        assert list(photo_folder.glob("**/*.jpg*")) == []

    def test_more_calls_than_connections(self):
        async def scenario():
            async with Link() as link:
                link.answering.clear()
                results = await asyncio.gather(*(timed(link.db.get_product("x")) for _ in range(12)))
                link.answering.set()
                return results, await asyncio.gather(*(link.db.get_product("x") for _ in range(12)))

        results, afterwards = asyncio.run(scenario())
        assert all(isinstance(error, DatabaseUnavailable) and seconds < LIMIT * 2 for error, seconds in results)
        assert afterwards == [None] * 12

    def test_a_caller_that_gives_up_first_is_let_go(self):
        async def scenario():
            async with Link() as link:
                link.answering.clear()
                return await timed(asyncio.wait_for(link.db.get_product("x"), 0.05))

        error, seconds = asyncio.run(scenario())
        assert type(error) is TimeoutError
        assert seconds < LIMIT

    def test_the_log_says_what_is_wrong(self, api, limits, monkeypatch, caplog):
        async def scenario(client):
            async with Link() as link:
                monkeypatch.setattr(main, "db", link.db)
                monkeypatch.setattr(main.lookup, "db", link.db)
                link.answering.clear()
                for path in ("/healthz", "/v1/status", "/v1/ai?q=x"):
                    await client.get(path)

        limits(database=LIMIT / 2)
        api.run(scenario)
        reasons = [message.split(":")[-1].strip() for message in caplog.messages if "database" in message or "healthy" in message]
        assert reasons == ["TimeoutError"] * 4


@pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")
def test_a_database_that_went_away():
    async def scenario():
        async with Link() as link:
            link._server.close()
            await link.db._pool.expire_connections()
            return await timed(link.db.get_product("x"))

    assert isinstance(asyncio.run(scenario())[0], DatabaseUnavailable)
