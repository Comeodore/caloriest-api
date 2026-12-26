"""Accounts and sessions. Plain functions over asyncpg; every answer the phone can get is a Refused.

The one lock of the design: the row in `users`. Whoever signs in or out, writes, deletes the account or links it,
takes it first and looks at the session after that. All of it runs in READ COMMITTED.

The routes, which app/sync.py puts together with the sync:
    POST   /v1/session          start_session    {identityToken, code, nonce, localUser: {id} or null}
    POST   /v1/session/confirm  confirm_session  {identityToken, code, nonce}
    DELETE /v1/session          sign_out
    DELETE /v1/account          delete_account
"""
import hashlib
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable, NamedTuple, Optional

import asyncpg

from app.apple import Apple, AppleRefused, AppleUnavailable, Identity
from app.photos import Photos

logger = logging.getLogger(__name__)

# The database or a disk did not do it: nothing is known to be wrong with the request, so it may be repeated.
OUTAGE = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
RECENT_SIGN_IN = timedelta(minutes=10)
PREFIX = "cal_"
TOKEN = re.compile(r"cal_([0-9a-f]{32})_[A-Za-z0-9_-]{43}")
UUID_TEXT = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Refused(Exception):
    """Ends the transaction without a commit and answers the phone."""

    def __init__(self, status: int, code: str, **fields):
        super().__init__(status, code, fields)
        self.status = status
        self.code = code
        self.body = {"code": code, **fields}


@dataclass(frozen=True)
class Session:
    user_id: uuid.UUID
    revision: int
    lineage: dict = field(default_factory=dict, compare=False)

    @property
    def restored_from(self) -> dict:
        """The states this copy came back as, or nothing once anything was written in the current epoch."""
        return {epoch: revision for epoch, revision in self.lineage.items() if revision == self.revision}


class SignedIn(NamedTuple):
    user_id: uuid.UUID
    token: str
    local_copy: str     # "erase", "move" or "keep", see sign_in


# -- the token -------------------------------------------------------------------------------------------------------

def new_secret() -> str:
    return secrets.token_urlsafe(32)


def new_token(user_id: uuid.UUID, secret: str) -> str:
    """The id in it is a hint and proves nothing. It lets the server lock the right row first, and say why a
    session is over after the row is gone."""
    return f"{PREFIX}{user_id.hex}_{secret}"


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def claimed_user(token: str) -> uuid.UUID:
    match = TOKEN.fullmatch(token)
    if not match:
        raise Refused(401, "invalid_token")
    return uuid.UUID(match[1])


def own_token(authorization: Optional[str]) -> Optional[str]:
    """The token of the header when it is a session's. The first characters decide."""
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token.startswith(PREFIX) else None


# -- who is calling --------------------------------------------------------------------------------------------------

async def authenticate(conn, token: str) -> Session:
    """For reading. Whoever writes calls lock_session in the transaction of the write."""
    user_id = claimed_user(token)
    row = await conn.fetchrow(
        "SELECT u.revision, u.lineage FROM users u JOIN sessions s ON s.user_id = u.id"
        " WHERE u.id = $1 AND s.token_hash = $2", user_id, token_hash(token))
    if row is None:
        raise await _why(conn, user_id)
    return Session(user_id, row["revision"], json.loads(row["lineage"]))


async def lock_session(conn, token: str) -> Session:
    """For writing: the first statement of the transaction. Two statements on purpose. A single one that joins
    sessions and locks users reads the session as it was before it began to wait, and lets an ended one through."""
    if not conn.is_in_transaction():
        raise RuntimeError("lock_session needs a transaction")
    user_id = claimed_user(token)
    row = await conn.fetchrow(
        "SELECT revision, lineage, current_setting('transaction_isolation') AS isolation"
        " FROM users WHERE id = $1 FOR UPDATE", user_id)
    if row is None:
        raise await _why(conn, user_id)
    if row["isolation"] != "read committed":
        raise RuntimeError("lock_session needs READ COMMITTED: another level would read the old session")
    if not await conn.fetchval(
            "SELECT true FROM sessions WHERE user_id = $1 AND token_hash = $2", user_id, token_hash(token)):
        raise Refused(401, "session_ended")
    return Session(user_id, row["revision"], json.loads(row["lineage"]))


