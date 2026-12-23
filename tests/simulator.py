"""A seeded simulator of the sync protocol: phone.py against app/sync.py on a real Postgres, made by the migrations.

One seed is one deterministic run: random actions and random faults (lost requests and answers, kills, restores of the server
from a backup, old files on a phone), then a drain, then the invariants. test_simulator.py runs it; a failure names its seed,
and SIMULATOR_FIRST=<seed> SIMULATOR_RUNS=1 SIMULATOR_TRACE=1 ./test.sh tests/test_simulator.py -s shows what happened.
"""
import collections
import copy
import json
import pathlib
import random
import shutil
import sqlite3
import tempfile
import uuid
from datetime import date, timedelta
from decimal import Decimal

import asyncpg

import phone as phone_module
from accounts import finish_restore, link, service_pool
from app import sync as server_module
from app.photos import Photos
from app.sessions import Session
from app.tables import INSERT_ORDER, OLDEST, REPLACED_BY_INSERT, empty_change, key_of
from fake_apple import TrustingApple, proof

from link import LinkRefused

TODAY = date(2026, 12, 23)
PEOPLE = ["anna", "boris", "clara"]
STORED = ["users", "sessions", "applied_changes", "recipe_images", "profiles", "daily_targets", "weights", "foods",
          "recipes", "recipe_ingredients", "diary_entries", "account_links", "imported_accounts", "deleted_accounts"]

BAD_VALUES = [("diaryEntries", "grams", 0), ("foods", "kcalPer100", -1.0), ("weights", "kg", 900.0), ("recipes", "name", ""),
              ("foods", "name", "x\0y"), ("dailyTargets", "firstDay", "2199-01-01"), ("profiles", "heightCm", 12.345)]


class Broken(Exception):
    """An invariant does not hold. The first word is its name."""


class Killed(Exception):
    pass


def check(condition, invariant, detail=""):
    if not condition:
        raise Broken(f"{invariant}: {detail}")


def user_in(token):
    return str(uuid.UUID(token.split("_")[1]))


def server_on(pool, folder, **makers):
    """A server on an empty folder of photos."""
    photos = Photos(pathlib.Path(folder) / "photos")
    photos.prepare()
    return server_module.Server(pool, TrustingApple(), photos, **makers)


async def sweep(db, server):
    known = {row["id"] for row in await db.fetch("SELECT id FROM recipe_images")}
    await server.photos.sweep(known, grace=0, even_most=True)


async def restored(db, server, **options):
    """What the end of restore.sh does."""
    await finish_restore(db, **options)
    await sweep(db, server)


def difference(left, right):
    of = lambda rows, table: rows.get(table, {})  # an older app has no rows of a newer table
    return [(table, key, of(left, table).get(key), of(right, table).get(key)) for table in INSERT_ORDER
            for key in of(left, table).keys() | of(right, table).keys()
            if of(left, table).get(key) != of(right, table).get(key)][:3]


# -- what must be true ---------------------------------------------------------------------------------------------------

class Account:
    """What the server must hold for one user, computed without the server: the accepted changes, one after another."""

    def __init__(self):
        self.rows = {table: {} for table in INSERT_ORDER}
        self.revision = 0
        self.applied = {}  # change id -> (epoch, revision): the changes that are part of `rows`
        self.touched = True  # False between a restore and the first write
        self.given_back = False  # it is the copy that a phone gave back, and nothing else

    def apply(self, body):
        self.rows = {table: dict(rows) for table, rows in self.rows.items()}
        for table, keys in body["deletes"].items():
            for key in keys:
                self.rows[table].pop(key, None)
        for table, rows in body["updates"].items():
            for row in rows:
                self.rows[table][key_of(table, row)] = {**self.rows[table][key_of(table, row)], **row}
        for table, rows in body["inserts"].items():
            for row in rows:
                self.rows[table][key_of(table, row)] = row


def empty_rows():
    return {table: {} for table in INSERT_ORDER}


class Truth:
    """Every account, the past of every account, and the fate of every change a phone saved."""

    def __init__(self, internal_checks):
        self.accounts = {}  # user id -> Account
        self.owner = {}  # person -> user id
        self.epoch = None
        self.past = {}  # (user, epoch, revision) -> (rows, applied)
        self.done_in_epoch = set()  # (user, epoch, change id)
        self.deleted = set()
        self.linked = {}  # the empty account of a first sign-in -> the imported one that got its identity
        self.imports = {}  # the imported account -> its rows, for a restore of a backup from before it
        self.forgotten = set()  # deleted or linked away, and a restore lost that: the server cannot explain such a copy
        self.photos = {}  # user -> the ids of the uploaded photos
        self.saved = {}  # change id -> (user, body)
        self.fates = collections.defaultdict(set)
        self.rewritten = set()
        self.internal_checks = internal_checks

    def remember(self, user):
        account = self.accounts[user]
        self.past[user, self.epoch, account.revision] = (account.rows, dict(account.applied))

    def committed(self, user, change_id, body, revision, epoch):
        account = self.accounts[user]
        check(epoch == self.epoch or not self.internal_checks, "epoch", "a change of another epoch was applied")
        check(revision > account.revision, "revision_goes_up", f"{account.revision} -> {revision}")
        check((user, self.epoch, change_id) not in self.done_in_epoch, "applied_once", change_id)
        if change_id in self.saved and change_id not in self.rewritten:
            check(self.saved[change_id][1] == body, "body_is_what_was_saved", change_id)
        account.apply(body)
        account.revision, account.touched, account.given_back = revision, True, False
        account.applied[change_id] = (self.epoch, revision)
        self.done_in_epoch.add((user, self.epoch, change_id))
        self.fates[change_id].add("applied")
        self.remember(user)

    def replaced(self, user, dataset, sent):
        account, mine = self.accounts[user], self.photos[user]
        check(not account.touched, "replace_only_untouched", user)
        check(dataset["revision"] > account.revision, "revision_goes_up", "after a replace")
        lineage = sent["lineage"]
        origin = max((e for e in lineage if (user, e, lineage[e]) in self.past), key=lambda e: lineage[e], default=None)
        rows, applied = self.past[user, origin, lineage[origin]]
        # A photo whose row was lost with the restore is gone, and only such a one.
        rows = {**rows, "recipes": {key: {**row, "photoId": row["photoId"] if row["photoId"] in mine else None}
                                    for key, row in rows["recipes"].items()}}
        got = {table: {key_of(table, row): row for row in rows_of} for table, rows_of in dataset["data"].items()}
        check(got == rows, "replace_gives_back_what_was_acknowledged", difference(got, rows))
        account.rows, account.applied = rows, dict(applied)
        account.revision, account.touched, account.given_back = dataset["revision"], True, True
        self.remember(user)


# -- the world -----------------------------------------------------------------------------------------------------------

