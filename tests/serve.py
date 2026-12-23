"""The real application with a fake Apple, and routes that only the tests of the app may have. Started by serve.sh.

There is no Apple here: {"appleSub": "anna"} stands for the three fields of its answer and is believed.
Without a token:
    POST /test/reset         the test user is new and empty; answers {"userId", "token", "epoch"}
    POST /test/write         {"inserts", "updates", "deletes"} of the test user, written by the server itself
    POST /test/new-epoch     as after a restore from a backup, with the session kept
    POST /test/link          {"source", "data"}: an imported account with these rows gets the Apple identity of `source`
    POST /test/old-sign-in   the last sign-in of the test user, or of {"userId"}, was 20 minutes ago
    POST /test/lock          {"seconds"}: somebody else holds the row of the test user
"""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import uuid

import asyncpg
import uvicorn

from accounts import create, link

os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"].rsplit("/", 1)[0] + "/served"
os.environ["RECIPE_IMAGE_DIR"] = tempfile.mkdtemp()
os.environ["BACKFILL_START_HOUR"] = os.environ["BACKFILL_END_HOUR"] = "0"  # no nightly job

from app import main, sessions, sync  # noqa: E402
from app.tables import OLDEST, empty_change  # noqa: E402
from fake_apple import TrustingApple  # noqa: E402
from simulator import restored  # noqa: E402

USER = uuid.UUID("00000000-0000-4000-8000-000000000001")
TOKEN = sessions.new_token(USER, "A" * 43)
SIGN_IN = {"/v1/session", "/v1/session/confirm"}

sync.LIMITS |= {"lock_timeout": "300ms", "role": "caloriest_api"}
main.server.apple = TrustingApple()
main.firestore_client.connect = lambda: None  # tests never reach the network
operator: asyncpg.Pool  # with all rights
locks = set()


async def keep_session(db):
    await db.execute("INSERT INTO sessions (user_id, token_hash) VALUES ($1, $2)", USER, sessions.token_hash(TOKEN))


async def test_account():
    return {"userId": str(USER), "token": TOKEN, "epoch": str(await operator.fetchval("SELECT epoch FROM server_state"))}


async def hold(seconds, taken):
    async with operator.acquire() as db, db.transaction():
        await db.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", USER)
        taken.set()
        await asyncio.sleep(seconds)


async def answer(path, body):
    asked = lambda: sync.parse(body or "{}", sync.MAX_COPY_BYTES)  # noqa: E731
    server = main.server
    match path:
        case "/test/reset":
            await asyncio.gather(*locks)
            async with operator.acquire() as db, db.transaction():
                await db.execute("DELETE FROM users WHERE id = $1", USER)
                await db.execute("DELETE FROM deleted_accounts WHERE user_id = $1", USER)
                await db.execute("INSERT INTO users (id, apple_sub, apple_linked_at) VALUES ($1, 'test', now())", USER)
                await keep_session(db)
            return 200, await test_account()
        case "/test/write":
            async with operator.acquire() as db, db.transaction():
                await db.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", USER)
                await server._apply(db, USER, asked())
                return 200, {"revision": await server.raise_revision(db, USER)}
        case "/test/new-epoch":
            async with operator.acquire() as db:
                await restored(db, server)
                await keep_session(db)
            return 200, await test_account()
        case "/test/link":
            wanted, target = asked(), uuid.uuid4()
            async with operator.acquire() as db:
                async with db.transaction():
                    await db.execute("INSERT INTO users (id, email, revision) VALUES ($1, 'test@example.com', 1)", target)
                    await server._apply(db, target, {**empty_change(), "inserts": wanted["data"]}, OLDEST)
                assert await link(db, uuid.UUID(wanted["source"]), target, lambda text, expected: True)
            return 200, {"userId": str(target)}
        case "/test/old-sign-in":
            await operator.execute("UPDATE sessions SET signed_in_at = now() - interval '20 minutes' WHERE user_id = $1",
                                   uuid.UUID(asked().get("userId", str(USER))))
            return 200, {}
        case "/test/lock":
            taken = asyncio.Event()
            task = asyncio.create_task(hold(float(asked()["seconds"]), taken))
            locks.add(task)
            task.add_done_callback(locks.discard)
            await taken.wait()
            return 200, {}
    return 404, {"code": "not_found"}


async def served(scope, receive, send):
    """The application, with /test/... in front of it and the fields of Apple filled in."""
    path = scope.get("path", "")
    if scope["type"] != "http" or path not in SIGN_IN and not path.startswith("/test/") or scope["method"] != "POST":
        return await main.app(scope, receive, send)
    body, more = b"", True
    while more:
        message = await receive()
        body, more = body + message.get("body", b""), message.get("more_body", False)
    if path in SIGN_IN:
        asked = json.loads(body)
        if "appleSub" in asked:
            asked |= {"identityToken": asked.pop("appleSub"), "code": "code", "nonce": "nonce"}
        body = json.dumps(asked).encode()
        headers = [(name, value) for name, value in scope["headers"] if name != b"content-length"]
        return await main.app({**scope, "headers": headers}, once(body, receive), send)
    try:
        status, said = await answer(path, body.decode())
    except sessions.Refused as refusal:
        status, said = refusal.status, refusal.body
    except asyncpg.PostgresError as error:
        status, said = 422, {"code": "refused", "reason": getattr(error, "constraint_name", None) or type(error).__name__}
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": json.dumps(said).encode()})


def once(body, receive):
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def read():
        return messages.pop() if messages else await receive()
    return read


async def run():
    global operator
    with contextlib.redirect_stdout(io.StringIO()):  # the runner prints every file
        url = await create("served")
    operator = await asyncpg.create_pool(url, min_size=1, max_size=8)
    web = uvicorn.Server(uvicorn.Config(served, host="0.0.0.0", port=9999, log_level="warning"))
    serving = asyncio.create_task(web.serve())
    while not web.started and not serving.done():
        await asyncio.sleep(0.05)
    _, account = await answer("/test/reset", "")
    print(json.dumps({"url": f"http://127.0.0.1:{os.environ['PORT']}", **account}), flush=True)
    await serving


if __name__ == "__main__":
    asyncio.run(run())