async def _why(conn, user_id: uuid.UUID) -> Refused:
    # A link removes the account of the first sign-in: that phone signs in again, nothing of the person was deleted.
    deleted = await conn.fetchval(
        """SELECT EXISTS (SELECT FROM deleted_accounts WHERE user_id = $1)
              AND NOT EXISTS (SELECT FROM account_links WHERE source_id = $1)""", user_id)
    # 410 and not 401: at a 401 the phone keeps its copy readable, at a 410 it erases it.
    return Refused(410, "account_deleted") if deleted else Refused(401, "session_ended")


# -- signing in and out ----------------------------------------------------------------------------------------------

async def _ask_apple(apple: Apple, identity_token: str, code: str, nonce: str) -> tuple[Identity, str]:
    try:
        return await apple.sign_in(identity_token, code, nonce)
    except AppleRefused:
        raise Refused(401, "apple_refused") from None
    except AppleUnavailable:
        raise Refused(503, "apple_unavailable") from None


async def start_session(pool, apple: Apple, identity_token: str, code: str, nonce: str, local_user: Any = None,
                        **makers) -> SignedIn:
    """No connection is held while Apple is asked."""
    _local_id(local_user)       # before the code is used up
    identity, refresh_token = await _ask_apple(apple, identity_token, code, nonce)
    async with pool.acquire() as conn:
        return await sign_in(conn, identity, refresh_token, local_user, **makers)


def _local_id(value: Any) -> Optional[uuid.UUID]:
    if value is None:
        return None
    if isinstance(value, dict) and isinstance(value.get("id"), str) and UUID_TEXT.fullmatch(value["id"]):
        return uuid.UUID(value["id"])
    raise Refused(422, "refused", reason="localUser")


async def sign_in(conn, identity: Identity, refresh_token: str, local_user: Any = None, *,
                  new_id: Callable[[], uuid.UUID] = uuid.uuid4,
                  new_secret: Callable[[], str] = new_secret) -> SignedIn:
    """Replaces the session of any other phone.

    local_user names the account whose copy this phone holds, sent only when that copy belongs to the same Apple user.
    It is a question and never opens or makes an account. When the answer is another account, local_copy says what the
    old copy is:
      "move"   the operator linked that account to this one: its copy is what the phone has not sent yet. The phone
               downloads this account and applies its queue on top.
      "erase"  that account was deleted.
      "keep"   this server has no explanation: the operator has to look.
    A phone never erases unsent changes by itself, whatever the answer is.
    """
    local_id = _local_id(local_user)
    async with conn.transaction(isolation="read_committed"):
        user_id = await _find_or_create(conn, identity, refresh_token, new_id)
        token = new_token(user_id, new_secret())
        await conn.execute(
            """INSERT INTO sessions (user_id, token_hash) VALUES ($1, $2)
               ON CONFLICT (user_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, signed_in_at = now()""",
            user_id, token_hash(token))
        local_copy = "erase"
        if local_id not in (None, user_id):
            local_copy = await conn.fetchval(
                """SELECT CASE WHEN EXISTS (SELECT FROM account_links
                                            WHERE source_id = $1 AND target_id = $2 AND unlinked_at IS NULL) THEN 'move'
                               WHEN EXISTS (SELECT FROM deleted_accounts WHERE user_id = $1) THEN 'erase'
                               ELSE 'keep' END""", local_id, user_id)
    return SignedIn(user_id, token, local_copy)


async def _find_or_create(conn, identity: Identity, refresh_token: str,
                          new_id: Callable[[], uuid.UUID]) -> uuid.UUID:
    """Only by `sub`. It loops because the row can move while it waits: another first sign-in of the same person,
    a deletion, or the operator's link, which gives the `sub` to another row."""
    for _ in range(5):
        found = await conn.fetchval(
            "UPDATE users SET apple_refresh_token = $2 WHERE apple_sub = $1 RETURNING id", identity.sub, refresh_token)
        if found:
            return found
        created = await conn.fetchval(
            """INSERT INTO users (id, apple_sub, apple_refresh_token, email, apple_linked_at)
               VALUES ($1, $2, $3, $4, now()) ON CONFLICT (apple_sub) DO NOTHING RETURNING id""",
            new_id(), identity.sub, refresh_token, identity.email)
        if created:
            return created
    raise RuntimeError("the account keeps moving")