class World:
    def __init__(self, seed, pool, service_pool, folder, steps, internal_checks=True, trace=False):
        self.random = random.Random(seed)
        self.steps = steps
        self.pool = pool  # the operator, and the checks
        self.trace_on = trace
        self.folder = folder / f"server-{seed}"
        self.folder.mkdir()
        self.server = server_on(service_pool, self.folder, new_id=self.new_uuid, new_secret=lambda: f"{self.new_uuid().hex:0<43}")
        self.truth = Truth(internal_checks)
        observer = self.make_observer()
        self.phones = [phone_module.Phone(folder / f"{seed}-{n}.sqlite", observer) for n in range(4)]
        for number, phone in enumerate(self.phones):
            phone.name = f"phone{number}"
            phone.old_copies = []
        self.flying = []  # requests on their way: (phone, request)
        self.answers = []  # answers on their way: (phone, request, status, body)
        self.sent = []  # every request ever made
        self.backups = []
        self.counts = collections.Counter()
        self.clock = 0
        self.session_of = {}  # user id -> the token that works
        self.borrowed = set()
        self.acting = None
        self.refused_rows = set()  # what a later change may miss
        self.spoiled = set()  # the only changes that a server may refuse
        self.moved = set()  # changes made on an account that was linked away since
        self.may_erase = None  # the phone whose user or server just said so
        # Each seed has its own weather.
        self.loss = self.random.choice([0, 0.05, 0.2, 0.4])
        self.kill = self.random.choice([0, 0.02, 0.1])
        self.refusals = self.random.choice([0, 0.05, 0.25])
        rare = lambda low: self.random.choice([0, low, low * 4])
        self.chances = {
            "act": 40, "send": 35, "deliver": 35, "answer": 35, "give_up": 5, "drop_request": 10 * self.loss,
            "duplicate": 10 * self.loss, "restart": 40 * self.kill, "sign_in": self.random.choice([1, 5]),
            "sign_out": rare(0.3), "copy_file": rare(1), "old_file": rare(0.5), "backup": 2, "restore": rare(0.5),
            "server_write": rare(1), "delete_account": rare(0.2), "refresh": rare(1), "photo_delete": rare(2),
            "link": rare(1), "night": 0.5,
        }
        # And its own season, so that rare things also happen often and together.
        self.chances |= self.random.choice([{}, {}, {}, {
            "act": 12, "backup": 6, "restore": 3, "sign_in": 8}, {
            "act": 20, "copy_file": 5, "old_file": 4, "sign_in": 8}, {
            "act": 15, "server_write": 6, "sign_in": 10, "give_up": 15}])

    def trace(self, *words):
        if self.trace_on:
            print(*words)

    def new_uuid(self):
        return uuid.UUID(int=self.random.getrandbits(128), version=4)

    def make_observer(self):
        truth, world = self.truth, self

        class Watcher(phone_module.Observer):
            def saved(self, phone, change_id, body):
                truth.saved[change_id] = (phone.state["userId"], body)

            def accepted(self, phone, change_id):
                truth.fates[change_id].add("accepted")
                user = truth.saved[change_id][0]
                check(any((user, epoch, change_id) in truth.done_in_epoch for epoch in [truth.epoch, *truth_epochs()]),
                      "accepted_means_applied", change_id)

            def renamed(self, phone, change_id, new_id):
                truth.saved[new_id] = truth.saved[change_id]
                if change_id in world.spoiled:
                    world.spoiled.add(new_id)
                truth.rewritten.add(new_id)
                truth.fates[change_id].add("renamed")

            def refused(self, phone, change_id, subject, reason):
                world.counts["refused " + reason] += 1
                check(change_id in world.spoiled, "only_bad_values_are_refused", (change_id, reason))
                truth.fates[change_id].add("refused")

            def dropped(self, phone, change_id, subject):
                world.counts["dropped by a rebase"] += 1
                truth.fates[change_id].add("dropped")

            def moved(self, phone, user_id, change_ids):
                world.counts["phones that took their queue to the linked account"] += 1
                for change_id in change_ids:
                    truth.saved[change_id] = (user_id, truth.saved[change_id][1])
                    truth.rewritten.add(change_id)
                    world.moved.add(change_id)

            def discarded(self, phone, change_ids):
                check(world.may_erase is phone, "nothing_is_erased_by_itself", (phone.name, change_ids))
                for change_id in change_ids:
                    truth.fates[change_id].add("discarded")

            def rebased(self, phone, change_id, before, after):
                if before != after:
                    truth.rewritten.add(change_id)
                    world.counts["rewritten by a rebase"] += 1
                    world.check_rebase(phone, change_id, before, after)

        def truth_epochs():
            return {epoch for _, epoch, _ in truth.done_in_epoch}

        return Watcher()

    def check_rebase(self, phone, change_id, before, after):
        """A part of a change may disappear only for a reason. Looked up in the rows, not taken from the phone."""
        rows = phone.rows()
        if change_id in self.moved:  # the plan and the weights that the imported account has win
            plan = [table for tables in after.values() for table in ("profiles", "dailyTargets") if tables.get(table)]
            check(not plan or not rows["profiles"] or rows["profiles"][""]["displayName"] != "Imported",
                  "the_imported_plan_wins", (change_id, plan))
            before = {section: {table: [] if table in REPLACED_BY_INSERT and (
                rows["profiles"] or table == "weights") else changes for table, changes in tables.items()}
                for section, tables in before.items()}
        for table, changes in before["updates"].items():
            left = {key_of(table, row): row for row in after["updates"].get(table, [])}
            for row in changes:
                key = key_of(table, row)
                if key not in left:
                    lost_list = any(item["foodId"] in self.refused_rows for item in row.get("ingredients", []))
                    check(key not in rows[table] or lost_list, "rebase_drops_only_what_cannot_apply", (change_id, table, row))
                else:
                    changed = {name for name in row if left[key][name] != row[name]}
                    check(changed <= {"inLibrary", "photoId"}, "rebase_drops_only_what_cannot_apply", (table, changed))
        for table, changes in before["inserts"].items():
            left = {key_of(table, row) for row in after["inserts"].get(table, [])}
            for row in changes:
                if key_of(table, row) not in left:
                    lost = [("foods", item["foodId"]) for item in row.get("ingredients", [])] + [
                        (name, row[column]) for name, column in (("foods", "foodId"), ("recipes", "recipeId"))
                        if row.get(column)]
                    check(key_of(table, row) in rows[table] or any(
                        key not in rows[name] and key in self.refused_rows for name, key in lost),
                          "rebase_drops_only_what_cannot_apply", (change_id, table, row))
                    self.refused_rows.add(key_of(table, row))
        for table, keys in before["deletes"].items():
            for key in keys:
                if key not in after["deletes"].get(table, []):
                    check(key not in rows[table] or not rows[table][key]["inLibrary"],
                          "rebase_drops_only_what_cannot_apply", (change_id, table, key))

    # -- one run -----------------------------------------------------------------------------------------------------

    async def run(self):
        await self.start()
        names, weights = list(self.chances), list(self.chances.values())
        for self.clock in range(self.steps):
            name = self.random.choices(names, weights)[0]
            await getattr(self, "step_" + name)()
            if self.random.random() < 0.1:
                self.check_known_revisions()
        await self.finish()

    async def start(self):
        epoch = self.new_uuid()
        async with self.pool.acquire() as db:
            await db.execute("DELETE FROM users; DELETE FROM recipe_images; DELETE FROM deleted_accounts;"
                             " DELETE FROM account_links")
            await db.execute("UPDATE server_state SET epoch = $1", epoch)
        self.truth.epoch = str(epoch)
        for person, phone in zip(PEOPLE[:2], self.phones):
            await self.sign_in(phone, person)
            if self.random.random() < 0.2:  # somebody who already uses the empty account when the operator links it
                await self.drain(phone)
                for _ in range(self.random.randrange(4)):
                    if phone.is_ready:
                        await self.act(phone)
                await self.link(person)

    def check_known_revisions(self):
        """The rule everything rests on: take the queue off a phone, and it is the server at knownRevision."""
        if not self.truth.internal_checks:
            return
        for phone in self.phones:
            state = phone.state
            if not state or state["knownRevision"] is None or phone.token is None and state["userId"] in self.truth.deleted:
                continue
            rows = {table: {key_of(table, row): row for row in changed} for table, changed in phone.server_rows().items()}
            past = self.truth.past.get((state["userId"], state["epoch"], state["knownRevision"]))
            check(past is not None, "known_revision_is_true", f"{phone.name} knows a revision that never was")
            if not state["outdated"]:
                expected = past[0]
                check(rows == expected, "known_revision_is_true", (phone.name, difference(rows, expected)))

    # -- the network -------------------------------------------------------------------------------------------------

    async def ask_server(self, request):
        """Give a request to the server, and keep the books of what it did."""
        kind, token = request["kind"], request["token"]
        user = user_in(token)
        if kind == "data":
            status, body = await self.server.data(token, request["epoch"], request["knownRevision"], request["contract"])
        else:
            status, body = await getattr(self.server, kind)(token, request["body"], request["contract"])
        body = json.loads(json.dumps(body))
        account = self.truth.accounts.get(user)
        if status == 410:
            check(user in self.truth.deleted and user not in self.truth.linked, "account_deleted_is_true", kind)
        if status == 401:
            check(self.session_of.get(user) != token, "one_session", "the session that is open was refused")
        if status == 503:
            async with self.pool.acquire() as db:
                await db.execute("SELECT 1")    # it raises when it is the database that is away
        check(status in (200, 204, 401, 409, 410, 422), "always_an_answer", (kind, status, body))
        if status == 200:
            check(account is not None, "nothing_after_deletion", kind)
            check(self.session_of.get(user) == token, "one_session", kind)
        if status == 200 and kind == "change":
            sent = json.loads(request["body"])
            if (self.server_revision(body, user)):
                check(sent["baseRevision"] == account.revision or not self.truth.internal_checks, "baseRevision", "a stale change was applied")
                self.truth.committed(user, sent["id"], {s: sent[s] for s in empty_change()}, body["revision"], sent["epoch"])
            else:
                check(sent["id"] in account.applied, "accepted_means_applied", sent["id"])
        if status == 200 and kind == "replace":
            self.truth.replaced(user, body, json.loads(request["body"]))
            self.counts["copies given back"] += 1
        if kind == "change" and status == 422 and body["reason"] != "too_large":
            for rows in json.loads(request["body"])["inserts"].values():
                self.refused_rows |= {row["id"] for row in rows if "id" in row}
        if kind == "replace" and status == 422:
            raise Broken(f"replace_is_never_refused: {body}")
        if status == 200 and kind == "data":
            self.check_not_ahead(request)
        if status == 200 and kind != "change":
            check(body["epoch"] == self.truth.epoch or not self.truth.internal_checks, "epoch", "data of another epoch")
        if kind == "change" and body.get("reason", "") != "recipes_photo_fkey" and body.get("reason", "").endswith(
                ("_pkey", "_fkey", "_key", "missing_row", "_fields", "_group")):
            raise Broken(f"only_bad_values_are_refused: {request.get('id')} {body}")
        self.counts[f"{kind} {status} {body.get('code', '')}".strip()] += 1
        self.trace(self.clock, "server", kind, request.get("id", ""), status, {k: v for k, v in body.items() if k != "data"})
        return status, body

    def check_not_ahead(self, request):
        """After a restore, a phone that has everything the server has and more must not download over it."""
        phone = next((phone for phone in self.phones if phone.waiting is request), None)
        state = phone.state if phone else None
        if state and state["epoch"] not in (None, self.truth.epoch):
            account = self.truth.accounts[state["userId"]]
            mine = self.truth.past[state["userId"], state["epoch"], state["knownRevision"]][1]
            if account.touched or not mine.keys() > account.applied.keys():
                return
            # It has everything the server has. It can know that only if it heard of those changes in the same line of
            # epochs: a change whose answer was lost, and that was sent again after another restore, is not proof.
            line = {**state["lineage"], state["epoch"]: state["knownRevision"]}
            if any(line.get(epoch, -1) < revision for epoch, revision in account.applied.values()):
                self.counts["ahead without a proof, so not given back"] += 1
                return
            if account.given_back:
                # The first phone to give its copy back wins, and an older one was first. A second restore does not
                # change that: the server knows the copy by its new revision, not by the one it was made from.
                self.counts["ahead of the copy that an older phone gave back"] += 1
                return
            raise Broken(f"newest_copy_wins_after_a_restore: {phone.name}")

    def server_revision(self, body, user):
        """True when the answer is a new commit: a repeat answers with a revision that is already in the past."""
        return (user, self.truth.epoch, body["revision"]) not in self.truth.past \
            and body["revision"] > self.truth.accounts[user].revision

    async def step_send(self):
        phone = self.pick(lambda phone: phone.token and phone.waiting is None)
        if phone:
            await self.phone_does(phone, lambda: self.send(phone))

    async def step_refresh(self):
        phone = self.pick(lambda phone: phone.token and phone.waiting is None and not phone.queue())
        if phone:
            await self.phone_does(phone, lambda: self.send(phone, refresh=True))

    def send(self, phone, refresh=False):
        request = phone.next_request(refresh)
        if request:
            self.sent.append(request)
            self.flying.append((phone, request))
            self.trace(self.clock, phone.name, "sends", {k: v for k, v in request.items() if k not in ("body", "token")})

    async def step_deliver(self):
        if self.flying:
            phone, request = self.flying.pop(self.random.randrange(len(self.flying)))
            status, body = await self.ask_server(request)
            if self.random.random() < 0.02:
                status, body = 502, None
            self.answers.append((phone, request, status, body))

    async def step_answer(self):
        if self.answers:
            phone, request, status, body = self.answers.pop(self.random.randrange(len(self.answers)))
            if self.random.random() < self.loss:
                self.counts["answers lost"] += 1
                return
            await self.phone_receives(phone, request, status, body)

    async def phone_receives(self, phone, request, status, body):
        self.may_erase = phone if status == 410 else None
        holds = lambda: phone.state and (phone.rows(), phone.queue())
        before = holds()
        await self.phone_does(phone, lambda: phone.receive(request, status, body))
        self.may_erase = None
        if status == 401:
            check(holds() == before, "nothing_is_erased_by_itself", "at a 401")

    async def step_drop_request(self):
        if self.flying:
            self.flying.pop(self.random.randrange(len(self.flying)))
            self.counts["requests lost"] += 1

    async def step_duplicate(self):
        if self.sent:
            self.flying.append((self.random.choice(self.phones), self.random.choice(self.sent[-10:])))
            self.counts["requests duplicated"] += 1

    async def step_give_up(self):
        phone = self.pick(lambda phone: phone.waiting)
        if phone:
            phone.give_up()
            self.counts["timeouts"] += 1

    # -- the phones --------------------------------------------------------------------------------------------------

    def pick(self, condition):
        return self.random.choice([phone for phone in self.phones if condition(phone)] or [None])

    async def phone_does(self, phone, work):
        """Runs one step of a phone, and sometimes kills it in the middle."""
        if self.random.random() < self.kill:
            left = self.random.randint(1, 3)

            def checkpoint():
                nonlocal left
                left -= 1
                if left == 0:
                    raise Killed

            phone.checkpoint = checkpoint
        try:
            work()
        except Killed:
            self.counts["kills inside a step"] += 1
            phone.restart()
        finally:
            phone.checkpoint = lambda: None

    async def step_restart(self):
        self.random.choice(self.phones).restart()
        self.counts["kills between steps"] += 1

    async def step_sign_in(self):
        phone = self.random.choice(self.phones)
        state = phone.state
        person = state["appleSub"] if state and self.random.random() < 0.8 else self.random.choice(PEOPLE)
        await self.sign_in(phone, person)

    async def sign_in(self, phone, person):
        hint = phone.local_user(person)
        status, answer = await self.server.sign_in(proof(person), hint)
        check(status == 200, "always_an_answer", answer)
        user, truth = answer["userId"], self.truth
        if truth.owner.get(person) != user:
            check(person not in truth.owner, "one_account_for_one_person", person)
            check(user not in truth.deleted, "nothing_after_deletion", "the id of a deleted account came back")
            truth.owner[person] = user
            truth.accounts[user] = Account()
            truth.photos[user] = set()
            truth.remember(user)
            self.counts["accounts made"] += 1
        self.session_of[user] = answer["token"]
        self.trace(self.clock, phone.name, "signs in", person, user)
        state = phone.state
        old, queue = state and state["userId"], phone.queue() if state else []
        before = state and phone.rows()
        if hint:
            expected = "erase" if old == user or old in truth.deleted - truth.forgotten else "keep"
            if truth.linked.get(old) == user:
                expected = "move"
            check(answer["localCopy"] == expected, "local_copy_is_true", (answer["localCopy"], expected))
        kills = self.counts["kills inside a step"]
        self.may_erase = phone if old not in (None, user) and not queue else None
        await self.phone_does(phone, lambda: phone.signed_in(person, answer))
        self.may_erase = None
        if state and old != user and phone.token is None and kills == self.counts["kills inside a step"]:
            check(queue or answer["localCopy"] == "keep", "local_copy_is_true", "nothing to ask about")
            check(phone.rows() == before and phone.queue() == queue, "nothing_is_erased_by_itself", "the phone asks")
            check(answer["localCopy"] != "move", "local_copy_is_true", "a move does not ask")
            self.counts["phones that asked about unsent changes" if answer["localCopy"] != "keep" else "phones that kept a copy nobody knows"] += 1
            if self.random.random() < 0.5 or self.clock == "drain":
                self.may_erase = phone
                phone.erase()
                self.may_erase = None
                await self.sign_in(phone, person)
        elif state and old == user:
            check(phone.rows() == before and phone.queue() == queue, "nothing_is_erased_by_itself", "signing in again")

    async def step_sign_out(self):
        phone = self.pick(lambda phone: phone.state)
        if phone:
            if phone.token and self.random.random() > self.loss:
                await self.server.sign_out(phone.token)
                user = phone.state["userId"]
                if self.session_of.get(user) == phone.token:
                    del self.session_of[user]
            self.may_erase = phone
            phone.erase()
            self.may_erase = None
            self.counts["sign-outs"] += 1

    async def step_copy_file(self):
        phone = self.pick(lambda phone: phone.is_ready)
        if phone:
            target = phone.path.with_suffix(f".copy{len(phone.old_copies)}")
            shutil.copy(phone.path, target)
            phone.old_copies.append((target, phone.state["userId"]))

    async def step_old_file(self):
        """The phone gets an old copy of its database back: old rows, and a queue that was partly sent."""
        phone = self.pick(lambda phone: phone.old_copies)
        if not phone:
            return
        path, user = self.random.choice(phone.old_copies)
        for item in phone.queue() if phone.state else []:
            self.truth.fates[item["id"]].add("discarded")
        phone.db.close()
        shutil.copy(path, phone.path)
        phone.open()
        if self.random.random() < 0.5:
            phone.token = None  # otherwise the Keychain is newer than the file, and may be of another account
        self.counts["old database files"] += 1
        self.trace(self.clock, phone.name, "gets an old file", phone.state["knownRevision"], [i["id"] for i in phone.queue()])

    # -- the server --------------------------------------------------------------------------------------------------

    async def step_backup(self):
        async with self.pool.acquire() as db:
            tables = {table: await db.fetch(f"SELECT * FROM {table}") for table in STORED}
        self.backups.append((tables, copy.deepcopy(self.truth.accounts), copy.deepcopy(self.truth.photos), self.truth.epoch))

    async def step_night(self):
        await self.server.every_night()
        async with self.pool.acquire() as db:
            await self.server.photos.sweep({row["id"] for row in await db.fetch("SELECT id FROM recipe_images")})

    async def step_link(self):
        """An imported account gets the identity of somebody who signed in and sent nothing yet."""
        fresh = [person for person, user in self.truth.owner.items() if self.truth.accounts[user].revision == 0
                 and self.truth.accounts[user].touched and not self.truth.photos[user]]
        if fresh:
            await self.link(self.random.choice(fresh))

    async def link(self, person):
        truth, source, target = self.truth, self.truth.owner[person], str(self.new_uuid())
        if truth.accounts[source].revision or truth.photos[source]:
            return
        product = {**self.new_food(empty_rows()), "id": str(self.new_uuid())}
        body = {**empty_change(), "inserts": {
            "foods": [product], "weights": [{"day": self.day(), "kg": 81.5}],
            "dailyTargets": [{"firstDay": "2026-01-01", "kcal": 1999, "proteinG": 1.0, "fatG": 2.0, "carbsG": 3.0}],
            "diaryEntries": [{"id": str(self.new_uuid()), "day": self.day(), "meal": "lunch", "foodId": product["id"],
                              "recipeId": None, **self.eaten(product, 100.0), "createdAt": self.moment()}]}}
        await self.act_onboarding(None, empty_rows(), profile := empty_change())
        body["inserts"]["profiles"] = [{**profile["inserts"]["profiles"][0], "displayName": "Imported"}]
        truth.imports[target] = body
        async with self.pool.acquire() as db:
            await self.import_again(db, target)
            truth.accounts[target], truth.photos[target] = Account(), set()
            truth.committed(target, f"import {target}", body, 1, truth.epoch)
            check(await link(db, uuid.UUID(source), uuid.UUID(target), lambda text, answer: True), "the link", "")
        truth.owner[person], truth.linked[source] = target, target
        truth.deleted.add(source)
        del truth.accounts[source], truth.photos[source]
        self.session_of.pop(source, None)
        self.counts["links"] += 1
        self.trace(self.clock, "operator links", person, source, "to", target)

    async def import_again(self, db, target):
        async with db.transaction():
            await db.execute("INSERT INTO users (id) VALUES ($1)", uuid.UUID(target))
            await db.execute("INSERT INTO imported_accounts (user_id, firebase_uid, revision) VALUES ($1::uuid, $1::text, 1)", target)
            body = json.loads(json.dumps(self.truth.imports[target]), parse_float=Decimal)
            await self.server._apply(db, uuid.UUID(target), body, OLDEST)
            await self.server.raise_revision(db, uuid.UUID(target))

    async def step_restore(self):
        """restore.sh with an older backup, and then what the operator repeats by hand: deletions and links."""
        if not self.backups:
            return
        tables, accounts, photos, epoch = self.random.choice(self.backups[-6:])
        truth = self.truth
        truth.accounts, truth.photos = copy.deepcopy(accounts), copy.deepcopy(photos)
        linked = {person: user for person, user in truth.owner.items() if user in truth.imports}
        async with self.pool.acquire() as db:
            async with db.transaction():
                await db.execute("SET LOCAL session_replication_role = replica")
                for table in STORED:
                    await db.execute(f"DELETE FROM {table}")
                    if tables[table]:
                        marks = ", ".join(f"${n + 1}" for n in range(len(tables[table][0])))
                        await db.executemany(f"INSERT INTO {table} VALUES ({marks})", [tuple(r) for r in tables[table]])
                await db.execute("UPDATE server_state SET epoch = $1", uuid.UUID(epoch))
            for user in linked.values():
                if user not in truth.accounts:  # IMPORT of restore.sh
                    await self.import_again(db, user)
                    truth.accounts[user], truth.photos[user] = account, _ = Account(), set()
                    account.apply(truth.imports[user])
                    account.revision, account.applied = 1, {f"import {user}": (epoch, 1)}
                    truth.past.setdefault((user, epoch, 1), (account.rows, dict(account.applied)))
                    self.counts["imports repeated after a restore"] += 1
            await restored(db, self.server, new_id=self.new_uuid)
            truth.epoch = str(await db.fetchval("SELECT epoch FROM server_state"))
            for user, account in truth.accounts.items():
                account.touched = False
                truth.remember(user)
            self.session_of.clear()
            await self.by_hand(db, linked)
            await sweep(db, self.server)
            owner = {row["apple_sub"]: str(row["id"]) for row in await db.fetch("SELECT id, apple_sub FROM users WHERE apple_sub IS NOT NULL")}
            links = {str(row["source_id"]) for row in await db.fetch("SELECT source_id FROM account_links")}
            known = {str(row["user_id"]) for row in await db.fetch("SELECT user_id FROM deleted_accounts")}
        truth.linked = {source: target for source, target in truth.linked.items() if source in links}
        truth.forgotten = truth.deleted - known
        # An account that is younger than the backup is lost, and one that an earlier restore lost may be back.
        self.counts["accounts lost by a restore"] += len(set(truth.owner.values()) - truth.accounts.keys())
        truth.owner = owner
        self.counts["restores"] += 1
        self.trace(self.clock, "server restored", {u: a.revision for u, a in truth.accounts.items()}, truth.epoch)

    async def by_hand(self, db, linked):
        truth = self.truth
        lost = {person: user for person, user in linked.items()
                if not await db.fetchval("SELECT apple_sub IS NOT NULL FROM users WHERE id = $1", uuid.UUID(user))}

        async def erase(user):
            await db.fetch("SELECT erase_account($1)", uuid.UUID(user))
            truth.accounts.pop(user, None)
            truth.photos.pop(user, None)
        for user in sorted(truth.accounts.keys() & truth.deleted):
            if truth.linked.get(user) not in lost.values():
                await erase(user)
                self.counts["deletions repeated by hand"] += 1
        for person, target in lost.items():
            for _ in range(2):
                _, answer = await self.server.sign_in(proof(person))
                source = answer["userId"]
                try:
                    await link(db, uuid.UUID(source), uuid.UUID(target), lambda text, answer: True)
                except LinkRefused:     # the backup is from when that account still had a photo: it goes, and once more
                    truth.deleted.add(source)
                    await erase(source)
                    continue
                break
            truth.accounts.pop(source, None)
            truth.photos.pop(source, None)
            truth.deleted.add(source)
            truth.linked[source] = target
            self.counts["links repeated by hand"] += 1

    async def step_server_write(self):
        """A repair or a second import: rows change on the server without any phone."""
        if not self.truth.owner:
            return
        user = self.random.choice(list(self.truth.owner.values()))
        account, body = self.truth.accounts[user], empty_change()
        rows = account.rows
        if rows["foods"]:
            food = self.random.choice(list(rows["foods"].values()))
            body["updates"]["foods"] = [{"id": food["id"], "name": f"Repaired {self.clock}"}]
        if rows["diaryEntries"] and self.random.random() < 0.6:
            body["deletes"]["diaryEntries"] = [self.random.choice(list(rows["diaryEntries"]))]
        if rows["weights"] and self.random.random() < 0.3:
            body["deletes"]["weights"] = [self.random.choice(list(rows["weights"]))]
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", uuid.UUID(user))
            for food in body["updates"].get("foods", []):
                await db.execute("UPDATE foods SET name = $3 WHERE user_id = $1 AND id = $2",
                                 uuid.UUID(user), uuid.UUID(food["id"]), food["name"])
            for key in body["deletes"].get("diaryEntries", []):
                await db.execute("DELETE FROM diary_entries WHERE user_id = $1 AND id = $2", uuid.UUID(user), uuid.UUID(key))
            for key in body["deletes"].get("weights", []):
                await db.execute("DELETE FROM weights WHERE user_id = $1 AND day = $2", uuid.UUID(user), date.fromisoformat(key))
            revision = await self.server.raise_revision(db, uuid.UUID(user))
        self.truth.committed(user, f"server write {self.clock}", body, revision or 0, self.truth.epoch)
        self.counts["server writes"] += 1

    async def step_delete_account(self):
        phone = self.pick(lambda phone: phone.token and phone.is_ready)
        if not phone:
            return
        user = phone.state["userId"]
        if self.random.random() < 0.4:  # the sign-in was long ago
            async with self.pool.acquire() as db:
                await db.execute("UPDATE sessions SET signed_in_at = now() - interval '11 minutes' WHERE user_id = $1", uuid.UUID(user))
            status, answer = await self.server.delete_account(phone.token)
            check(status in (401, 410), "a_deletion_needs_a_recent_sign_in", status)
            stranger, _ = await self.server.confirm(phone.token, proof("somebody else"))
            check(stranger in (401, 409, 410), "a_deletion_needs_a_recent_sign_in", "confirmed by somebody else")
            status, _ = await self.server.confirm(phone.token, proof(phone.state["appleSub"]))
            check((status == 200) == (self.session_of.get(user) == phone.token), "one_session", f"confirm {status}")
            self.counts["deletions that had to be confirmed"] += 1
        status, _ = await self.server.delete_account(phone.token)
        if status == 200:
            check(self.session_of.get(user) == phone.token, "one_session", "a replaced phone deleted the account")
            self.truth.deleted.add(user)
            del self.truth.accounts[user], self.truth.photos[user], self.session_of[user]
            self.truth.owner = {person: owner for person, owner in self.truth.owner.items() if owner != user}
            self.counts["accounts deleted"] += 1
            self.trace(self.clock, phone.name, "deletes the account", user)
            if self.random.random() < 0.5:  # otherwise the answer was lost, and the phone learns it from a 410
                self.may_erase = phone
                phone.erase()
                self.may_erase = None

    async def step_photo_delete(self):
        """Any photo, also one of another user: a request names only the id."""
        phone = self.pick(lambda phone: phone.token and phone.is_ready)
        everybodys = sorted(photo for photos in self.truth.photos.values() for photo in photos)
        if phone and everybodys:
            user, photo = phone.state["userId"], self.random.choice(everybodys)
            shown = sorted({row["photoId"] for row in phone.rows()["recipes"].values()} & self.truth.photos.get(user, set()))
            if shown and self.random.random() < 0.5:
                photo = self.random.choice(shown)
            file = self.server.photos.folder / f"{photo}.jpg"
            there = file.exists()       # not after a restore that brought only the row back
            status, _ = await self.server.delete_photo(phone.token, photo)
            check(file.exists() == there or status == 200 and photo in self.truth.photos[user], "photos_of_everybody",
                  f"a file is gone and its row is not: {status}")
            if status in (200, 409) and photo in self.truth.photos[user]:
                shown = any(row["photoId"] == photo for row in self.truth.accounts[user].rows["recipes"].values())
                check(shown == (status == 409), "a_photo_in_use_stays", (shown, status))
                if status == 200:
                    self.truth.photos[user].remove(photo)
            self.counts[f"photo delete {status}"] += 1
            await self.check_photos()

    async def check_photos(self):
        """The rows are what was uploaded and not deleted, each with its owner, and no file is without a row."""
        async with self.pool.acquire() as db:
            rows = {row["id"]: str(row["user_id"]) for row in await db.fetch("SELECT id, user_id FROM recipe_images")}
        expected = {photo: user for user, photos in self.truth.photos.items() for photo in photos}
        check(rows == expected, "photos_of_everybody", (rows.keys() ^ expected.keys()))
        files = {path.stem for path in self.server.photos.folder.glob("*.jpg")}
        store = self.server.photos
        aside = {path.stem for folder in (store.aside, store.deleting) for path in folder.iterdir()}
        check(files <= rows.keys() and not aside & rows.keys(), "photos_of_everybody", "a file without a row, or a row whose file is aside")

    # -- the user ----------------------------------------------------------------------------------------------------

    async def step_act(self):
        if phone := self.pick(lambda phone: phone.is_ready):
            await self.act(phone)

    async def act(self, phone):
        self.acting = phone.state["userId"]
        rows, body = phone.rows(), empty_change()
        name = "onboarding" if not rows["profiles"] else self.random.choice([
            "cart", "cart", "cart", "edit_entry", "rename", "correct", "correct_past", "recipe", "edit_recipe",
            "delete_entry", "delete_food", "delete_recipe", "weight", "target", "plan", "serving", "swap"])
        await getattr(self, "act_" + name)(phone, rows, body)
        if self.random.random() < self.refusals:
            self.spoil(body)
        # Also a change that was built on such a value, which is still in the queue.
        written = [(table, row) for section in ("inserts", "updates") for table, rows in body[section].items() for row in rows]
        bad = any(row.get(column) == value for name, column, value in BAD_VALUES for table, row in written if table == name) \
            or any((row.get("kcal") or 0) < 0 for _, row in written)
        if any(body.values()):
            change_id = str(self.new_uuid())
            if bad:
                self.spoiled.add(change_id)
            self.counts["action " + name] += 1
            self.trace(self.clock, phone.name, name, change_id, json.dumps(body)[:300])
            await self.phone_does(phone, lambda: phone.save(change_id, name, body))

    def spoil(self, body):
        """Something only the server refuses, as if the app had a bug."""
        for table, column, value in BAD_VALUES:
            for section in ("inserts", "updates"):
                for row in body[section].get(table, []):
                    if column in row:
                        row[column] = value
                        return

    def number(self, low, high, digits=3):
        return round(self.random.uniform(low, high), digits)

    def moment(self):
        return f"2026-12-23T10:{self.clock // 60 % 60:02}:{self.clock % 60:02}.{self.random.randrange(1000):03}Z"

    def day(self):
        return str(TODAY - timedelta(days=self.random.randrange(-1, 5)))

    def new_id(self, rows, table):
        """Sometimes an id that another user has too: the key is (userId, id)."""
        others = [key for account in self.truth.accounts.values() for key in account.rows[table]
                  if key not in rows[table] and key not in self.borrowed]
        if others and self.random.random() < 0.05 and self.user_of(others[-1], table) != self.acting:
            self.borrowed.add(others[-1])
            return others[-1]
        return str(self.new_uuid())

    def user_of(self, key, table):
        return next(user for user, account in self.truth.accounts.items() if key in account.rows[table])

    def nutrition(self):
        known = self.random.random() < 0.8
        return {"kcalPer100": self.number(0, 900),
                **{f"{name}Per100": self.number(0, 99) if known else None for name in ("protein", "fat", "carbs")}}

    def new_food(self, rows, in_library=True):
        number = self.random.randrange(8)
        return {"id": self.new_id(rows, "foods"), "inLibrary": in_library, "name": f"Food {self.clock}",
                "brand": self.random.choice([None, "Brand"]), "source": self.random.choice(["zakaz", "user_created", None]),
                "catalogSlug": self.random.choice([None, f"zakaz:{number}"]), "hasImage": False, "emoji": None,
                "barcode": self.random.choice([None, f"{number:014}"]), "isLiquid": False, **self.nutrition(),
                "servingG": None, "packageG": 500.0, "lastUsedInRecipeAt": None if in_library else self.moment(),
                "createdAt": self.moment()}

    def eaten(self, food, grams):
        scale = lambda value: None if value is None else round(value * grams / 100, 3)
        return {"grams": grams, "kcal": scale(food["kcalPer100"]), "proteinG": scale(food["proteinPer100"]),
                "fatG": scale(food["fatPer100"]), "carbsG": scale(food["carbsPer100"])}

    def some(self, table):
        return self.random.choice(list(table.values())) if table else None

    async def act_onboarding(self, phone, rows, body):
        body["inserts"]["profiles"] = [{
            "displayName": "Test", "sex": "female", "dateOfBirth": "1990-05-05", "heightCm": 170.5,
            "activity": "light", "goal": "lose", "targetWeightKg": 60.0, "pacePercent": 15, "manualKcal": None,
            "manualProteinG": None, "manualFatG": None, "manualCarbsG": None}]
        await self.act_weight(phone, rows, body)
        await self.act_target(phone, rows, body)

    async def act_cart(self, phone, rows, body):
        library = {key: food for key, food in rows["foods"].items() if food["inLibrary"]}
        for _ in range(self.random.randint(1, 4)):
            food, recipe, grams = self.some(library), None, self.number(1, 500, 1)
            if food is None or self.random.random() < 0.5:
                food = self.new_food({**rows, "foods": {**rows["foods"], **library}})
                same = [f for f in library.values() for c in ("barcode", "catalogSlug") if f[c] and f[c] == food[c]]
                if same and self.random.random() < 0.8:  # the app looks first; the phone must stand it when it did not
                    food = same[0]
                else:
                    body["inserts"].setdefault("foods", []).append(food)
                    library[food["id"]] = food
            values = self.eaten(food, grams)
            if self.random.random() < 0.2:
                recipe = self.some({k: r for k, r in rows["recipes"].items() if r["inLibrary"]})
            body["inserts"].setdefault("diaryEntries", []).append({
                "id": self.new_id(rows, "diaryEntries"), "day": self.day(), "meal": self.random.choice(["lunch", "snacks"]),
                "foodId": None if recipe else food["id"], "recipeId": recipe["id"] if recipe else None, **values,
                "createdAt": self.moment()})

    async def act_edit_entry(self, phone, rows, body):
        if entry := self.some(rows["diaryEntries"]):
            food = rows["foods"].get(entry["foodId"])
            body["updates"]["diaryEntries"] = [{"id": entry["id"], "meal": self.random.choice(["breakfast", "dinner"]),
                                                 **(self.eaten(food, self.number(1, 500, 1)) if food else {})}]

    async def act_rename(self, phone, rows, body):
        if food := self.some(rows["foods"]):
            body["updates"]["foods"] = [{"id": food["id"], "name": f"Renamed {self.clock}", "brand": None}]

    async def act_serving(self, phone, rows, body):
        if food := self.some(rows["foods"]):
            body["updates"]["foods"] = [{"id": food["id"], "servingG": self.random.choice([None, 30.5])}]

    async def act_correct(self, phone, rows, body):
        if food := self.some(rows["foods"]):
            body["updates"]["foods"] = [{"id": food["id"], **self.nutrition(), "isLiquid": True}]

    async def act_correct_past(self, phone, rows, body):
        await self.act_correct(phone, rows, body)
        for food in body["updates"].get("foods", []):
            entries = [{"id": e["id"], **self.eaten(food, e["grams"])} for e in rows["diaryEntries"].values()
                       if e["foodId"] == food["id"]]
            if entries:
                body["updates"]["diaryEntries"] = entries

    async def ingredients(self, rows, body):
        chosen = []
        for _ in range(self.random.randint(1, 4)):
            food = self.some(rows["foods"])
            if food is None or self.random.random() < 0.3:
                food = self.new_food(rows, in_library=False)
                body["inserts"].setdefault("foods", []).append(food)
            chosen.append({"id": str(self.new_uuid()), "foodId": food["id"], "grams": self.number(1, 900, 1)})
        return chosen

    async def photo(self, phone):
        if self.random.random() < 0.4 and phone.token:
            status, answer = await self.server.add_photo(phone.token)
            if status == 200:
                self.truth.photos[phone.state["userId"]].add(answer["id"])
                return answer["id"]

    async def act_recipe(self, phone, rows, body):
        body["inserts"]["recipes"] = [{
            "id": self.new_id(rows, "recipes"), "inLibrary": True, "name": f"Recipe {self.clock}", "description": None,
            "emoji": None, "photoId": await self.photo(phone), "isLiquid": False, "cookedWeightG": None,
            "createdAt": self.moment(), "ingredients": await self.ingredients(rows, body)}]

    async def act_edit_recipe(self, phone, rows, body):
        if recipe := self.some(rows["recipes"]):
            change = {"id": recipe["id"], "cookedWeightG": self.number(1, 5000, 1)}
            if self.random.random() < 0.7:
                change["ingredients"] = await self.ingredients(rows, body)
            if self.random.random() < 0.3:
                change["photoId"] = await self.photo(phone)
            body["updates"]["recipes"] = [change]

    async def act_delete_entry(self, phone, rows, body):
        if entry := self.some(rows["diaryEntries"]):
            body["deletes"]["diaryEntries"] = [entry["id"]]

    async def act_delete_food(self, phone, rows, body):
        if food := self.some(rows["foods"]):
            body["deletes"]["foods"] = [food["id"]]

    async def act_delete_recipe(self, phone, rows, body):
        if recipe := self.some(rows["recipes"]):
            body["deletes"]["recipes"] = [recipe["id"]]

    async def act_swap(self, phone, rows, body):
        """Take a product out and add another one with the same barcode, in one change."""
        food = self.some({k: f for k, f in rows["foods"].items() if f["inLibrary"] and (f["barcode"] or f["catalogSlug"])})
        if food:
            body["deletes"]["foods"] = [food["id"]]
            body["inserts"]["foods"] = [{**self.new_food(rows), "barcode": food["barcode"], "catalogSlug": food["catalogSlug"]}]

    async def act_weight(self, phone, rows, body):
        body["inserts"]["weights"] = [{"day": self.day(), "kg": self.number(50, 90, 1)}]

    async def act_target(self, phone, rows, body):
        body["inserts"]["dailyTargets"] = [{"firstDay": self.day(), "kcal": self.random.randint(1200, 3000),
                                             "proteinG": 100.0, "fatG": 60.5, "carbsG": self.number(100, 300)}]

    async def act_plan(self, phone, rows, body):
        manual = self.random.random() < 0.5
        body["updates"]["profiles"] = [{
            "goal": "maintain", "targetWeightKg": None, "pacePercent": None, "manualKcal": 2000 if manual else None,
            "manualProteinG": 120.0 if manual else None, "manualFatG": 70.0 if manual else None,
            "manualCarbsG": 200.5 if manual else None}]
        await self.act_target(phone, rows, body)

    # -- the end -----------------------------------------------------------------------------------------------------

    async def finish(self):
        """The network is good again. Late requests arrive, every phone signs in once more and sends what it has."""
        self.clock = "drain"
        self.check_known_revisions()
        self.random.shuffle(self.flying)
        for _, request in self.flying:
            await self.ask_server(request)
        self.flying.clear()
        phones = [phone for phone in self.phones if phone.state]
        self.random.shuffle(phones)
        signed_in = [p for p in phones if p.token and self.session_of.get(p.state["userId"]) == p.token]
        for phone in signed_in + phones + phones:  # twice: the last one of an account sees what the others sent
            if phone.state is None:
                continue
            if phone not in signed_in or phone.token is None:
                await self.sign_in(phone, phone.state["appleSub"])
            await self.drain(phone)
        self.check_known_revisions()
        await self.check_server()
        self.check_fates()
        await self.check_repeats()
        await self.check_deleted()
        await self.check_photos()

    async def drain(self, phone):
        if phone.token is None:
            return
        phone.waiting = None
        for _ in range(3 * len(phone.queue()) + 12):
            request = phone.next_request()
            if request is None:
                break
            self.sent.append(request)
            status, body = await self.ask_server(request)
            await self.phone_receives(phone, request, status, body)
            if status == 204 and not phone.queue():
                break
        else:
            raise Broken(f"queue_is_never_blocked: {phone.name} still has {len(phone.queue())} changes, {status} {body}")
        if phone.token and self.session_of.get(phone.state["userId"]) == phone.token:
            account = self.truth.accounts[phone.state["userId"]]
            expected = account.rows
            check(phone.rows() == expected, "phone_equals_server", (phone.name, difference(phone.rows(), expected)))

    async def server_rows(self, user):
        async with self.pool.acquire() as db:
            row = await db.fetchrow("SELECT id, revision, lineage FROM users WHERE id = $1", uuid.UUID(user))
            session = Session(row["id"], row["revision"], json.loads(row["lineage"]))
            data = json.loads(json.dumps((await self.server._dataset(db, session, self.truth.epoch))["data"]))
        return row["revision"], {table: {key_of(table, row): row for row in data[table]} for table in INSERT_ORDER}

    async def check_server(self):
        for user, account in self.truth.accounts.items():
            revision, rows = await self.server_rows(user)
            check(rows == account.rows, "server_equals_accepted_changes", difference(rows, account.rows))
            check(revision == account.revision, "revision_goes_up", (revision, account.revision))

    def check_fates(self):
        waiting = {item["id"] for phone in self.phones if phone.state for item in phone.queue()}
        for change_id, (user, _) in self.truth.saved.items():
            fates = self.truth.fates[change_id]
            check(fates or change_id in waiting, "no_change_disappears", change_id)
            if "accepted" in fates:
                check("applied" in fates, "accepted_means_applied", change_id)

    async def check_repeats(self):
        """Every request ever sent, sent again in any order, changes nothing."""
        before = {user: await self.server_rows(user) for user in self.truth.accounts}
        for request in self.random.sample(self.sent, min(len(self.sent), 40)):
            user = user_in(request["token"])
            if self.truth.fates.get(request.get("id")) == {"discarded"}:
                continue  # it never arrived, and its phone signed out: arriving now would be its first time
            if user in self.session_of and self.random.random() < 0.5 and (
                    request["kind"] == "change" and self.truth.accounts.get(user)
                    and request["id"] in self.truth.accounts[user].applied):
                request = {**request, "token": self.session_of[user]}
            status, _ = await self.ask_server(request)
        for user, (revision, rows) in before.items():
            again = await self.server_rows(user)
            check(again == (revision, rows), "repeats_change_nothing", user)

    async def check_deleted(self):
        async with self.pool.acquire() as db:
            for user in self.truth.deleted:
                for table in STORED:
                    if table in ("account_links", "deleted_accounts"):
                        continue  # random ids, kept on purpose
                    column = "id" if table == "users" else "user_id"
                    left = await db.fetchval(f"SELECT count(*) FROM {table} WHERE {column} = $1", uuid.UUID(user))
                    check(left == 0, "nothing_after_deletion", table)


