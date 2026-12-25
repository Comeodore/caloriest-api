"""The whole move, once, on a copy of production: one line for each stage, with its proof. Started by rehearsal.sh.

Real: the dump of production, the export of the two people, the images of the service (today's and the new one) in containers
with the variables of a deploy, HTTP, the programs of the operator, the two roles, pg_dump and restore.sh.
Not real: Apple and Google's keys (outside.py answers under their names), the phone (tests/phone.py, not the app), the
contents of the photos.
Prints counts, never values. After a FAIL the later stages stand on nothing, so they are printed as NOT RUN.
"""
import argparse
import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
import traceback
import uuid
from collections import defaultdict
from pathlib import Path

import asyncpg
import httpx

from app.tables import key_of
from outside import APPLE, GOOGLE, Signer
from phone import Phone

HERE = Path(__file__).resolve().parent
RUN = os.environ["RUN"]
DATABASE = "caloriest-api"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SYNCED = ["profiles", "daily_targets", "weights", "foods", "recipes", "recipe_ingredients", "diary_entries"]
# The two statements that production needs: the default of July 2026, and the end of preflight.sql for one product.
DEFAULT = "ALTER TABLE products ALTER source SET DEFAULT 'unknown'"
NUMBERS = ("UPDATE products SET kcal = NULL, protein = NULL, fat = NULL, carbs = NULL"
           " WHERE coalesce(protein, 0) + coalesce(fat, 0) + coalesce(carbs, 0) > 101.5")


def must(condition, what):
    if not condition:
        raise AssertionError(what)


def food(name="Food"):
    return {"id": str(uuid.uuid4()), "inLibrary": True, "name": name, "brand": None, "source": None, "catalogSlug": None, "hasImage": False,
            "emoji": None, "barcode": None, "isLiquid": False, "kcalPer100": 100, "proteinPer100": None, "fatPer100": None,
            "carbsPer100": None, "servingG": None, "packageG": None, "lastUsedInRecipeAt": None, "createdAt": "2026-01-01T00:00:00.000Z"}


def entry(food_id):
    return {"id": str(uuid.uuid4()), "day": "2020-01-01", "meal": "lunch", "foodId": food_id, "recipeId": None, "grams": 100, "kcal": 100,
            "proteinG": None, "fatG": None, "carbsG": None, "createdAt": "2026-01-01T00:00:00.000Z"}


def largest_accounts(export):
    """[(uid, e-mail)] of the two people, the one with the most entries first."""
    auth = json.loads((export / "auth-users.json").read_text())
    emails = {user.get("localId") or user.get("uid"): user.get("email") for user in (auth if isinstance(auth, list) else auth["users"])}
    entries = {path.parent.name: len(json.loads(path.read_text())) for path in export.glob("users/*/diary.json")}
    return [(uid, emails[uid]) for uid in sorted(entries, key=entries.get, reverse=True)[:2]]


