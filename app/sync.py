"""The server side of the sync protocol: plain functions over asyncpg. The routes are in app/main.py.

Every function answers (status, body). tests/phone.py is the other side, the reference for the app. Who is calling, signing
in and out and deleting the account are in app/sessions.py; here they only get their place in the protocol.

A change:  {"id", "epoch", "baseRevision", "inserts": {table: [row]}, "updates": {table: [part of a row]},
            "deletes": {table: [key]}}, with the names of tables.py. An insert has every field, an update has the key and
            what changed (null clears, an absent field stays), a recipe has its whole ingredient list. The three
            sections and the tables in them may be left out. Any name that is not one of these is refused.
A whole copy, POST /v1/data:  {"epoch", "lineage", "data": {table: [row]}} with every table of the app's contract, also the
            empty ones. Tables that came later are left as they are.
`contract` is the number in the header X-Caloriest-Contract, the version of tables.py that the app was built for.
The order of the checks is part of the protocol: contract, session, epoch, change id, base revision, content.

    200 {"revision"}                 applied now, or earlier: a repeat hears the revision it was applied at
    204                              (download) nothing newer than knownRevision
    401 session_ended, invalid_token the phone keeps its copy and its queue, and asks to sign in
    409 stale                        the phone downloads and applies its queue on top
    409 epoch_changed                the server was restored: the phone gives its copy back if it is ahead, or downloads
    409 replace_not_allowed          somebody wrote after the restore, or this copy is not ahead: download
    409 server_behind                never while a restore is made with restore.sh: the phone stops and keeps everything
    410 account_deleted              the phone erases its copy
    413, 422 refused {"reason"}      the content is wrong: the phone undoes this change and tells the user. A refused
                                     whole copy stops the sync: the phone keeps everything and says so
    426 app_too_old                  the phone keeps everything, stops, and asks for the update of the app
    503 unavailable, 5xx, no answer  nothing is wrong with the request: the phone tries it again later

    Shared recipes (app/following.py):  422 refused, received_recipe or received_product: a change of a recipe that follows
                  somebody else's. 404 not_found: a link that is old, or whose recipes are gone. 409 too_many_readers
    Signing in:   200 {"userId", "token", "localCopy"}; 401 apple_refused, 503 apple_unavailable, 422 refused
    Confirming:   200; 409 different_apple_account
    Deleting the account:   200 {"deleted", "appleRevoked"}; 401 reauth_required (confirm first, then repeat);
                  503 deletion_incomplete (nothing was committed, repeat it); 410 on a repeat is "done"
"""
import functools
import itertools
import json
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import asyncpg

from app import sessions
from app.following import (MAX_READERS, RECEIVED, Again, Contents, Following, Line, add_line, contents, follow, lines_of, lock,
                           lock_with_readers)
from app.sessions import UUID_TEXT, Refused
from app.tables import (ADDED_TABLES, COLUMNS, CONTRACT, DELETE_ORDER, GROUPS, INSERT_ORDER, KEY, OLDEST, REPLACED_BY_INSERT, as_known,
                        in_postgres, known_fields, known_tables, upgraded)

MAX_CHANGE_BYTES = 2_000_000
MAX_CHANGE_ROWS = 5_000
MAX_COPY_BYTES = 50_000_000
MAX_TEXT = 60_000  # like the longest text of the schema
MAX_INVITE_BYTES = 10_000
MAX_INVITED = 15  # recipes in one link
INVITED_FOR = timedelta(days=30)
INVITE_TO = "INSERT INTO recipe_invite_items (token, author_id, author_recipe_id, position) VALUES ($1, $2, $3, $4)"

NOTHING = Contents(None, [], {})
# A write of these reaches the people who follow a recipe of the account: its rows, its products, the name of its author.
PASSED_ON = {"foods", "recipes", "profiles"}

# Set once, when the row is made.
IMMUTABLE = {"createdAt"}

DATE_TEXT = re.compile(r"\d{4}-\d\d-\d\d")
TIME_TEXT = re.compile(r"\d{4}-\d\d-\d\dT([01]\d|2[0-3]):[0-5]\d:[0-5]\d\.\d{3}Z")  # Python takes 24:00 as the next day
PHOTO_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def refused(reason):
    return Refused(422, "refused", reason=reason)


def require(condition):
    if not condition:
        raise ValueError


def check_contract(contract):
    if contract < OLDEST:
        raise Refused(426, "app_too_old", oldest=OLDEST)
    if contract > CONTRACT:
        raise Refused(503, "unavailable")   # an older server for a moment, after a rollback