# -- running many seeds --------------------------------------------------------------------------------------------------

async def run_seeds(url, seeds, steps, trace=False):
    """The failures as (seed, what), and how often everything happened."""
    failures, counts = [], collections.Counter()
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    services = await service_pool(url, min_size=1, max_size=2)
    with tempfile.TemporaryDirectory() as folder:
        for seed in seeds:
            length = steps * 10 if seed % 50 == 49 else steps
            world = World(seed, pool, services, pathlib.Path(folder), length, trace=trace)
            try:
                await world.run()
            except Broken as error:
                failures.append((seed, str(error)[:600]))
            except (asyncpg.PostgresConnectionError, OSError, asyncpg.InterfaceError):
                raise  # it says nothing about the code
            except Exception as error:
                # Wrong SQL is a mistake of this code and not a finding. A phone without tables is one: it used them after
                # its copy was erased.
                if trace or isinstance(error, sqlite3.OperationalError) and "no such table" not in str(error):
                    raise
                failures.append((seed, f"crash: {type(error).__name__} {error}"[:600]))
            counts += world.counts
            counts["steps"] += length
            counts["runs"] += 1
            for phone in world.phones:
                phone.db.close()
            for path in pathlib.Path(folder).iterdir():
                shutil.rmtree(path) if path.is_dir() else path.unlink()
    await pool.close()
    await services.close()
    return failures, counts