class Rehearsal:
    def __init__(self, dump, export, work):
        self.dump, self.export, self.work = dump, export, work
        self.accounts = largest_accounts(export)
        self.uids = [uid for uid, _ in self.accounts]
        self.named = [part for pair in self.accounts for part in ("--account", *pair)]
        self.signer = Signer.new()
        self.db_port = self.docker("port", f"{RUN}-db", "5432").decode().split("\n")[0].rsplit(":", 1)[1]
        self.root = self.url("postgres", "rehearsal", outside=True)
        self.http = httpx.AsyncClient(timeout=60)

    # -- tools -------------------------------------------------------------------------------------------------------

    def url(self, role, password, outside=False):
        return f"postgresql://{role}:{password}@{f'127.0.0.1:{self.db_port}' if outside else 'db:5432'}/{DATABASE}"

    def docker(self, *command, typed=None, code=0):
        done = subprocess.run(["docker", *map(str, command)], input=typed, capture_output=True)
        # Its output may name a person, so it is not shown.
        must(code is None or done.returncode == code, f"docker {command[0]} {Path(str(command[-1])).name} ended with {done.returncode}, not {code}")
        self.said = done.stderr.decode(errors="replace") + done.stdout.decode(errors="replace")
        return done.stdout

    def program(self, *command, role="migrator", typed="", image="ops", code=0):
        """A program of the operator in its image."""
        url = self.url(f"caloriest_{role}", self.password)
        return self.docker("run", "--rm", "-i", "--memory", "512m", "--network", RUN, "-v", f"{RUN}-photos:/data/images/recipe", "-e", f"DATABASE_URL={url}",
                           f"{RUN}:{image}", *command, typed=typed.encode(), code=code).decode()

    def migrate(self, command, role="api", code=0):
        return self.program("python", "-m", "app.migrate", command, role=role, image="service", code=code)

    def import_command(self, name="import.py", *arguments):
        """On this machine: the export is not copied into any container."""
        return [sys.executable, "-I", str(HERE / name), str(self.export), *(arguments or self.named)]

    def on_the_export(self, name="import.py", *arguments, code=0, typed=""):
        done = subprocess.run(self.import_command(name, *arguments), input=typed, capture_output=True, text=True, env={
            **os.environ, "DATABASE_URL": self.url("caloriest_migrator", self.password, outside=True)})
        must(done.returncode == code, f"{name} ended with {done.returncode}, not {code}")
        return done.stdout

    def psql(self, file, database=DATABASE, code=0):
        return self.docker("exec", "-i", f"{RUN}-db", "psql", "-Xq", "--csv", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database,
                           typed=Path(file).read_bytes(), code=code).decode()

    async def start(self, image, name="api", wait=True, **variables):
        """As run_container of deploy.sh, with the variables that point at outside.py."""
        variables = {"DATABASE_URL": self.url("caloriest_api", self.password), "BACKFILL_ENABLED": "false", "BACKFILL_COLLECTIONS": "", "GEMINI_API_KEY": "none", "ADMIN_TOKEN": "admin",
                     "GOOGLE_APPLICATION_CREDENTIALS": "/app/firebase-adc.json", "SSL_CERT_FILE": "/app/outside.pem",
                     "REQUESTS_CA_BUNDLE": "/app/outside.pem", "APPLE_TEAM_ID": "TEAM", "APPLE_KEY_ID": "KEY", "IMAGE_CACHE_DIR": "/data/images",
                     **variables}
        self.docker("create", "--name", f"{RUN}-{name}", "--memory", "512m", "--network", RUN, "-v", f"{RUN}-photos:/data/images/recipe", "-p", "127.0.0.1::9999",
                    *(part for key, value in variables.items() for part in ("-e", f"{key}={value}")), f"{RUN}:{image}")
        for file in ("firebase-adc.json", "outside.pem", "apple-key.p8"):
            self.docker("cp", self.work / file, f"{RUN}-{name}:/app/{file}")
        self.docker("start", f"{RUN}-{name}")
        return await self.healthy(name)

    async def healthy(self, name="api"):
        self.address = "http://" + self.docker("port", f"{RUN}-{name}", "9999").decode().split("\n")[0]
        for _ in range(60):
            try:
                if (await self.http.get(self.address + "/healthz")).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        return False

    def files(self):
        return set(self.docker("run", "--rm", "-v", f"{RUN}-photos:/p", f"{RUN}:service", "sh", "-c", "cd /p && ls *.jpg 2>/dev/null || true").decode().split())

    async def ask(self, method, path, token=None, status=200, contract="2", **more):
        headers = {"X-Caloriest-Contract": contract, **({"Authorization": f"Bearer {token}"} if token else {})}
        answer = await self.http.request(method, self.address + path, headers=headers, **more)
        must(status is None or answer.status_code == status, f"{method} {path.split('?')[0][:20]}: {answer.status_code}, not {status}")
        return (answer.status_code, answer.json() if answer.content else None) if status is None else answer.json() if answer.content else None

    # -- the phone ---------------------------------------------------------------------------------------------------

    def new_phone(self, name):
        phone = Phone(self.work / f"{name}.sqlite")
        phone.name = name
        return phone

    async def sign_in(self, phone, person):
        local = phone.local_user(person)
        answer = await self.ask("POST", "/v1/session", json={**self.signer.sheet(person), "localUser": local and {"id": local["id"]}})
        self.shown = phone.signed_in(person, answer)
        return answer

    async def sync(self, phone):
        for _ in range(40):
            request = phone.next_request()
            if request is None:
                return
            if request["kind"] == "data":
                known = {name: value for name, value in (("epoch", request["epoch"]), ("knownRevision", request["knownRevision"])) if value is not None}
                status, body = await self.ask("GET", "/v1/data", request["token"], None, params=known)
            else:
                path = "/v1/changes" if request["kind"] == "change" else "/v1/data"
                status, body = await self.ask("POST", path, request["token"], None, content=request["body"])
            phone.receive(request, status, body or {})
            if status == 204:
                return
        raise AssertionError("the queue is blocked")

    @staticmethod
    def act(phone, **parts):
        phone.save(str(uuid.uuid4()), "rehearsal", {"inserts": {}, "updates": {}, "deletes": {}, **parts})

    async def equals_server(self, phone):
        must(not phone.queue(), "changes are still waiting")
        copy = await self.ask("GET", "/v1/data", phone.token)
        rows = {table: {key_of(table, row): row for row in rows} for table, rows in copy["data"].items()}
        must(rows == phone.rows(), "the phone and the server differ")
        return sum(map(len, rows.values()))

    # -- the export ----------------------------------------------------------------------------------------------------

    def raw(self, uid, collection):
        """The fields as Firestore wrote them. Nothing of import.py or checks.py."""
        return [doc.get("fields", {}) for doc in json.loads((self.export / "users" / uid / f"{collection}.json").read_text())]

    def compare_days(self, phone, uid):
        """(days, the largest difference of a total of a day) between the export and the SQLite file of the phone."""
        number = lambda value: float(next(iter(value.values())))  # noqa: E731
        was, now = defaultdict(lambda: [0.0] * 5), defaultdict(lambda: [0.0] * 5)
        for doc in self.raw(uid, "diary"):
            macros = doc["cachedMacros"]["mapValue"]["fields"]
            for n, value in enumerate([number(macros[name]) for name in ("kcal", "p", "f", "c")] + [1]):
                was[doc["day"]["stringValue"]][n] += value
        for row in phone.rows()["diaryEntries"].values():
            for n, value in enumerate([row[name] or 0 for name in ("kcal", "proteinG", "fatG", "carbsG")] + [1]):
                now[row["day"]][n] += value
        must(was.keys() == now.keys() and all(was[day][4] == now[day][4] for day in was), "other days, or other numbers of entries")
        difference = max(abs(a - b) for day in was for a, b in zip(was[day], now[day]))
        must(difference < 0.01, f"a day differs by {difference}")
        return len(was), difference

    # -- the stages --------------------------------------------------------------------------------------------------

    async def the_database_of_today(self):
        """The dump, with the role of today, which owns the tables. And what stands around the service."""
        self.password = uuid.uuid4().hex
        self.docker("exec", f"{RUN}-db", "psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-c", "CREATE ROLE monitoring", "-c", "CREATE ROLE vladimir",
                    "-c", f"CREATE ROLE caloriest_api LOGIN PASSWORD '{self.password}'", "-c", f'CREATE DATABASE "{DATABASE}"')
        self.docker("exec", "-i", f"{RUN}-db", "pg_restore", "-U", "postgres", "-d", DATABASE, "--exit-on-error", typed=self.dump.read_bytes())
        self.admin = await asyncpg.connect(self.root)
        certificate = self.signer.certificate()
        (self.work / "outside.pem").write_text(certificate)
        (self.work / "outside.key").write_text(self.signer.pem())
        (self.work / "firebase-adc.json").write_text(json.dumps({
            "type": "service_account", "project_id": "rehearsal", "private_key_id": "x", "private_key": self.signer.pem(), "client_id": "1",
            "client_email": "x@rehearsal.invalid", "token_uri": f"https://{GOOGLE}/token"}))
        (self.work / "apple-key.p8").write_text(subprocess.run(
            ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256"], capture_output=True, text=True, check=True).stdout)
        self.docker("create", "--name", f"{RUN}-outside", "--memory", "256m", "--network", RUN, "--network-alias", APPLE, "--network-alias", GOOGLE,
                    f"{RUN}:ops", "python", "ops/firebase-exit/outside.py", "/app/outside.key", "/app/outside.pem")
        for file in ("outside.pem", "outside.key"):
            self.docker("cp", self.work / file, f"{RUN}-outside:/app/{file}")
        self.docker("start", f"{RUN}-outside")
        photos = [row["id"] for row in await self.admin.fetch("SELECT id FROM recipe_images")]
        (self.work / "x.jpg").write_bytes(JPEG)
        self.docker("create", "--name", f"{RUN}-copy", "-v", f"{RUN}-photos:/p", f"{RUN}:service")
        for photo in photos:
            self.docker("cp", self.work / "x.jpg", f"{RUN}-copy:/p/{photo}.jpg")
        self.docker("rm", f"{RUN}-copy")
        self.before = await self.admin.fetchrow("SELECT (SELECT count(*) FROM products) AS products, (SELECT count(*) FROM recipe_images) AS photos")
        return f"the dump, {self.before['products']} products, {len(photos)} photos, owned by the role of the service"

    async def the_adoption(self):
        said = self.psql(HERE / "preflight.sql")
        rules = {row[0]: int(row[1]) for line in said.splitlines() if len(row := line.split(",")) == 2 and row[1].isdecimal()}
        broken = {rule: rows for rule, rows in rules.items() if rows and ("_check" in rule or rule.endswith(" is null"))}
        must(broken == {"products_macros_sum_check": 1}, f"preflight.sql says {broken}")
        self.migrate("adopt", code=1)
        must("default 'tk'" in self.said and self.said.count("only in") == 2, "adopt refuses for another reason")
        await self.admin.execute(DEFAULT)
        self.migrate("adopt")
        self.migrate("up", code=1)
        must("products_macros_sum_check" in self.said, "up stopped at something else")
        applied = await self.admin.fetchval("SELECT count(*) FROM schema_migrations")
        await self.admin.execute(NUMBERS)
        self.migrate("up")
        must((applied, await self.admin.fetchval("SELECT count(*) FROM schema_migrations")) == (2, 7), "the files")
        after = await self.admin.fetchrow("SELECT (SELECT count(*) FROM products) AS products, (SELECT count(*) FROM recipe_images) AS photos")
        must(after == self.before, "a row is gone")
        return "adopt refused only the old default, up stopped at one product; with the two statements 0001 to 0007 are applied, no row is gone"

    async def the_previous_image(self):
        must(await self.start("previous", "previous"), "it does not answer /healthz")
        status = await self.ask("GET", "/v1/status")
        must(status["db"]["products"] == self.before["products"], "it does not read the products")
        photo = await self.ask("POST", "/v1/recipe-image", self.signer.firebase_token("somebody"), content=JPEG)
        must((await self.ask("DELETE", f"/v1/recipe-image/{photo['id']}", self.signer.firebase_token("somebody")))["deleted"], "a photo")
        self.docker("rm", "-f", f"{RUN}-previous")
        return "starts on 0001 to 0007, answers /healthz, reads the products, stores and deletes a photo"

    async def the_new_image_and_the_roles(self):
        must(await self.start("service"), "it does not answer /healthz as the owner of the tables")
        old = self.signer.firebase_token("somebody")
        must((await self.ask("POST", "/v1/recipe-image", old, content=JPEG))["id"], "an old build")
        must(await self.ask("DELETE", "/v1/recipe-image", old) == {"deleted": 1}, "an old build")
        self.docker("rm", "-f", f"{RUN}-api")
        for _ in range(2):
            self.psql(HERE / "roles.sql")
        await self.admin.execute(f"ALTER ROLE caloriest_migrator PASSWORD '{self.password}'")
        must("up to date" in self.migrate("up", role="migrator"), "the migrator")
        must(await self.start("service"), "it does not answer /healthz with the rights of the service")
        await self.ask("POST", "/test/reset", status=404)       # of tests/serve.py, which is not in this image
        service = await asyncpg.connect(self.url("caloriest_api", self.password, outside=True))
        for forbidden in ("CREATE TABLE x (y int)", "DELETE FROM deleted_accounts", "UPDATE server_state SET epoch = gen_random_uuid()"):
            try:
                await service.execute(forbidden)
                must(False, f"the service may: {forbidden}")
            except asyncpg.InsufficientPrivilegeError:
                pass
        await service.close()
        return "starts as the owner and answers an old build; after roles.sql it starts with rows only"

    async def the_trial_copy(self):
        """While both people go on in the old app: no MOVED_UIDS, no frozen rules."""
        self.dump_before_import = self.pg_dump("before-import")
        must("A TRIAL COPY" in self.on_the_export("import.py", *self.named, "--trial"), "it does not say what it is")
        await self.know_the_users()
        self.check()
        photos, files = await self.admin.fetch("SELECT id, owner_uid, user_id FROM recipe_images ORDER BY id"), self.files()
        for uid in self.uids:
            token = self.signer.firebase_token(uid)
            await self.ask("GET", "/v1/product?slug=none:1", token, 404)
            mine = (await self.ask("POST", "/v1/recipe-image", token, content=JPEG))["id"]
            other = (await self.ask("POST", f"/v1/recipe-image/{photos[0]['id']}/copy", token))["id"]
            share = (await self.ask("POST", "/v1/recipe-share", token, json={"v": 1, "d": [{"n": "x"}]}))["token"]
            await self.ask("GET", f"/v1/recipe-share/{share}")
            must(await self.ask("DELETE", "/v1/recipe-share", token) == {"deleted": 1}, "a share")
            for photo in (mine, other):
                must(await self.ask("DELETE", f"/v1/recipe-image/{photo}", token) == {"deleted": True}, "a photo")
        must(await self.admin.fetch("SELECT id, owner_uid, user_id FROM recipe_images ORDER BY id") == photos and self.files() == files
             and not any(row["user_id"] for row in photos), "the photos of the old builds")
        return "imported with --trial, 0 faults; old builds of both people store, copy, share and delete as before, their photos stay theirs"

    async def know_the_users(self):
        self.users = {row["firebase_uid"]: row["user_id"] for row in await self.admin.fetch("SELECT * FROM imported_accounts")}

    async def the_trial(self):
        """The new app writes, and then a newer export replaces the copy: the phone drops everything and nobody is linked again."""
        (uid, email), (other_uid, other_email) = self.accounts
        photos = await self.admin.fetchval("SELECT count(*) FROM recipe_images")
        self.phone, tester = self.new_phone("first"), self.new_phone("tester")
        for phone, person, (its_uid, its_email) in ((self.phone, "person-1", self.accounts[0]), (tester, "person-2", self.accounts[1])):
            temporary = (await self.sign_in(phone, person))["userId"]
            await self.sync(phone)
            self.link(its_uid, its_email, temporary)
            await self.sync(phone)
            await self.sign_in(phone, person)
            await self.sync(phone)
            await self.equals_server(phone)
        await self.write_and_keep_one(self.phone)
        before = await self.admin.fetch("SELECT id, revision, apple_sub FROM users ORDER BY id")
        self.on_the_export("import.py", *self.named, "--trial", code=4)
        self.on_the_export("import.py", *self.named, "--trial", "--discard-app-changes", code=8, typed="no\n")
        must(await self.admin.fetch("SELECT id, revision, apple_sub FROM users ORDER BY id") == before, "something was changed")
        must((await self.ask("DELETE", "/v1/account", tester.token))["deleted"], "the tester tries the deletion")
        self.on_the_export("import.py", *self.named, "--trial", code=7)
        said = self.on_the_export("import.py", *self.named, "--trial", "--discard-app-changes", typed=f"{email}\n{other_email}\n")
        must("1 change(s) that the new app wrote" in said and "was DELETED" in said, "it does not say what is thrown away")
        await self.starts_again(self.phone)
        must(await self.admin.fetchval("SELECT count(*) FROM recipe_images") == photos, "a photo of the old builds")
        return ("the import refuses (4, 7) until --discard-app-changes is confirmed; then the phone hears 410, drops its rows and its unsent change, "
                "signs in without a link and has the new copy; a copy that was deleted in the new app came back too")

    async def write_and_keep_one(self, phone):
        await self.ask("POST", "/v1/recipe-image", phone.token, content=JPEG)
        self.act(phone, inserts={"foods": [food("Of the trial")]})
        await self.sync(phone)
        self.act(phone, inserts={"weights": [{"day": "2020-05-05", "kg": 77}]})

    async def starts_again(self, phone):
        old = phone.state["userId"]
        await self.sync(phone)
        must(phone.state is None and phone.token is None, "the phone kept the old copy")
        answer = await self.sign_in(phone, "person-1")
        await self.know_the_users()
        must(answer["userId"] == str(self.users[self.uids[0]]) != old and self.shown == "ready", "it is not the new copy, or not linked")
        await self.sync(phone)
        await self.equals_server(phone)
        rows = phone.rows()
        must("2020-05-05" not in rows["weights"] and not [f for f in rows["foods"].values() if f["name"] == "Of the trial"], "something of the trial is left")
        self.compare_days(phone, self.uids[0])

    def check(self):
        said = self.on_the_export("checks.py", *self.uids)
        good = sum(line.startswith("ok") for line in said.splitlines())
        must(good and "FAULT" not in said, "a fault")
        return good

    async def the_import(self):
        """The day of the switch: old builds are refused first, and then the real import ends the trial."""
        self.docker("rm", "-f", f"{RUN}-api")
        must(await self.start("service", MOVED_UIDS=",".join(self.uids)), "with MOVED_UIDS")
        await self.write_and_keep_one(self.phone)
        said = self.on_the_export("import.py", *self.named, "--discard-app-changes", typed=self.accounts[0][1] + "\n")
        attempts = [line.split()[-1] for line in said.splitlines() if "needs --attempt" in line]
        self.attempts = [part for uid, n in zip(self.uids, attempts) for part in ("--attempt", uid, n)]
        must(len(attempts) == 2 and "TRIAL COPY ***" not in said, "the numbers for a restore")
        await self.starts_again(self.phone)
        must(await self.admin.fetchval("SELECT count(*) FROM imported_accounts WHERE trial") == 0, "still a trial")
        for option in ("--trial", "--discard-app-changes"):
            self.on_the_export("import.py", *self.named, option, code=8, typed="".join(email + "\n" for _, email in self.accounts))
        counts = [await self.admin.fetchval(f"SELECT count(*) FROM {what}") for what in
                  ("diary_entries", "foods WHERE in_library", "foods WHERE NOT in_library", "weights")]
        must(counts[0] == sum(len(self.raw(uid, "diary")) for uid in self.uids), "entries")
        return "the trial is over and cannot come back; {} entries, {} library products, {} hidden, {} weights".format(*counts)

    async def the_checks(self):
        good, rules = self.check(), self.psql(HERE / "rules.sql", code=None).splitlines()
        must(rules and rules[-1].count(",") == 2 and "NOT OK" not in self.said, [line.split(",")[1] for line in rules if "NOT OK" in line] or "rules.sql")
        return f"{good} independent checks, 0 faults; {rules[-1].split(',')[2]} rules of the database hold"

    async def old_builds(self):
        """Every route that changes something, with the Firebase token of an imported user."""
        photo = await self.admin.fetchval("SELECT id FROM recipe_images WHERE user_id = ANY($1::uuid[]) LIMIT 1", list(self.users.values()))
        counts = "SELECT (SELECT count(*) FROM diary_entries), (SELECT count(*) FROM recipe_images), (SELECT count(*) FROM recipe_shares)"
        before, files = await self.admin.fetchrow(counts), self.files()
        share = {"json": {"v": 1, "d": [{"n": "x"}]}}
        for uid in self.uids:
            token = self.signer.firebase_token(uid)
            for method, path, more in (("POST", "/v1/recipe-share", share), ("DELETE", "/v1/recipe-share", {}), ("POST", "/v1/recipe-image", {"content": JPEG}),
                                       ("POST", f"/v1/recipe-image/{photo}/copy", {}), ("DELETE", f"/v1/recipe-image/{photo}", {}),
                                       ("DELETE", "/v1/recipe-image", {}), ("DELETE", "/v1/account", {})):
                answer = await self.ask(method, path, token, 503 if path == "/v1/account" else 409, **more)
                must(answer["error"] == "account_moved", "another refusal")
        must(await self.admin.fetchrow(counts) == before and self.files() == files, "a row or a file is gone")
        return "7 routes refuse both people with account_moved, no row and no file is gone"

    def link(self, uid, email, source):
        self.program("python", "ops/firebase-exit/link.py", "link", "--target", self.users[uid], "--source", source, typed=email + "\n")

    async def the_first_download(self):
        """The first person is linked since the trial. The second one signs in, is linked, and signs in again."""
        self.owner = self.users[self.uids[0]]
        must(self.phone.state["userId"] == str(self.owner), "another account")
        rows = await self.equals_server(self.phone)
        self.other = self.new_phone("other")
        uid, email = self.accounts[1]
        temporary = (await self.sign_in(self.other, "person-2"))["userId"]
        await self.sync(self.other)
        self.act(self.other, inserts={"weights": [{"day": "2020-02-01", "kg": 70}]})     # used before the link, and never sent
        self.link(uid, email, temporary)
        await self.sync(self.other)
        must(self.other.token is None and self.other.state is not None, "the phone did not hear session_ended")
        must((await self.sign_in(self.other, "person-2"))["localCopy"] == "move", "the queue")
        await self.sync(self.other)
        must("2020-02-01" in self.other.rows()["weights"], "the unsent weight of the temporary account")
        rows += await self.equals_server(self.other)
        days = [self.compare_days(phone, uid) for phone, uid in zip((self.phone, self.other), self.uids)]
        return f"{rows} rows on two phones, {sum(d for d, _ in days)} days equal the export, largest difference {max(x for _, x in days):.4f}, 1 unsent weight kept"

    async def a_change_and_a_second_device(self):
        phone, eaten = self.phone, next(e for e in self.phone.rows()["diaryEntries"].values() if e["foodId"])
        product, photo = food("New"), (await self.ask("POST", "/v1/recipe-image", phone.token, content=JPEG))["id"]
        soup = {"id": str(uuid.uuid4()), "inLibrary": True, "name": "Soup", "description": None, "emoji": None, "photoId": photo, "isLiquid": False,
                "cookedWeightG": 250.5, "createdAt": "2026-01-01T00:00:00.123Z", "ingredients": [{"id": str(uuid.uuid4()), "foodId": product["id"], "grams": 33.3}]}
        self.act(phone, inserts={"foods": [product], "diaryEntries": [entry(product["id"])]})
        self.act(phone, updates={"foods": [{"id": eaten["foodId"], "name": "Corrected"}]})
        self.act(phone, inserts={"recipes": [soup]})
        self.act(phone, deletes={"diaryEntries": [eaten["id"]]})
        await self.sync(phone)
        await self.equals_server(phone)
        self.on_the_export(code=4)
        self.act(phone, inserts={"weights": [{"day": "2020-01-02", "kg": 70.5}]})      # not sent yet
        kept, second = phone.rows(), self.new_phone("second")
        await self.sign_in(second, "person-1")
        await self.sync(second)
        await self.equals_server(second)
        await self.sync(phone)
        must(phone.token is None and phone.rows() == kept and len(phone.queue()) == 1, "the first phone lost something")
        await self.sign_in(phone, "person-1")
        await self.sync(phone)
        await self.equals_server(phone)
        return "4 changes accepted, an import after them refused with code 4; the replaced phone keeps 1 unsent change and sends it after signing in"

    def pg_dump(self, name):
        path = self.work / f"{name}.dump"
        path.write_bytes(self.docker("exec", f"{RUN}-db", "pg_dump", "-U", "postgres", "-Fc", DATABASE))
        return path

    def restore(self, dump, code=0, **commands):
        api = f"{RUN}-api"
        url = self.url("caloriest_migrator", self.password)
        done = subprocess.run([HERE / "restore.sh", dump], capture_output=True, text=True, env={
            **os.environ, "DATABASE": DATABASE, "PG_CONTAINER": f"{RUN}-db", "STOP_SERVICE": f"docker stop {api}", "START_SERVICE": f"docker start {api}",
            "FINISH_RESTORE": shlex.join(["docker", "run", "--rm", "--network", RUN, "-v", f"{RUN}-photos:/data/images/recipe", "-e", f"DATABASE_URL={url}",
                                          f"{RUN}:ops", "python", "ops/firebase-exit/finish_restore.py", "--photos", "/data/images/recipe"]), **commands})
        must(done.returncode == code, f"restore.sh ended with {done.returncode}, not {code}")
        self.said = done.stdout + done.stderr

    async def a_restored_backup(self):
        """After the backup both people write, and a third one signs in for the first time."""
        dump = self.pg_dump("backup")
        newest = self.new_phone("newest")
        await self.sign_in(newest, "person-3")
        await self.sync(newest)
        phones = {self.phone: "person-1", self.other: "person-2"}
        for phone in (*phones, newest):
            for number in range(3):
                product = food(f"After the backup {number}")
                self.act(phone, inserts={"foods": [product], "diaryEntries": [entry(product["id"])]})
            await self.sync(phone)
        self.act(self.phone, inserts={"weights": [{"day": "2020-01-04", "kg": 71}]})         # and one is not sent
        held = {phone: (phone.state["userId"], phone.rows()) for phone in (*phones, newest)}
        entries = await self.admin.fetchval("SELECT count(*) FROM diary_entries")
        await self.admin.close()
        self.restore(dump, 1, FINISH_RESTORE="false")
        must("FAILED while finishing the restore. The service is stopped." in self.said, "a restore that fails")
        must(not json.loads(self.docker("inspect", f"{RUN}-api"))[0]["State"]["Running"], "a failed restore started the service")
        self.restore(dump)
        must("repeat it" in self.said and "a new epoch" in self.said.lower(), "the reminder")
        self.admin = await asyncpg.connect(self.root)
        must(await self.healthy(), "the service after the restore")
        lost = entries - await self.admin.fetchval("SELECT count(*) FROM diary_entries")
        must(lost == 9, f"{lost} entries were written after the backup")
        for phone, person in phones.items():
            await self.sync(phone)
            must(phone.token is None, "an old session works")
            await self.sign_in(phone, person)
            await self.sync(phone)
            must((phone.state["userId"], phone.rows()) == held[phone], "a phone did not give its copy back")
            await self.equals_server(phone)
        await self.sync(newest)
        await self.sign_in(newest, "person-3")
        must(self.shown == "keep" and newest.rows() == held[newest][1], "the copy of an account that the backup does not know")
        must(await self.admin.fetchval("SELECT count(*) FROM diary_entries") == entries - 3, "entries are missing")
        return "a restore that fails leaves the service stopped; then 9 entries lost, 6 back from 2 phones, the account that is younger keeps its copy on the phone"

    async def the_deletion_of_an_account(self):
        user, uid, token = self.owner, self.uids[0], self.phone.token
        owned = [row[0] for row in await self.admin.fetch(
            "SELECT table_name::text FROM information_schema.columns WHERE table_schema = 'public' AND column_name = 'user_id'"
            " AND table_name <> 'deleted_accounts' ORDER BY 1")]
        await self.ask("POST", "/v1/recipe-share", token, json={"v": 1, "d": [{"n": "x"}]})

        async def rows():
            return {table: await self.admin.fetchval(f"SELECT count(*) FROM {table} WHERE user_id = $1", user) for table in owned}
        before, mine = await rows(), {f"{row['id']}.jpg" for row in await self.admin.fetch("SELECT id FROM recipe_images WHERE user_id = $1", user)}
        must(mine <= self.files(), "the files")
        await self.admin.execute("UPDATE sessions SET signed_in_at = now() - interval '11 minutes' WHERE user_id = $1", user)
        must(await self.ask("DELETE", "/v1/account", token, 401) == {"code": "reauth_required"}, "an old sign-in was enough")
        must((await self.ask("POST", "/v1/session/confirm", token, 409, json=self.signer.sheet("person-2")))["code"] == "different_apple_account", "anybody")
        await self.ask("POST", "/v1/session/confirm", token, json=self.signer.sheet("person-1"))
        must(await self.ask("DELETE", "/v1/account", token) == {"deleted": True, "appleRevoked": True}, "the deletion")
        left = await rows()
        must(not any(left.values()), f"rows left in {[table for table, n in left.items() if n]}")
        old = await self.admin.fetchval("SELECT count(*) FROM recipe_images WHERE owner_uid = $1", uid)
        must(old == 0 and not mine & self.files(), "a photo is left")
        await self.sync(self.phone)
        must(self.phone.state is None, "the phone kept the copy")
        must((await self.ask("GET", "/v1/data", token, 410))["code"] == "account_deleted", "the old token")
        self.on_the_export("import.py", *self.named[:3], code=7)
        return (f"reauth_required, then {sum(before.values())} rows and {len(mine)} photo files gone, account_deleted for the old token, "
                "an import after it refused with code 7")

    async def a_backup_from_before_the_import(self):
        """The oldest dump there is, from before the trial too: the import runs again as a part of the restore, and the operator links once more."""
        held = (self.other.state["userId"], self.other.rows())
        await self.admin.close()
        url = self.url("caloriest_migrator", self.password, outside=True)
        command = f"DATABASE_URL={shlex.quote(url)} {shlex.join(self.import_command('import.py', *self.named, *self.attempts))} >/dev/null"
        self.restore(self.dump_before_import, IMPORT=command)
        self.admin = await asyncpg.connect(self.root)
        must(await self.healthy(), "the service after the restore")
        await self.sync(self.other)
        answer = await self.sign_in(self.other, "person-2")
        must(self.shown == "keep" and self.other.rows() == held[1], "the phone did not keep its copy")
        self.link(*self.accounts[1], answer["userId"])
        await self.sign_in(self.other, "person-2")
        await self.sync(self.other)
        must((self.other.state["userId"], self.other.rows()) == held, "the phone did not give its copy back")
        await self.equals_server(self.other)
        device = self.new_phone("without-a-copy")
        await self.sign_in(device, "person-2")
        await self.sync(device)
        must(device.rows() == held[1], "a device without a copy")
        return "the import runs inside the restore; the phone keeps its copy, is linked again, and gives everything back"

    async def the_log(self):
        """What a day of all this leaves in the log of the service."""
        self.docker("logs", f"{RUN}-api")
        secrets = [*self.uids, *(email for _, email in self.accounts), *map(str, self.users.values()), self.password, "person-1", "cal_"]
        must(not [secret for secret in secrets if secret in self.said], "somebody is named")
        must("Traceback" not in self.said, "an error of the code")
        return f"{len(self.said.splitlines())} lines, nobody is named, no error of the code"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dump", type=Path)
    parser.add_argument("export", type=Path)
    parser.add_argument("work", type=Path)
    options = parser.parse_args()
    stage = Rehearsal(options.dump, options.export, options.work)
    stages = [stage.the_database_of_today, stage.the_adoption, stage.the_previous_image, stage.the_new_image_and_the_roles, stage.the_trial_copy,
              stage.the_trial, stage.the_import, stage.the_checks, stage.old_builds, stage.the_first_download, stage.a_change_and_a_second_device,
              stage.a_restored_backup, stage.the_deletion_of_an_account, stage.a_backup_from_before_the_import, stage.the_log]
    failed = False
    for number, run in enumerate(stages, 1):
        name = f"{number:2}. {run.__name__.replace('_', ' ')}"
        if failed:
            print(f"NOT RUN  {name}")
            continue
        try:
            print(f"PASS     {name}: {await run()}", flush=True)
        except Exception as error:
            failed = True
            # The message of a must() has no values; any other may quote a row.
            print(f"FAIL     {name}: {error if isinstance(error, AssertionError) else type(error).__name__}", flush=True)
            for frame in traceback.extract_tb(error.__traceback__):
                print(f"           {Path(frame.filename).name}:{frame.lineno} {frame.name}")
    return failed


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