async def confirm_session(pool, apple: Apple, token: str, identity_token: str, code: str, nonce: str) -> None:
    """The same person is at the phone now. It creates no account and keeps the token."""
    async with pool.acquire() as conn:
        await authenticate(conn, token)
    identity, refresh_token = await _ask_apple(apple, identity_token, code, nonce)
    async with pool.acquire() as conn, conn.transaction(isolation="read_committed"):
        session = await lock_session(conn, token)
        updated = await conn.fetchval(
            "UPDATE users SET apple_refresh_token = $3 WHERE id = $1 AND apple_sub = $2 RETURNING id",
            session.user_id, identity.sub, refresh_token)
        if updated is None:
            raise Refused(409, "different_apple_account")
        await conn.execute("UPDATE sessions SET signed_in_at = now() WHERE user_id = $1", session.user_id)


async def sign_out(conn, token: str) -> None:
    """Safe to repeat. By hash, so a replaced phone cannot end the session of the new one. It waits for a change of
    this phone that is on its way, and a later one is refused."""
    user_id = claimed_user(token)
    async with conn.transaction(isolation="read_committed"):
        await conn.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", user_id)
        await conn.execute("DELETE FROM sessions WHERE user_id = $1 AND token_hash = $2", user_id, token_hash(token))


# -- deleting the account --------------------------------------------------------------------------------------------

async def _nobody_else(conn, user_id: uuid.UUID) -> None:
    pass


async def delete_account(pool, apple: Apple, token: str, photos: Photos, lock_first: Callable = _nobody_else) -> dict:
    """The files aside, the COMMIT, the files, then Apple. `lock_first` takes the locks of every account that is written
    (app/following.py), before that of the caller alone.

    Before the COMMIT everything can still be refused, and is undone: 503 deletion_incomplete, a repeat is safe. After it
    nothing is: a file that the disk keeps is deleted by the next sweep, and Apple comes last because it may take long and
    the deletion must not depend on it. A repeat after a lost answer hears 410 account_deleted, as on every route, and the
    phone takes it as done.
    """
    user_id, photo_ids = None, []
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="read_committed"):
                await lock_first(conn, claimed_user(token))
                session = await lock_session(conn, token)
                if not await conn.fetchval("SELECT signed_in_at > now() - $2::interval FROM sessions WHERE user_id = $1",
                                           session.user_id, RECENT_SIGN_IN):
                    raise Refused(401, "reauth_required")
                refresh_token = await conn.fetchval(
                    "SELECT apple_refresh_token FROM users WHERE id = $1", session.user_id)
                photo_ids = [row["id"] for row in await conn.fetch(
                    "SELECT id FROM erase_account($1) AS id", session.user_id)]
                await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")     # what the COMMIT could still refuse
                user_id = session.user_id
                await photos.set_aside(photo_ids)
    except OUTAGE as error:
        if user_id:
            await _undo_deletion(pool, user_id, photo_ids, photos)
        raise Refused(503, "deletion_incomplete") from error
    await photos.remove(photo_ids)
    return {"deleted": True, "appleRevoked": bool(refresh_token) and await apple.revoke(refresh_token)}


async def _undo_deletion(pool, user_id, photo_ids, photos: Photos) -> None:
    """A connection that dies during the COMMIT does not say whether it happened, so the database is asked. While it
    does not answer, the files stay aside, and the next sweep settles them."""
    try:
        async with pool.acquire() as conn:
            if await conn.fetchval("SELECT EXISTS (SELECT FROM users WHERE id = $1)", user_id):
                await photos.put_back(photo_ids)
    except OUTAGE as error:
        logger.error(f"photo files left for the next sweep: {type(error).__name__}")
