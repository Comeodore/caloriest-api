"""The phone side of the sync protocol, on the standard sqlite3: the reference for the app. app/sync.py lists the
requests and the answers.

One rule holds at every moment, a kill included: the rows on the phone are the server's rows at `knownRevision`, with
the queue applied on top, in order. Everything below keeps it. A second one: unsent changes are never erased without
the user. Only `erase` drops them, and only a sign-out or the deletion of the account calls it with a queue.

The phone does one request at a time. All that must survive a kill is in the SQLite file; `step` and `waiting` are not
in it, because after a restart the server's answer to the next request leads to the same place.
"""
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager

from app.tables import (ADDED, ADDED_TABLES, COLUMNS, COMPUTED, CONTRACT, DELETE_ORDER, INSERT_ORDER, KEY, REMOVED, REPLACED_BY_INSERT,
                        computed, known_fields, known_tables, upgraded)

SCHEMA = """
CREATE TABLE syncState (
    singleton      INTEGER PRIMARY KEY DEFAULT 1 CHECK (singleton = 1),
    userId        TEXT NOT NULL,
    appleSub      TEXT NOT NULL,
    epoch          TEXT,                        -- NULL: nothing was downloaded yet
    knownRevision INTEGER,
    lineage        TEXT NOT NULL DEFAULT '{}',  -- states of earlier epochs that this copy contains
    moving         INTEGER NOT NULL DEFAULT 0,  -- the queue was made for another account that was linked to this one
    contract       INTEGER NOT NULL,            -- the version of tables.py that this file is in
    outdated       INTEGER NOT NULL DEFAULT 0   -- the app was updated: download everything once
);
CREATE TABLE pendingChanges (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    id       TEXT NOT NULL UNIQUE,
    subject  TEXT NOT NULL,                     -- which "it was undone" message to show
    body     TEXT NOT NULL,                     -- inserts, updates, deletes
    before   TEXT NOT NULL                      -- the rows it changed, as they were: [table, key, row or null]
);
CREATE TABLE foods (
    id TEXT PRIMARY KEY, inLibrary INTEGER, name TEXT, brand TEXT, source TEXT, catalogSlug TEXT, hasImage INTEGER,
    barcode TEXT, isLiquid INTEGER, kcalPer100 REAL, proteinPer100 REAL, fatPer100 REAL,
    carbsPer100 REAL, servingG REAL, packageG REAL, lastUsedInRecipeAt TEXT, createdAt TEXT
);
CREATE UNIQUE INDEX foods_library_barcode_key ON foods (barcode) WHERE inLibrary AND barcode IS NOT NULL;
CREATE UNIQUE INDEX foods_library_slug_key ON foods (catalogSlug) WHERE inLibrary AND catalogSlug IS NOT NULL;
CREATE TABLE recipes (
    id TEXT PRIMARY KEY, inLibrary INTEGER, name TEXT, description TEXT, photoId TEXT, isLiquid INTEGER,
    cookedWeightG REAL, createdAt TEXT, isReceived INTEGER, authorName TEXT
);
CREATE TABLE recipeIngredients (
    id       TEXT PRIMARY KEY,
    recipeId TEXT NOT NULL REFERENCES recipes (id) DEFERRABLE INITIALLY DEFERRED,
    position  INTEGER NOT NULL,
    foodId   TEXT NOT NULL REFERENCES foods (id) DEFERRABLE INITIALLY DEFERRED,
    grams     REAL NOT NULL,
    UNIQUE (recipeId, position)
);
CREATE INDEX recipe_ingredients_food_idx ON recipeIngredients (foodId);
CREATE TABLE profiles (
    singleton INTEGER PRIMARY KEY DEFAULT 1 CHECK (singleton = 1), displayName TEXT, sex TEXT, dateOfBirth TEXT,
    heightCm REAL, activity TEXT, goal TEXT, targetWeightKg REAL, pacePercent INTEGER, manualKcal INTEGER,
    manualProteinG REAL, manualFatG REAL, manualCarbsG REAL, calculatedForKg REAL
);
CREATE TABLE dailyTargets (firstDay TEXT PRIMARY KEY, kcal INTEGER, proteinG REAL, fatG REAL, carbsG REAL);
CREATE TABLE weights (day TEXT PRIMARY KEY, kg REAL);
CREATE TABLE measurements (
    day TEXT PRIMARY KEY, neckCm REAL, shouldersCm REAL, chestCm REAL, waistCm REAL, hipsCm REAL,
    bicepsLeftCm REAL, bicepsRightCm REAL, forearmLeftCm REAL, forearmRightCm REAL, wristLeftCm REAL, wristRightCm REAL,
    thighLeftCm REAL, thighRightCm REAL, calfLeftCm REAL, calfRightCm REAL
);
CREATE TABLE diaryEntries (
    id TEXT PRIMARY KEY, day TEXT, meal TEXT,
    foodId TEXT REFERENCES foods (id) DEFERRABLE INITIALLY DEFERRED,
    recipeId TEXT REFERENCES recipes (id) DEFERRABLE INITIALLY DEFERRED,
    grams REAL, kcal REAL, proteinG REAL, fatG REAL, carbsG REAL, createdAt TEXT
);
CREATE INDEX diary_entries_food_idx ON diaryEntries (foodId);
CREATE INDEX diary_entries_recipe_idx ON diaryEntries (recipeId);
"""