def parse(text, limit):
    def no_constant(name):
        raise ValueError(name)  # NaN and Infinity are not JSON

    if len(text) > limit:
        raise refused("too_large")
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=no_constant)
    except (ValueError, RecursionError, ArithmeticError):  # ArithmeticError: an exponent beyond Decimal
        raise refused("not_json")


# A lock that somebody holds too long, a statement over the limit, a deadlock, no connection.
TEMPORARY = (asyncpg.LockNotAvailableError, asyncpg.OperatorInterventionError, asyncpg.TransactionRollbackError,
             asyncpg.PostgresConnectionError, asyncpg.InsufficientResourcesError, asyncpg.InterfaceError, OSError)


def answered(method):
    """Every way out of a request is an answer. Only a mistake of this code is left as an exception, a 500."""
    @functools.wraps(method)
    async def call(*args, **kwargs):
        try:
            for _ in range(3):
                try:
                    return await method(*args, **kwargs)
                except Again:
                    continue
            return 503, {"code": "unavailable"}
        except Refused as answer:
            return answer.status, answer.body
        except (asyncpg.IntegrityConstraintViolationError, asyncpg.DataError) as error:
            return 422, {"code": "refused", "reason": getattr(error, "constraint_name", None) or "invalid_value"}
        except asyncpg.ProgramLimitExceededError:   # a text too long for an index: it will never fit
            return 422, {"code": "refused", "reason": "too_large"}
        except TEMPORARY:
            return 503, {"code": "unavailable"}
    return call


# The same limits that ops/roles.sql gives to the role of the service, also before that file ran.
LIMITS = {"statement_timeout": "5s", "lock_timeout": "2s", "idle_in_transaction_session_timeout": "10s"}


async def connect(dsn):
    """Connections of its own: a change holds one for longer than the 2 seconds of app/db.py. The role has 20, and a deploy
    runs two containers."""
    return await asyncpg.create_pool(dsn, min_size=1, max_size=5, timeout=5, command_timeout=65, server_settings=LIMITS)