class Observer:
    """Called after the commit, except `rebased`."""

    def saved(self, phone, change_id, body): pass
    def accepted(self, phone, change_id): pass
    def refused(self, phone, change_id, subject, reason): pass
    def dropped(self, phone, change_id, subject): pass
    def renamed(self, phone, change_id, new_id): pass
    def discarded(self, phone, change_ids): pass
    def rebased(self, phone, change_id, before, after): pass
    def moved(self, phone, user_id, change_ids): pass


def makes(statement, table):
    return re.match(rf"\s*CREATE (TABLE {table}\b|(UNIQUE )?INDEX \w+ ON {table}\b)", statement)


class Phone:
    def __init__(self, path, observer=None, contract=CONTRACT):
        self.path = path
        self.contract = contract  # what the installed app was built for
        self.observer = observer or Observer()
        self.keychain = None  # survives a kill, is not in the database file
        self.checkpoint = lambda: None  # the simulator kills the phone here
        self.open()

    def open(self):
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.step = "send"
        self.adopt = None  # the epoch this phone goes over to with the next download or replace
        self.waiting = None
        self.stopped = None  # why the sync stands until the next start or sign-in; nothing is lost
        state = self.state
        if state and state["contract"] < self.contract:
            self._upgrade(state["contract"])

    def _upgrade(self, version):
        with self.transaction():
            for table, (since, _) in ADDED_TABLES.items():
                for statement in SCHEMA.split(";\n") if since > version else ():
                    if makes(statement, table):
                        self.db.execute(statement)
            for (table, field), (since, default) in [*ADDED.items(), *((key, (since, value)) for key, (since, _, value) in COMPUTED.items())]:
                if since > version:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
                    self.db.execute(f"UPDATE {table} SET {field} = ?", (default,))
            for (table, field), (gone, _) in REMOVED.items():
                if version < gone:
                    self.db.execute(f"ALTER TABLE {table} DROP COLUMN {field}")
            for item in self.queue():
                body = {section: {table: rows if section == "deletes" else [
                    new for row in rows if (new := upgraded(table, row, version, whole=section == "inserts")).keys() - {KEY[table]}]
                    for table, rows in tables.items()} for section, tables in item["body"].items()}
                before = [(table, key, row and upgraded(table, row, version, whole=True)) for table, key, row in item["before"]]
                self.db.execute("UPDATE pendingChanges SET body = ?, before = ? WHERE id = ?",
                                (json.dumps(body), json.dumps(before), item["id"]))
            self.db.execute("UPDATE syncState SET contract = ?, outdated = 1", (self.contract,))

    def restart(self):
        self.db.close()
        self.open()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.checkpoint()
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    @property
    def tables(self):
        return known_tables(self.contract)

    @property
    def token(self):
        """The Keychain may belong to another account than the file, after the file came back from an old copy."""
        state = self.state
        if self.keychain and state and uuid.UUID(self.keychain.split("_")[1]) == uuid.UUID(state["userId"]):
            return self.keychain
        return None

    @token.setter
    def token(self, token):
        self.keychain = token

    @property
    def state(self):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'syncState'").fetchone():
            return None
        row = self.db.execute("SELECT * FROM syncState").fetchone()
        return {**row, "lineage": json.loads(row["lineage"])}

    @property
    def is_ready(self):
        """False until the first download. "No profile" means onboarding only after it."""
        state = self.state
        return state is not None and state["knownRevision"] is not None

    def queue(self):
        return [{**row, "body": json.loads(row["body"]), "before": json.loads(row["before"])}
                for row in self.db.execute("SELECT * FROM pendingChanges ORDER BY position")]

    def rows(self):
        return {table: {key_of(table, row): row for row in self._read(table)} for table in self.tables}

    def save(self, change_id, subject, body):
        with self.transaction():
            body = self._fit(body, None)
            before = self._write(body)
            if not is_empty(body):
                self.db.execute("INSERT INTO pendingChanges (id, subject, body, before) VALUES (?, ?, ?, ?)",
                                (change_id, subject, json.dumps(body), json.dumps(before)))
        if not is_empty(body):
            self.observer.saved(self, change_id, body)
        self.checkpoint()

    def local_user(self, apple_sub):
        state = self.state
        if state and state["appleSub"] == apple_sub and state["epoch"]:
            return {"id": state["userId"]}
        return None

    def signed_in(self, apple_sub, answer):
        """Returns "ready", or why the phone stopped: it then has no session and changed nothing.
        "ask": it holds unsent changes of another account. The user signs in to that one, or drops them with `erase`.
        "keep": the server cannot say what became of the account of this copy, which may be the only one."""
        self.waiting, self.step, self.adopt, self.stopped = None, "send", None, None
        state = self.state
        user_id = answer["userId"]
        if state and state["userId"] != user_id:
            if answer["localCopy"] == "move":
                # The old account was empty on the server, so all that the phone holds of it is the queue: download the new
                # account, and apply the queue on top.
                with self.transaction():
                    self.db.execute("UPDATE syncState SET userId = ?, epoch = NULL, knownRevision = NULL,"
                                    " lineage = '{}', moving = 1", (user_id,))
                self.observer.moved(self, user_id, [item["id"] for item in self.queue()])
            elif answer["localCopy"] == "keep" or self.queue():
                self.token = None
                return "keep" if answer["localCopy"] == "keep" else "ask"
            else:
                self.erase()
        if self.state is None:
            with self.transaction():
                for statement in SCHEMA.split(";\n"):
                    if not any(makes(statement, table) for table in ADDED_TABLES if table not in self.tables):
                        self.db.execute(statement)
                for (table, field), (since, _) in ADDED.items():
                    if since > self.contract:
                        self.db.execute(f"ALTER TABLE {table} DROP COLUMN {field}")
                for (table, field), (gone, _) in REMOVED.items():
                    if self.contract < gone:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
                self.db.execute("INSERT INTO syncState (userId, appleSub, contract) VALUES (?, ?, ?)",
                                (user_id, apple_sub, self.contract))
        self.token = answer["token"]
        self.checkpoint()
        return "ready"

    def erase(self):
        self.token, self.waiting, self.step = None, None, "send"
        if self.state is None:
            return
        unsent = [item["id"] for item in self.queue()]
        with self.transaction():
            self.db.execute("PRAGMA defer_foreign_keys = ON")
            for (name,) in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
                self.db.execute(f"DROP TABLE {name}")
        self.observer.discarded(self, unsent)

    def next_request(self, refresh=False):
        state = self.state
        if self.token is None or state is None or self.stopped:
            return None
        request = {"token": self.token, "contract": self.contract}
        queue = self.queue()
        if self.step == "replace":
            mine = self._lineage(state)
            request |= {"kind": "replace",
                        "body": json.dumps({"epoch": self.adopt, "lineage": mine, "data": self.server_rows()})}
        elif self.step == "download" or state["outdated"]:
            known = None if self.adopt or state["outdated"] else state["knownRevision"]
            request |= {"kind": "data", "epoch": self.adopt or state["epoch"], "knownRevision": known}
        elif queue and state["epoch"]:
            head = queue[0]
            request |= {"kind": "change", "id": head["id"], "body": json.dumps(
                {"id": head["id"], "epoch": state["epoch"], "baseRevision": state["knownRevision"], **head["body"]})}
        else:
            known = None if refresh else state["knownRevision"]
            request |= {"kind": "data", "epoch": state["epoch"], "knownRevision": known}
        self.checkpoint()
        self.waiting = request
        return request

    def give_up(self):
        """The request may still be on its way: `receive` ignores an answer that comes later."""
        self.waiting = None

    def receive(self, request, status, answer):
        """A status that is not here changes nothing: a 5xx or no network is tried again later. A refused whole copy, an app
        that is too old and a server that is behind stop the sync: to repeat the request would change nothing, and to
        download instead would throw the only newer copy away."""
        if request is not self.waiting:
            return
        self.waiting = None
        code = answer.get("code") if answer else None
        if status == 200 and request["kind"] == "change":
            self._change_accepted(request["id"], answer["revision"])
        elif status == 200:
            self._take(answer)
        elif status == 204:
            self.step = "send"
        elif status == 409 and code == "stale":
            self.step, self.adopt = "download", None
        elif status == 409 and code == "epoch_changed":
            mine = self._lineage(self.state)
            # Ahead: this copy grew out of the restored one, and something was written since. Revision 0 is the empty
            # account: every copy grew out of it.
            holds_it = any(revision == 0 or mine.get(epoch, -1) >= revision
                           for epoch, revision in answer["restoredFrom"].items())
            is_ahead = holds_it and any(self.state["knownRevision"] > r for r in answer["restoredFrom"].values())
            self.step, self.adopt = "replace" if is_ahead else "download", answer["epoch"]
        elif status == 409 and code == "replace_not_allowed":
            self.step = "download"  # with the same `adopt`
        elif status in (413, 422) and request["kind"] == "change":
            self._change_refused(request["id"], (answer or {}).get("reason", "too_large"))
        elif status in (413, 422, 426) or code == "server_behind":
            self.stopped = (answer or {}).get("reason") or code or "too_large"
        elif status == 401:
            self.token = None
        elif status == 410:
            self.erase()
        self.checkpoint()

    def _change_accepted(self, change_id, revision):
        known = self.state["knownRevision"]
        if revision == known + 1:
            with self.transaction():
                self.db.execute("DELETE FROM pendingChanges WHERE id = ?", (change_id,))
                self.db.execute("UPDATE syncState SET knownRevision = ?", (revision,))
        elif revision <= known:
            self._replay(without=change_id, revives=True)  # the downloaded copy had it already
        else:
            self.step, self.adopt = "download", None
            return
        self.observer.accepted(self, change_id)

    def _change_refused(self, change_id, reason):
        head = self.queue()[0]
        recipes = [row for name in ("inserts", "updates") for row in head["body"][name].get("recipes", [])]
        if reason == "recipes_photo_fkey" and any(recipe.get("photoId") for recipe in recipes):
            for recipe in recipes:
                if "photoId" in recipe:
                    recipe["photoId"] = None
            # The photo was lost with a restore, the recipe was not. One id never names two contents on one base revision:
            # an old copy of this file would take the answer for the content it still has. The new id is made from the old
            # one, so that every copy of the file makes the same.
            new_id = str(uuid.uuid5(uuid.UUID(change_id), "without its photo"))
            self._replay(instead={change_id: (new_id, head["body"])})
            self.observer.renamed(self, change_id, new_id)
            return
        self._replay(without=change_id)
        self.observer.refused(self, change_id, head["subject"], reason)

    def _take(self, answer):
        self._replay(download=answer)
        self.step, self.adopt = "send", None

    def server_rows(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._undo(self.queue())
            return {table: self._read(table) for table in self.tables}
        finally:
            self.db.execute("ROLLBACK")

    def _replay(self, download=None, without=None, instead=None, revives=False):
        """A product that a later change needs may be gone from under it. It is brought back when the server removed it, after a
        download or a repeat (`revives`), and not when the server refused it."""
        dropped, own = [], set()
        with self.transaction():
            queue, old, moving = self.queue(), None, bool(download and self.state["moving"])
            self._undo(queue)
            if download or revives:
                # The rows of the server and the inserts of the queue, which may have been applied already. Not the edits and
                # deletions of other changes: a refused one must not take a good one with it, and a later one may delete what
                # this one needs.
                old = self.rows()
                for item in queue:
                    for table in ("foods", "recipes"):
                        for row in item["body"]["inserts"].get(table, []):
                            old[table].setdefault(row["id"], row)
            if download:
                self._load(download)
            for item in queue:
                if item["id"] == without:
                    self.db.execute("DELETE FROM pendingChanges WHERE id = ?", (item["id"],))
                    continue
                new_id, wanted = (instead or {}).get(item["id"], (item["id"], item["body"]))
                body = self._fit(self._beside(wanted, own) if moving else wanted, old)
                before = self._write(body)
                self.observer.rebased(self, item["id"], item["body"], body)
                if is_empty(body):
                    self.db.execute("DELETE FROM pendingChanges WHERE id = ?", (item["id"],))
                    dropped.append(item)
                else:
                    self.db.execute("UPDATE pendingChanges SET id = ?, body = ?, before = ? WHERE id = ?",
                                    (new_id, json.dumps(body), json.dumps(before), item["id"]))
        for item in dropped:
            self.observer.dropped(self, item["id"], item["subject"])

    def _beside(self, body, own):
        """A change made on an empty account, for an account that has data. What the account has wins: its profile with the
        plan and the targets, and its weight and its measurements of a day. `own`: what the queue itself brought, which its
        later changes may still replace or delete."""
        has_profile = ("profiles", "") not in own and self._get("profiles", "") is not None
        kept = empty_change()
        for section, tables in body.items():
            for table, rows in tables.items():
                if has_profile and table in ("profiles", "dailyTargets"):
                    continue
                if table in REPLACED_BY_INSERT:
                    key = (lambda row: row) if section == "deletes" else (lambda row: key_of(table, row))
                    if section == "inserts":
                        own |= {(table, key(row)) for row in rows if self._get(table, key(row)) is None}
                    rows = [row for row in rows if (table, key(row)) in own]
                if rows:
                    kept[section][table] = rows
        return kept

    def _load(self, download):
        for table in DELETE_ORDER + ["profiles"]:
            for row in self._read(table) if table in self.tables else ():
                self._delete(table, key_of(table, row))
        for table in self.tables:
            for row in download["data"][table]:
                self._put(table, row)
        self.db.execute("UPDATE syncState SET epoch = ?, knownRevision = ?, lineage = ?, moving = 0, outdated = 0",
                        (download["epoch"], download["revision"], json.dumps(download["lineage"])))

    def _undo(self, queue):
        for item in reversed(queue):
            for table, key, row in reversed(item["before"]):
                self._delete(table, key)
                if row is not None:
                    self._put(table, row)

    @staticmethod
    def _lineage(state):
        return {**state["lineage"], state["epoch"]: state["knownRevision"]} if state["epoch"] else {}

    def _fit(self, body, old):
        """What is left of a change on the rows the phone has now. The result can always be applied. On the rows it was made
        for, only two things can happen: a deleted product that something still uses is hidden instead, and a second library
        product with the same barcode or slug is saved hidden. `old`: the rows before a download, for a product or a recipe
        that the change needs and the server no longer has."""
        fit = empty_change()
        keep = lambda section, table, row: fit[section].setdefault(table, []).append(row)

        for table in DELETE_ORDER:  # recipes before foods: a deleted recipe releases its products
            for key in body["deletes"].get(table, []):
                row = self._get(table, key)
                if row is None:
                    continue
                if table not in ("foods", "recipes") or not self._is_used(table, key, body, fit):
                    keep("deletes", table, key)
                elif row["inLibrary"]:
                    keep("updates", table, {"id": key, "inLibrary": False})

        for table in INSERT_ORDER:
            for change in body["updates"].get(table, []):
                row = self._get(table, key_of(table, change))
                if row is None or not self._has_references(table, change, body, old, fit):
                    continue
                if table == "foods" and self._collides({**row, **change}, fit):
                    change = {**change, "inLibrary": False}
                keep("updates", table, change)
        if "foods" in fit["updates"]:
            fit["updates"]["foods"].sort(key=lambda row: row.get("inLibrary", True))  # what is hidden makes room

        for table in INSERT_ORDER:
            for row in body["inserts"].get(table, []):
                if table not in REPLACED_BY_INSERT and self._get(table, key_of(table, row)):
                    continue
                if not self._has_references(table, row, body, old, fit):
                    continue
                if table == "foods" and self._collides(row, fit):
                    row = {**row, "inLibrary": False}
                keep("inserts", table, row)
        return fit

    def _is_used(self, table, key, body, fit):
        column = "foodId" if table == "foods" else "recipeId"
        users = [("diaryEntries", row[0]) for row in
                 self.db.execute(f"SELECT id FROM diaryEntries WHERE {column} = ?", (key,))]
        if table == "foods":
            new_lists = {recipe["id"] for recipe in body["updates"].get("recipes", []) if "ingredients" in recipe}
            users += [("recipes", row[0]) for row in
                      self.db.execute("SELECT recipeId FROM recipeIngredients WHERE foodId = ?", (key,))
                      if row[0] not in new_lists]
        written = [(name, row) for section in ("updates", "inserts") for name in ("recipes", "diaryEntries")
                   for row in body[section].get(name, [])]
        return any(user not in fit["deletes"].get(name, []) for name, user in users) or any(
            ("foods" if column == "foodId" else "recipes", key) in references(name, row) for name, row in written)

    def _has_references(self, table, row, body, old, fit):
        revived = []
        for name, key in references(table, row):
            if self._get(name, key) or any(new["id"] == key for new in fit["inserts"].get(name, [])):
                continue
            new = next((new for new in body["inserts"].get(name, []) if new["id"] == key), None)
            if new is None and old and key in old[name]:
                new = {**old[name][key], "inLibrary": False}
                if name == "recipes":   # it is the user's own now, whatever it was
                    new |= {"isReceived": False, "authorName": None}
                revived.append((name, new))
            if new is None or not self._has_references(name, new, body, old, fit):
                return False
        for name, new in revived:
            if new not in fit["inserts"].setdefault(name, []):
                fit["inserts"][name].append(new)
        return True

    def _collides(self, food, fit):
        if not food["inLibrary"]:
            return False
        leaving = set(fit["deletes"].get("foods", [])) | {
            row["id"] for row in fit["updates"].get("foods", []) if row.get("inLibrary") is False}
        others = [dict(row) for row in self.db.execute(
            "SELECT id, barcode, catalogSlug FROM foods WHERE inLibrary AND id != ?", (food["id"],))
            if row["id"] not in leaving]
        others += [row for row in fit["inserts"].get("foods", []) if row["inLibrary"]]
        return any(food[column] is not None and food[column] == other[column]
                   for other in others for column in ("barcode", "catalogSlug"))

    def _write(self, body):
        """In the order of the server: deletes, updates, inserts."""
        before = []
        for table in DELETE_ORDER:
            for key in body["deletes"].get(table, []):
                before.append((table, key, self._get(table, key)))
                self._delete(table, key)
        for section in ("updates", "inserts"):
            for table in INSERT_ORDER:
                for change in body[section].get(table, []):
                    key = key_of(table, change)
                    row = self._get(table, key)
                    before.append((table, key, row))
                    self._delete(table, key)
                    self._put(table, {**row, **change} if section == "updates" else change)
        return before

    def _kinds(self, table):
        kinds = {**COLUMNS[table], **{name: kind for name, (_, kind, _) in computed(table).items()},
                 **{name: None for of, name in REMOVED if of == table}}
        return {name: kind for name, kind in kinds.items() if name in known_fields(table, self.contract) and name != "ingredients"}

    def _read(self, table, key=None):
        kinds = self._kinds(table)
        where, values = ("", ()) if key is None or not KEY[table] else (f" WHERE {KEY[table]} = ?", (key,))
        rows = []
        for stored in self.db.execute(f"SELECT {', '.join(kinds)} FROM {table}{where} ORDER BY 1", values).fetchall():
            row = {column: bool(stored[column]) if kind == "bool" else stored[column] for column, kind in kinds.items()}
            if table == "recipes":
                row["ingredients"] = [dict(item) for item in self.db.execute(
                    "SELECT id, foodId, grams FROM recipeIngredients WHERE recipeId = ? ORDER BY position", (row["id"],))]
            rows.append(row)
        return rows

    def _get(self, table, key):
        rows = self._read(table, key)
        return rows[0] if rows else None

    def _delete(self, table, key):
        if table == "recipes":
            self.db.execute("DELETE FROM recipeIngredients WHERE recipeId = ?", (key,))
        where, values = (f" WHERE {KEY[table]} = ?", (key,)) if KEY[table] else ("", ())
        self.db.execute(f"DELETE FROM {table}{where}", values)

    def _put(self, table, row):
        columns = self._kinds(table)
        self.db.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                        [row[column] for column in columns])
        for position, item in enumerate(row.get("ingredients", [])):
            self.db.execute("INSERT INTO recipeIngredients (id, recipeId, position, foodId, grams)"
                            " VALUES (?, ?, ?, ?, ?)", (item["id"], row["id"], position, item["foodId"], item["grams"]))


def key_of(table, row):
    return row[KEY[table]] if KEY[table] else ""


def empty_change():
    return {"inserts": {}, "updates": {}, "deletes": {}}


def references(table, row):
    if table == "recipes":
        return [("foods", item["foodId"]) for item in row.get("ingredients", [])]
    if table == "diaryEntries":
        return [(name, row[column]) for name, column in (("foods", "foodId"), ("recipes", "recipeId")) if row.get(column)]
    return []


def is_empty(body):
    return not any(rows for section in body.values() for rows in section.values())