class Server:
    """`pool` comes from `connect`, and is there once the service has started. `apple` is an Apple or a stand-in."""

    def __init__(self, pool, apple, photos, new_id=uuid.uuid4, new_secret=sessions.new_secret):
        self.pool, self.apple, self.photos = pool, apple, photos
        self.new_id, self.new_secret = new_id, new_secret
        # Called with the id of the user once a change or a copy that wrote a product or a recipe is committed.
        # app/backfill.py listens and chooses their emoji later. `fill` never calls it: what the service writes by
        # itself starts nothing.
        self.food_changed = lambda user_id: None

    async def every_night(self):
        async with self.pool.acquire() as db:
            await db.execute("DELETE FROM applied_changes WHERE applied_at < now() - interval '90 days'")
            await db.execute("DELETE FROM recipe_invites WHERE expires_at < now()")
            authors = [row["author_id"] for row in await db.fetch("SELECT DISTINCT author_id FROM followed_recipes ORDER BY 1")]
        for author_id in authors:
            await self.catch_up_with(author_id)

    @answered
    async def catch_up_with(self, author_id):
        """What did not reach the people who follow: an older image ran for a while, or a write of their rows failed."""
        async with self.pool.acquire() as db, db.transaction():
            await lock_with_readers(db, author_id)
            shared = await Following.look(db, self.photos, author_id)
            await shared.pass_on()
        await self.photos.remove(shared.lost_files)
        return 200, {}

    # -- the three requests of the sync ------------------------------------------------------------------------------

    @answered
    async def change(self, token, text, contract=CONTRACT):
        """POST /v1/changes. One change is one action of the user and one transaction."""
        check_contract(contract)
        change = parse(text, MAX_CHANGE_BYTES)
        change_id, epoch, base = self._envelope(change)
        async with self.pool.acquire() as db, db.transaction():
            if passes_on := _names(change) & PASSED_ON:
                await lock_with_readers(db, sessions.claimed_user(token))
            user, _ = await self._lock(db, token, epoch)
            # Before anything that can refuse: a change that was applied stays applied, whatever the rules are now.
            applied = await db.fetchval(
                "SELECT revision FROM applied_changes WHERE user_id = $1 AND change_id = $2", user.user_id, change_id)
            if applied is not None:
                return 200, {"revision": applied}
            if base > user.revision:
                raise Refused(409, "server_behind")
            if base < user.revision:
                raise Refused(409, "stale", revision=user.revision)
            shared = await Following.look(db, self.photos, user.user_id)
            await self._apply(db, user.user_id, change, contract)
            await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
            await db.execute("SET CONSTRAINTS ALL DEFERRED")
            more = await shared.check_received()
            if user.restored_from:
                await shared.catch_up()
                more = True     # also a line that ended while the account could not be told
            if passes_on:
                await shared.pass_on()
            await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
            # Two steps when the phone does not know all that was written: it downloads, as after a change of somebody else.
            revision = await self.raise_revision(db, user.user_id, 2 if more else 1)
            await db.execute("INSERT INTO applied_changes (user_id, change_id, revision) VALUES ($1, $2, $3)",
                             user.user_id, change_id, revision)
        await self.photos.remove(shared.lost_files)
        if _has_food(change.get("inserts", {}), change.get("updates", {})):
            self.food_changed(user.user_id)
        return 200, {"revision": revision}

    @answered
    async def data(self, token, epoch=None, known_revision=None, contract=CONTRACT):
        """GET /v1/data. Everything of the user in one consistent read, or 204 when the phone has it already."""
        check_contract(contract)
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            user = await sessions.authenticate(db, token)
            current = await self._check_epoch(db, user, epoch, only_if_given=True)
            if known_revision is not None and known_revision > user.revision:
                raise Refused(409, "server_behind")
            if known_revision == user.revision:
                return 204, {}
            return 200, await self._dataset(db, user, current, contract)

    @answered
    async def replace(self, token, text, contract=CONTRACT):
        """POST /v1/data. After a restore from a backup: a phone that has newer data gives back its whole copy."""
        check_contract(contract)
        copy = parse(text, MAX_COPY_BYTES)
        if not isinstance(copy, dict) or set(copy) != {"epoch", "lineage", "data"}:
            raise refused("envelope")
        lineage, data = copy["lineage"], self._section(copy, "data", contract)
        if set(data) != set(known_tables(contract)):
            raise refused("data")   # a table that is not named would be emptied
        if not isinstance(lineage, dict) or not lineage or not all(
                type(r) is int and 0 <= r < 2 ** 53 and UUID_TEXT.fullmatch(e) for e, r in lineage.items()):
            raise refused("lineage")
        # Seconds of work for a large copy, so before the user is locked. What is wrong is said in its turn.
        rows, wrong = {}, None
        try:
            rows = self._rows(data, contract)
        except Refused as answer:
            wrong = answer
        async with self.pool.acquire() as db, db.transaction():
            await lock_with_readers(db, sessions.claimed_user(token))
            user, current = await self._lock(db, token, copy["epoch"])
            # Revision 0 is the empty account: every copy grew out of it.
            holds_it = any(revision == 0 or lineage.get(epoch, -1) >= revision
                           for epoch, revision in user.restored_from.items())
            if not holds_it or max(lineage.values()) <= user.revision:
                raise Refused(409, "replace_not_allowed")
            if wrong:
                raise wrong
            # The references of 50 MB are checked in one statement: over a second here, so more than the usual 5 may
            # be needed on a slow machine.
            await db.execute("SET LOCAL statement_timeout = '60s'")
            shared = await Following.look(db, self.photos, user.user_id)
            invited = await db.fetch(
                "SELECT token, author_id, author_recipe_id, position FROM recipe_invite_items WHERE author_id = $1", user.user_id)
            for table in DELETE_ORDER + ["profiles"]:
                if table in known_tables(contract):
                    await db.execute(f"DELETE FROM {in_postgres(table)} WHERE user_id = $1", user.user_id)
            await self._forget_lost_photos(db, user.user_id, rows)
            await self._insert(db, user.user_id, rows, contract)
            await self._release(db, user.user_id, contract)
            await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
            await db.execute("SET CONSTRAINTS ALL DEFERRED")
            await self._tie_again(db, shared, invited, data, contract)
            await shared.pass_on()
            await shared.catch_up()
            await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
            merged = {e: max(user.lineage.get(e, 0), lineage.get(e, 0)) for e in {**user.lineage, **lineage}}
            # Above everything in the lineage: this is what makes a second replace in the epoch impossible.
            revision = max(user.revision, *merged.values()) + 1
            await db.execute("UPDATE users SET revision = $2, lineage = $3 WHERE id = $1",
                             user.user_id, revision, json.dumps(merged))
            dataset = await self._dataset(db, sessions.Session(user.user_id, revision, merged), current, contract)
        await self.photos.remove(shared.lost_files)
        if _has_food(rows):
            self.food_changed(user.user_id)
        return 200, dataset

    @staticmethod
    async def _tie_again(db, shared, invited, data, contract):
        """The lines and invitations went with the rows that were replaced. They come back for the recipes that are still in the
        list. The phone knows which ones it receives: one that became the user's own after the backup stays his own."""
        visible = {recipe["id"] for recipe in data["recipes"] if recipe["inLibrary"] is True}
        received = {recipe["id"] for recipe in data["recipes"] if contract < 3 or recipe["isReceived"] is True}
        for line in shared.given + shared.received:
            mine = str(line.author_recipe_id if line in shared.given else line.recipe_id)
            if mine in visible and (line in shared.given or mine in received):
                await add_line(db, line)
        shared.received = [line for line in shared.received if str(line.recipe_id) in visible & received]
        await db.executemany(INVITE_TO, [tuple(item) for item in invited if str(item["author_recipe_id"]) in visible])

    # -- shared recipes ----------------------------------------------------------------------------------------------

    @answered
    async def invite(self, token, text):
        """POST /v1/recipe-invite {"recipeIds"}. A link to recipes in the list of the caller, for whoever gets it. A received one
        leads to the recipe of its author."""
        asked = parse(text, MAX_INVITE_BYTES)
        try:
            ids = asked["recipeIds"]
            require(set(asked) == {"recipeIds"} and isinstance(ids, list) and 1 <= len(ids) <= MAX_INVITED and len(set(ids)) == len(ids))
            require(all(isinstance(key, str) and UUID_TEXT.fullmatch(key) for key in ids))
        except (KeyError, TypeError, ValueError):
            raise refused("recipeIds")
        ids, invite = [uuid.UUID(key) for key in ids], secrets.token_urlsafe(16)
        async with self.pool.acquire() as db, db.transaction():
            user = await sessions.lock_session(db, token)
            sources = {row["id"]: (row["author_id"], row["author_recipe_id"]) for row in await db.fetch(
                "SELECT r.id, coalesce(l.author_id, r.user_id) AS author_id, coalesce(l.author_recipe_id, r.id) AS author_recipe_id"
                " FROM recipes r LEFT JOIN followed_recipes l ON (l.user_id, l.recipe_id) = (r.user_id, r.id)"
                " WHERE r.user_id = $1 AND r.id = ANY($2) AND r.in_library", user.user_id, ids)}
            if len(sources) != len(ids):
                raise Refused(404, "not_found")
            await db.execute("INSERT INTO recipe_invites (token, user_id, expires_at) VALUES ($1, $2, now() + $3::interval)",
                             invite, user.user_id, INVITED_FOR)
            await db.executemany(INVITE_TO, [(invite, *sources[key], position) for position, key in enumerate(ids)])
        return 200, {"token": invite}

    @answered
    async def invitation(self, token, invite, contract=CONTRACT):
        """GET /v1/recipe-invite/{token}. What the link invites to, as rows of the caller would be, so that the phone counts the
        numbers as for any recipe. The ids are made up for this answer; the photo is still the author's."""
        async with self.pool.acquire() as db, db.transaction(isolation="repeatable_read", readonly=True):
            user = await sessions.authenticate(db, token)
            recipes = await self._invited(db, invite)
            names = {row["user_id"]: row["display_name"] for row in await db.fetch(
                "SELECT user_id, display_name FROM profiles WHERE user_id = ANY($1)", [author_id for author_id, _ in recipes])}
            has = {(line.author_id, line.author_recipe_id) for line in await lines_of(db, "user_id", user.user_id)}
            now = await contents(db, recipes)
        made_up = Line(uuid.uuid5(uuid.NAMESPACE_URL, invite), user.user_id, None, None, None, datetime.now(timezone.utc))
        answer = []
        for author_id, key in recipes:
            of = now[author_id, key]
            recipe = {**of.recipe, "id": made_up.own(key), "created_at": made_up.created_at}
            foods = [{**food, "id": made_up.own(food_id), "in_library": False, "last_used_in_recipe_at": None,
                      "created_at": made_up.created_at} for food_id, food in of.foods.items()]
            answer.append({
                "state": "yours" if author_id == user.user_id else "added" if (author_id, key) in has else "new",
                "recipe": as_known("recipes", {
                    **{column: _plain(recipe[in_postgres(column)]) for column in COLUMNS["recipes"] if column != "ingredients"},
                    "ingredients": [{"id": str(made_up.own(line)), "foodId": str(made_up.own(food)), "grams": float(grams)}
                                    for line, food, grams in of.ingredients],
                    "isReceived": True, "authorName": names.get(author_id)}, contract),
                "foods": [as_known("foods", {column: _plain(food[in_postgres(column)]) for column in COLUMNS["foods"]}, contract)
                          for food in foods]})
        return 200, {"recipes": answer}

    @answered
    async def accept(self, token, invite):
        """POST /v1/recipe-invite/{token}/accept. The caller receives every recipe of the link that is not his own and that he does not
        have yet; a repeat adds nothing. The phone synced just before: after a restore from a backup that is what makes a step of
        the revision safe."""
        async with self.pool.acquire() as db, db.transaction():
            authors = {author_id for author_id, _ in await self._invited(db, invite)}
            await lock(db, sessions.claimed_user(token), authors)   # the authors too: one may be saving
            user = await sessions.lock_session(db, token)
            recipes = await self._invited(db, invite)
            mine = {(user.user_id, key): key for author_id, key in recipes if author_id == user.user_id} | {
                (line.author_id, line.author_recipe_id): line.recipe_id for line in await lines_of(db, "user_id", user.user_id)}
            now = await contents(db, recipes)
            new = [each for each in recipes if each not in mine]
            for author_id, key in new:
                if await db.fetchval("SELECT count(*) FROM followed_recipes WHERE author_id = $1 AND author_recipe_id = $2",
                                     author_id, key) >= MAX_READERS:
                    raise Refused(409, "too_many_readers")
                line_id = self.new_id()
                line = Line(line_id, user.user_id, uuid.uuid5(line_id, str(key)), author_id, key, datetime.now(timezone.utc))
                await follow(db, self.photos, line, now[author_id, key], NOTHING)
                await add_line(db, line)
                mine[author_id, key] = line.recipe_id
            shared = await Following.look(db, self.photos, user.user_id)
            if new and user.restored_from:
                await shared.catch_up()
            await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
            if new:
                await self.raise_revision(db, user.user_id)
        await self.photos.remove(shared.lost_files)
        return 200, {"recipeIds": [str(mine[each]) for each in recipes]}

    @staticmethod
    async def _invited(db, invite):
        """[(author, recipe)] of what is still in the list of its author. The answer is the same for a link that never was."""
        rows = await db.fetch(
            "SELECT i.author_id, i.author_recipe_id FROM recipe_invites v JOIN recipe_invite_items i ON i.token = v.token"
            " JOIN recipes r ON (r.user_id, r.id) = (i.author_id, i.author_recipe_id)"
            " WHERE v.token = $1 AND v.expires_at > now() AND r.in_library ORDER BY i.position", invite)
        if not rows:
            raise Refused(404, "not_found")
        return [(row["author_id"], row["author_recipe_id"]) for row in rows]

    # -- the account -------------------------------------------------------------------------------------------------

    @answered
    async def sign_in(self, proof, local_user=None):
        """POST /v1/session. `proof` is (identity token, code, raw nonce) of Apple's sheet."""
        user_id, token, local_copy = await sessions.start_session(
            self.pool, self.apple, *proof, local_user=local_user, new_id=self.new_id, new_secret=self.new_secret)
        return 200, {"userId": str(user_id), "token": token, "localCopy": local_copy}

    @answered
    async def confirm(self, token, proof):
        """POST /v1/session/confirm. Before DELETE /v1/account, which takes a sign-in of the last 10 minutes."""
        await sessions.confirm_session(self.pool, self.apple, token, *proof)
        return 200, {}

    @answered
    async def sign_out(self, token):
        """DELETE /v1/session. Also stops a request of this phone that is still on its way."""
        async with self.pool.acquire() as db:
            await sessions.sign_out(db, token)
        return 200, {}

    @answered
    async def delete_account(self, token):
        """DELETE /v1/account."""
        return 200, await sessions.delete_account(self.pool, self.apple, token, self.photos, lock_with_readers)

    @answered
    async def add_photo(self, token, data=b""):
        """The file first: a file without a row is swept, a row without a file would show nothing for ever."""
        photo_id = str(self.new_id())
        async with self.pool.acquire() as db, db.transaction():
            user = await sessions.lock_session(db, token)
            await self.photos.write(photo_id, data)
            await db.execute("INSERT INTO recipe_images (id, user_id, size_bytes) VALUES ($1, $2, $3)",
                             photo_id, user.user_id, len(data))
        return 200, {"id": photo_id}

    @answered
    async def delete_photo(self, token, photo_id):
        """Never changes a recipe: a photo that a recipe shows is refused by the reference. The row, then the file."""
        if not isinstance(photo_id, str) or not PHOTO_ID.fullmatch(photo_id):
            raise refused("photoId")
        try:
            async with self.pool.acquire() as db, db.transaction():
                user = await sessions.lock_session(db, token)
                mine = await db.fetchval("DELETE FROM recipe_images WHERE user_id = $1 AND id = $2 RETURNING true",
                                         user.user_id, photo_id)
        except asyncpg.ForeignKeyViolationError:
            raise Refused(409, "photo_in_use") from None
        if mine:
            await self.photos.remove([photo_id])
        return 200, {"deleted": bool(mine)}

    async def raise_revision(self, db, user_id, steps=1):
        """Every transaction that writes a synced row of a user, an import too: lock the user row first, this last."""
        return await db.fetchval("UPDATE users SET revision = revision + $2 WHERE id = $1 RETURNING revision", user_id, steps)

    async def fill(self, user_id, fills):
        """What the service adds to rows of a user by itself, as app/backfill.py does. `fills` is [(table, id, was, now)]
        with the names of tables.py; `was` and `now` are {field: value}. A row is written only while it is as `was`: one
        that was edited or deleted meanwhile, or that the schema refuses as `now`, is left alone. Says for each fill
        whether it was written. The phones hear of it as of any change: the revision is one higher, so they download.
        Nothing is written to an account that came back from a backup until a phone wrote to it: a step of the revision
        would hide from its phones that they may hold more than the backup, and they would download over it. A received
        recipe and its products are written by app/following.py alone; what is filled at the author reaches them."""
        written = []
        async with self.pool.acquire() as db, db.transaction():
            await lock_with_readers(db, user_id)
            user = await db.fetchrow("SELECT revision, lineage FROM users WHERE id = $1 FOR UPDATE", user_id)
            if not user or sessions.Session(user_id, user["revision"], json.loads(user["lineage"])).restored_from:
                return [False] * len(fills)
            shared = await Following.look(db, self.photos, user_id)
            for table, key, was, now in fills:
                require(set(was) | set(now) <= set(COLUMNS[table]) - {KEY[table], "ingredients"} - IMMUTABLE)
                sets = ", ".join(f"{in_postgres(field)} = ${n}" for n, field in enumerate(now, 3))
                same = "".join(f" AND {in_postgres(field)} IS NOT DISTINCT FROM ${n}" for n, field in enumerate(was, 3 + len(now)))
                try:
                    async with db.transaction():
                        written.append(bool(await db.fetchval(
                            f"UPDATE {in_postgres(table)} SET {sets} WHERE user_id = $1 AND {in_postgres(KEY[table])} = $2{same}"
                            f" AND id NOT IN ({RECEIVED[table]}) RETURNING true", user_id, key, *now.values(), *was.values())))
                except (asyncpg.IntegrityConstraintViolationError, asyncpg.DataError):
                    written.append(False)
            if any(written):
                await shared.pass_on()
                await self.raise_revision(db, user_id)
        await self.photos.remove(shared.lost_files)
        return written

    # -- checks ------------------------------------------------------------------------------------------------------

    @staticmethod
    def _envelope(change):
        try:
            require(set(change) <= {"id", "epoch", "baseRevision", "inserts", "updates", "deletes"})
            change_id, epoch, base = change["id"], change["epoch"], change["baseRevision"]
            require(UUID_TEXT.fullmatch(change_id) and UUID_TEXT.fullmatch(epoch) and type(base) is int)
            return uuid.UUID(change_id), epoch, base
        except (KeyError, TypeError, ValueError):
            raise refused("envelope")

    async def _lock(self, db, token, epoch):
        user = await sessions.lock_session(db, token)
        return user, await self._check_epoch(db, user, epoch)

    @staticmethod
    async def _check_epoch(db, user, epoch, only_if_given=False):
        current = str(await db.fetchval("SELECT epoch FROM server_state"))
        if epoch != current and not (only_if_given and epoch is None):
            raise Refused(409, "epoch_changed", epoch=current, restoredFrom=user.restored_from)
        return current

    # -- writing -----------------------------------------------------------------------------------------------------

    async def _apply(self, db, user_id, change, contract=CONTRACT):
        inserts, updates, deletes = (self._section(change, name, contract) for name in ("inserts", "updates", "deletes"))
        rows = [(t, r) for section in (inserts, updates, deletes) for t, table in section.items() for r in table]
        if len(rows) > MAX_CHANGE_ROWS:
            raise refused("too_large")

        for table in DELETE_ORDER:
            if table in deletes:
                kind = COLUMNS[table][KEY[table]]
                keys = [self._value(table, KEY[table], kind, key) for key in deletes[table]]
                await db.execute(f"DELETE FROM {in_postgres(table)} WHERE user_id = $1"
                                 f" AND {in_postgres(KEY[table])} = ANY($2)", user_id, keys)
        for table in INSERT_ORDER:
            if table in updates:
                await self._update(db, user_id, table, updates[table], contract)
        await self._insert(db, user_id, self._rows(inserts, contract), contract)
        await self._release(db, user_id, contract)

    @staticmethod
    async def _release(db, user_id, contract):
        """Rows of tables that the app does not know, of a row it took away: it could not say what should become of them,
        and the reference would refuse a change that is right for all the app knows."""
        for table, (since, references) in ADDED_TABLES.items():
            for field, target in references.items() if since > contract else ():
                await db.execute(
                    f"DELETE FROM {in_postgres(table)} newer WHERE user_id = $1 AND {in_postgres(field)} IS NOT NULL AND NOT EXISTS ("
                    f"SELECT FROM {in_postgres(target)} old WHERE (old.user_id, old.{in_postgres(KEY[target])})"
                    f" = (newer.user_id, newer.{in_postgres(field)}))", user_id)

    @staticmethod
    def _section(change, name, contract):
        section = change.get(name, {})
        allowed = [table for table in (DELETE_ORDER if name == "deletes" else INSERT_ORDER) if table in known_tables(contract)]
        if not isinstance(section, dict) or not all(
                table in allowed and isinstance(rows, list) for table, rows in section.items()):
            raise refused(name)
        return section

    def _rows(self, tables, contract):
        return {table: [self._row(table, row, contract, whole=True) for row in tables[table]] for table in INSERT_ORDER if tables.get(table)}

    async def _insert(self, db, user_id, tables, contract):
        for table, rows in tables.items():
            columns = [column for column in COLUMNS[table] if column != "ingredients"]
            marks = ", ".join(f"${n}" for n in range(2, len(columns) + 2))
            sql = f"INSERT INTO {in_postgres(table)} (user_id, {', '.join(map(in_postgres, columns))}) VALUES ($1, {marks})"
            if table in REPLACED_BY_INSERT:
                target = "user_id" + (f", {in_postgres(KEY[table])}" if KEY[table] else "")
                sets = ", ".join(f"{in_postgres(column)} = excluded.{in_postgres(column)}"
                                 for column in columns if column != KEY[table] and column in known_fields(table, contract))
                sql += f" ON CONFLICT ({target}) DO UPDATE SET {sets}"
            await db.executemany(sql, [[user_id, *(row[column] for column in columns)] for row in rows])
            if table == "recipes":
                await self._write_ingredients(db, user_id, rows)

    async def _update(self, db, user_id, table, rows, contract):
        key, stored = KEY[table], in_postgres(table)
        rows = [self._row(table, row, contract, whole=False) for row in rows]
        if key:
            found = await db.fetchval(f"SELECT count(*) FROM {stored} WHERE user_id = $1 AND {in_postgres(key)} = ANY($2)",
                                      user_id, [row[key] for row in rows])
        else:
            found = await db.fetchval(f"SELECT count(*) FROM {stored} WHERE user_id = $1", user_id)
        if found != len(rows):
            raise refused("missing_row")
        # In the order given: "hide this one, show that one" with one barcode works in only one order.
        for columns, group in itertools.groupby(rows, key=lambda row: [c for c in row if c not in (key, "ingredients")]):
            if columns:
                sets = ", ".join(f"{in_postgres(column)} = ${n}" for n, column in enumerate(columns, 3 if key else 2))
                await db.executemany(
                    f"UPDATE {stored} SET {sets} WHERE user_id = $1" + (f" AND {in_postgres(key)} = $2" if key else ""),
                    [[user_id, *([row[key]] if key else []), *(row[c] for c in columns)] for row in group])
        if table == "recipes":
            await self._write_ingredients(db, user_id, [row for row in rows if "ingredients" in row])

    @staticmethod
    async def _write_ingredients(db, user_id, recipes):
        await db.execute("DELETE FROM recipe_ingredients WHERE user_id = $1 AND recipe_id = ANY($2)",
                         user_id, [recipe["id"] for recipe in recipes])
        await db.executemany(
            "INSERT INTO recipe_ingredients (user_id, id, recipe_id, food_id, position, grams)"
            " VALUES ($1, $2, $3, $4, $5, $6)",
            [(user_id, row_id, recipe["id"], food_id, position, grams)
             for recipe in recipes for position, (row_id, food_id, grams) in enumerate(recipe["ingredients"])])

    @staticmethod
    async def _forget_lost_photos(db, user_id, data):
        """The rows of photos uploaded after the backup are gone. A recipe is worth more than its photo."""
        known = {row["id"] for row in await db.fetch("SELECT id FROM recipe_images WHERE user_id = $1", user_id)}
        for recipe in data.get("recipes", []):
            if recipe["photoId"] not in known:
                recipe["photoId"] = None

    def _row(self, table, row, contract, whole):
        """Checked against the version of the app, then brought to the newest one."""
        columns, key, known = COLUMNS[table], KEY[table], known_fields(table, contract)
        if not isinstance(row, dict):
            raise refused("row")
        fields = set(row) - {key}
        if whole and set(row) != known:
            raise refused(f"{table}_fields")
        if not whole and (not fields or not fields <= known - IMMUTABLE or (key and key not in row)):
            raise refused(f"{table}_fields")
        for group in GROUPS.get(table, []):
            if not whole and fields & group and not group & known <= fields:
                raise refused(f"{table}_incomplete_group")
        row = upgraded(table, row, contract, whole)
        return {column: self._value(table, column, columns[column], row[column]) for column in columns if column in row}

    def _value(self, table, column, kind, value):
        """The stored value is exactly the sent one, or the change is refused. Nothing is rounded or cut.

        Shapes are checked here; ranges, closed sets and NOT NULL are the schema's.
        """
        try:
            if value is None:
                require(column not in (KEY[table], "ingredients"))
                return None
            if kind == "bool":
                require(type(value) is bool)
                return value
            if kind == "int":
                require(type(value) in (int, Decimal) and abs(value) < 2 ** 31 and value == int(value))
                return int(value)
            if kind in (1, 3):
                require(type(value) in (int, Decimal))
                number = Decimal(value)
                require(abs(number) < 10 ** 9 and number == round(number, kind))
                return number
            if kind == "ingredients":
                require(isinstance(value, list) and all(
                    isinstance(item, dict) and set(item) == {"id", "foodId", "grams"} for item in value))
                return [(self._value(table, KEY[table], "uuid", item["id"]), self._value(table, KEY[table], "uuid", item["foodId"]),
                         self._value(table, "grams", 1, item["grams"])) for item in value]
            require(type(value) is str)
            if kind == "uuid":
                require(UUID_TEXT.fullmatch(value))  # lower case only: the phone compares ids as text
                return uuid.UUID(value)
            if kind == "date":
                require(DATE_TEXT.fullmatch(value))
                return date.fromisoformat(value)
            if kind == "time":
                require(TIME_TEXT.fullmatch(value))
                return datetime.fromisoformat(value)
            require(len(value) <= MAX_TEXT)
            return value
        except (ValueError, TypeError, ArithmeticError):
            raise refused(f"{table}_{column}")

    # -- reading -----------------------------------------------------------------------------------------------------

    @staticmethod
    async def _dataset(db, user, epoch, contract=CONTRACT):
        data = {}
        for table in INSERT_ORDER:
            columns = [column for column in COLUMNS[table] if column != "ingredients"]
            rows = await db.fetch(f"SELECT {', '.join(map(in_postgres, columns))} FROM {in_postgres(table)}"
                                  " WHERE user_id = $1 ORDER BY 1", user.user_id)
            data[table] = [{column: _plain(value) for column, value in zip(columns, row)} for row in rows]
        lists = {recipe["id"]: [] for recipe in data["recipes"]}
        for row in await db.fetch("SELECT recipe_id, id, food_id, grams FROM recipe_ingredients WHERE user_id = $1"
                                  " ORDER BY recipe_id, position", user.user_id):
            lists[str(row["recipe_id"])].append(
                {"id": str(row["id"]), "foodId": str(row["food_id"]), "grams": float(row["grams"])})
        for recipe in data["recipes"]:
            recipe |= {"ingredients": lists[recipe["id"]], "isReceived": False, "authorName": None}
        following = {str(row["recipe_id"]): row["display_name"] for row in await db.fetch(
            "SELECT l.recipe_id, p.display_name FROM followed_recipes l LEFT JOIN profiles p ON p.user_id = l.author_id"
            " WHERE l.user_id = $1", user.user_id)}
        for recipe in data["recipes"]:
            if recipe["id"] in following:
                recipe |= {"isReceived": True, "authorName": following[recipe["id"]]}
        if contract < CONTRACT:
            data = {table: [as_known(table, row, contract) for row in data[table]] for table in known_tables(contract)}
        return {"epoch": epoch, "revision": user.revision, "lineage": user.lineage, "data": data}


def _names(change):
    """The tables that a change names, before anything of it was checked."""
    sections = (change.get(name) for name in ("inserts", "updates", "deletes"))
    return {table for section in sections if isinstance(section, dict) for table in section}


def _has_food(*sections):
    """Whether one of these {table: rows} holds a product or a recipe."""
    return any(section.get(table) for section in sections for table in ("foods", "recipes"))


def _plain(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03}Z"
    if isinstance(value, (date, uuid.UUID)):
        return str(value)
    return value
