"""Loads chosen accounts of a Firestore export into the new tables, after migration 0007 and before 0009.

    DATABASE_URL=postgresql://... python3 -I import.py EXPORT_DIR --account UID EMAIL [--account UID EMAIL ...] [options]

Needs only the standard library and psql. One transaction. A second run on the same export changes nothing; a run on a
newer export brings the rows up to it and raises the revision of the accounts it changed; an account that the app has
already written to is refused. Prints counts and rule names, never values.

--dry-run                do everything, print the same counts, roll back
--database-url-file F    read the URL from a file instead of DATABASE_URL. It never becomes an argument of a process
--catalogue SOURCE       settles more serving values: a CSV file with the columns slug, default_serving_g, package_g,
                         or the word "database" for the products table of the target
--allow-deletions        a repeat may delete rows that the newer export does not have. Without it the import says how many
                         and stops
--allow-missing-photos   go on when a recipe photo has no row in recipe_images; the recipe loses it
--trial                  a copy to try the new app with, while the person goes on in the old one and in Firestore. Nothing of
                         the old build is touched, so the recipes come without their photos
--discard-app-changes    ONLY FOR A TRIAL COPY: throws away everything that the new app wrote to it, or its deletion, and
                         imports this export instead. It asks for each account. The link to the Apple identity stays. The copy
                         gets a new id, so its phone hears that the account was deleted, erases its rows and what it has not
                         sent, and downloads the new copy after signing in. Without --trial the trial ends with this import
--attempt UID N          which id an account gets, when the database does not know it: only for the IMPORT of restore.sh. The
                         import prints the number when it is not 0

Exit codes: 0 done, 1 the database refused or failed, 2 wrong arguments, 3 the export is not what the rules expect,
4 the app has already written to an account, or it was restored and the phones may have more (finish_restore.py comes after the
import), 5 a recipe photo is not on the server, 6 it would delete rows (see
--allow-deletions), 7 an account was deleted by its owner: its export must never be imported again, 8 nothing was discarded: not a
trial copy, or not confirmed.

The list of collections and the number of documents come from _summary.json, which the export writes last. A file that is
missing, cut or changed stops the import: it must not look like a person who had nothing.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit
from zoneinfo import ZoneInfo

HOME = ZoneInfo("Europe/Kyiv")  # where the birthdays were entered; stored as local midnight
# Before this day (commit 7d476f3f) no screen could set a serving. The field was written once, with the product: what
# the source sent, or else the amount logged at that moment.
SERVING_ROW_SINCE = datetime(2026, 8, 18, tzinfo=timezone.utc)
SHOPS = {"zakaz", "silpo", "varus"}
CATALOGUES = SHOPS | {"off"}  # what they call a serving is a pack
SIZE = re.compile(r"(?:(\d+)\s*(?:шт)?\s*[xх×*]\s*)?(\d+(?:[.,]\d+)?)\s*(кг|kg|мл|ml|гр|г|g|л|l)(?!\w)", re.IGNORECASE)
TO_GRAMS = {"кг": 1000, "kg": 1000, "л": 1000, "l": 1000}
MACROS = ("kcal", "p", "f", "c")
REQUIRED = ("private", "weights", "foods", "ingredients", "dishes", "diary")  # what every person has, be it empty
BASE62 = {c: i for i, c in enumerate("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")}


class ExportError(Exception):
    """The export holds something the rules do not cover."""


class DatabaseError(Exception):
    pass


class NotDiscarded(Exception):
    pass


# -- reading the export ------------------------------------------------------------------------------------------------

def decode(value):
    (kind, raw), = value.items()
    if kind == "mapValue":
        return {k: decode(v) for k, v in raw.get("fields", {}).items()}
    if kind == "arrayValue":
        return [decode(v) for v in raw.get("values", [])]
    if kind in ("integerValue", "doubleValue"):
        return Decimal(str(raw))
    return None if kind == "nullValue" else raw


class Export:
    """The folder that export/export.js wrote."""

    def __init__(self, folder: Path):
        self.folder = folder
        summary = json.loads((folder / "_summary.json").read_text())
        self.listed = {line["path"]: line for line in summary["summary"]}
        self.files = summary.get("files", {})
        self.sealed = all("sha256" in line for line in self.listed.values())

    def emails(self) -> dict:
        """uid -> e-mail, of the sign-ins. An address decides which account an operator links."""
        raw = (self.folder / "auth-users.json").read_bytes()
        if self.sealed and hashlib.sha256(raw).hexdigest() != self.files.get("auth-users.json"):
            raise ExportError("auth-users.json was changed after the export, or has no checksum")
        auth = json.loads(raw)
        return {u.get("localId") or u.get("uid"): u.get("email") for u in (auth if isinstance(auth, list) else auth["users"])}

    def collections(self, uid: str) -> set:
        listed = {path.rsplit("/", 1)[1] for path in self.listed if path.startswith(f"users/{uid}/")}
        if absent := set(REQUIRED) - listed:
            # The exporter writes a line for each of them, with 0 documents when there are none.
            raise ExportError(f"_summary.json has no line for: {', '.join(sorted(absent))}")
        found = {path.stem for path in (self.folder / "users" / uid).glob("*.json")}
        if listed != found:
            raise ExportError(f"_summary.json and the files differ: {', '.join(sorted(listed ^ found))}")
        return listed

    def documents(self, path: str) -> dict:
        """Empty only when the export says that there were none."""
        line = self.listed[path]
        name, file = path.rsplit("/", 1)[-1], self.folder / f"{path}.json"
        if not file.is_file():
            raise ExportError(f"{name}.json is missing")
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != line.get("sha256", hashlib.sha256(raw).hexdigest()):
            raise ExportError(f"{name}.json was changed after the export")
        try:
            listed = json.loads(raw)
        except ValueError:
            raise ExportError(f"{name}.json is not whole") from None
        found = {d["name"].rsplit("/", 1)[1]: decode({"mapValue": {"fields": d.get("fields", {})}}) for d in listed}
        if not len(found) == len(listed) == line["docs"] + line["missingParents"]:
            raise ExportError(f"{name}.json has {len(found)} documents, the export wrote {line['docs']}")
        return found


def instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def moment(text: str) -> datetime:
    """The time of a synced row: milliseconds, cut like the ones in its id. Two rows of one moment are ordered by id."""
    full = instant(text)
    return full.replace(microsecond=full.microsecond // 1000 * 1000)


# -- ids ---------------------------------------------------------------------------------------------------------------

def uuid7(created: datetime, tail: int) -> uuid.UUID:
    """tail: 74 bits."""
    ms = int(created.timestamp() * 1000)
    return uuid.UUID(int=ms << 80 | 7 << 76 | (tail >> 62) << 64 | 2 << 62 | tail & (1 << 62) - 1)


def id_of(old_id: str, created: datetime) -> uuid.UUID:
    """The same old id gives the same new one, and rows of one moment keep the order they had: 12 base62 digits fit."""
    number = 0
    for char in old_id[:12]:
        number = number * 62 + BASE62[char]
    return uuid7(created, number)


def account_id(uid: str, created: datetime, attempt: int) -> uuid.UUID:
    """Every copy that replaces a discarded one has an id of its own: the phones of the old one have to notice."""
    return id_of(uid, created + timedelta(milliseconds=attempt))


def id_for(label: str, created: datetime) -> uuid.UUID:
    return uuid7(created, int.from_bytes(hashlib.sha256(label.encode()).digest()[:10]) >> 6)


# -- cleaning ----------------------------------------------------------------------------------------------------------

def rounded(value, step="0.001"):
    return None if value is None else Decimal(value).quantize(Decimal(step), ROUND_HALF_UP)


def text(value):
    return value if value and value.strip() else None


def bare(path):
    return path.rsplit("/", 1)[-1] if path else None


def identity(name, brand) -> str:
    return "|".join(" ".join((s or "").lower().split()) for s in (name, brand))


def image_slug(url):
    return unquote(url.split("/v1/image/", 1)[1]) if url and "/v1/image/" in url else None


def photo_id(url):
    return url.split("/v1/recipe-image/", 1)[1] if url and "/v1/recipe-image/" in url else None


def sizes_in(name: str) -> set:
    """The pack sizes a product name states, in g or ml: "90г", "0,5л", "4x25г" (both 25 and 100)."""
    found = set()
    for count, number, unit in SIZE.findall(name):
        one = Decimal(number.replace(",", ".")) * TO_GRAMS.get(unit.lower(), 1)
        found |= {one, one * int(count or 1)}
    return found


class Account:
    """One account, as rows of the new tables."""

    def __init__(self, uid: str, email: str, export: Path, catalogue: dict, attempt: int = 0):
        source = Export(export)
        read = lambda name: source.documents(f"users/{uid}/{name}")
        self.uid, self.email, self.catalogue = uid, email, catalogue
        unknown = source.collections(uid) - set(REQUIRED)
        if unknown:
            raise ExportError(f"collections nobody knows: {unknown}")
        self.user = source.documents("users")[uid]
        self.src = {name: read(name) for name in REQUIRED}
        self.attempt, self.id = attempt, account_id(uid, instant(self.user["createdAt"]), attempt)
        self.rules = Counter()
        self.rows = defaultdict(list)
        self.foods = {}  # new id -> row
        self.food_by_old = {}
        self.eaten = defaultdict(list)
        for entry in self.src["diary"].values():
            self.eaten[bare(entry.get("foodId"))].append(entry)
        for entries in self.eaten.values():
            entries.sort(key=lambda e: instant(e["createdAt"]))
        self.load_user()
        self.load_foods()
        self.load_deleted_foods()
        self.load_ingredients()
        self.load_recipes()
        self.load_diary()
        self.drop_unused_foods()
        self.rows["foods"] = [tuple(f.values()) for f in self.foods.values()]

    def count(self, rule: str):
        self.rules[rule] += 1

    def load_user(self):
        for legacy in sorted({"username", "shareLibrary"} & self.user.keys()):
            self.count(f"users: legacy field dropped: {legacy}")
        self.rows["users"].append((self.id, self.email, instant(self.user["createdAt"])))

        (_, p), = self.src["private"].items()
        if not self.user.get("profileComplete"):
            raise ExportError("an account that never finished the onboarding")
        manual = p.get("manualMacrosG")
        split = p["macroSplit"]
        if manual:
            energy = manual["p"] * 4 + manual["f"] * 9 + manual["c"] * 4
            follows = all(abs(manual[k] * n / energy - split[k]) < Decimal("1e-6") for k, n in (("p", 4), ("f", 9), ("c", 4)))
        else:
            follows = [round(split[k], 6) for k in "pfc"] == [Decimal("0.3"), Decimal("0.3"), Decimal("0.4")]
        if not follows:
            raise ExportError("a macro split that does not follow from the target")
        self.count("profile: macro split dropped, it follows from the target")
        self.rows["profiles"].append((
            self.id, text(self.user.get("displayName")),
            {"preferNotToSay": "prefer_not_to_say"}.get(p["sex"], p["sex"]),
            instant(p["dateOfBirth"]).astimezone(HOME).date(), rounded(p["heightCm"], "0.1"),
            {"veryActive": "very_active"}.get(p["activity"], p["activity"]), p["goal"],
            rounded(p.get("targetKg"), "0.1"),
            None if p.get("deficitPct") is None else int(abs(p["deficitPct"]) * 100 + Decimal("0.5")),
            None if p.get("manualDailyKcal") is None else int(p["manualDailyKcal"]),
            *(rounded(manual[k]) if manual else None for k in "pfc"),
        ))
        for day, target in p.get("targetHistory", {}).items():
            self.rows["daily_targets"].append((self.id, day, int(target["kcal"]), *(rounded(target[k]) for k in "pfc")))
        for day, w in self.src["weights"].items():
            self.rows["weights"].append((self.id, day, rounded(w["kg"], "0.1")))

    # -- products

    def nutrition(self, m: dict, where: str) -> tuple:
        """(kcal, protein, fat, carbs). All three macros 0 with calories is how the app wrote "unknown"."""
        kcal, *macros = (rounded(m[k]) for k in MACROS)
        if kcal > 0 and not any(macros):
            self.count(f"unknown macros to NULL: {where}")
            return kcal, None, None, None
        return kcal, *macros

    def barcode(self, raw, where: str):
        if raw is None:
            return None
        if raw.startswith("novus"):
            self.count(f"barcode: Novus shop code dropped, the slug has it: {where}")
            return None
        if not re.fullmatch(r"[0-9]{1,14}", raw):
            raise ExportError("a barcode of an unknown shape")
        self.count(f"barcode: {'kept' if len(raw) == 14 else 'padded to 14'}: {where}")
        return raw.zfill(14)

    def source(self, raw, slug, where: str):
        """The app writes "zakaz" for every shop it does not know, so the slug names the real one. A picture found later
        for a product of Gemini or of the user does not change who gave the numbers."""
        named = re.split("[:-]", slug)[0] if slug else None
        if raw is None or raw in CATALOGUES and named and named != raw:
            if raw:
                self.count(f"source: corrected, the slug names another shop: {where}")
            return named
        return "user_created" if raw == "userCreated" else raw

    def sizes(self, old_id, f, slug, source) -> tuple:
        """(serving, pack) out of a field that has held a serving, a pack and the first logged amount.

        A value is kept unless something shows that the user did not choose it."""
        value, pack = f.get("defaultServingG"), rounded(f.get("packageG"), "0.1")
        if value is None or value <= 0:
            return None, pack
        created, updated = instant(f["createdAt"]), instant(f["updatedAt"])
        amounts = [e["grams"] for e in self.eaten[old_id]]
        before = [e["grams"] for e in self.eaten[old_id] if instant(e["createdAt"]) < SERVING_ROW_SINCE]
        times = amounts.count(value)
        old = created < SERVING_ROW_SINCE
        known = self.catalogue.get(slug, ())
        if value == 100:
            fate, why = "dropped", "A  100 g, the app shows no serving for it"
        elif updated >= SERVING_ROW_SINCE and updated - created > timedelta(minutes=1):
            fate, why = "kept", "B  the product was edited after the Serving row appeared"
        elif source not in CATALOGUES:
            fate, why = "kept", f"C  from {source}, which gives real servings"
        elif value in sizes_in(f["name"]):
            fate, why = "pack", "D  the size of the pack in the name"
        elif value in known:
            fate, why = "pack", "E  the size of the pack in the catalogue"
        elif not times:
            fate, why = "kept", f"F  never logged with it, created {'before' if old else 'since'} 2026-08-18"
        elif times == len(amounts):
            fate, why = "kept", "G  always logged with it, " + ("twice or more" if times > 1 else "logged once")
        elif times > 1:
            fate, why = "kept", "H  logged with it twice or more, among other amounts"
        elif not old:
            fate, why = "kept", "I  logged with it once among other amounts, created since 2026-08-18"
        elif value not in before[:1] + before[-1:]:
            fate, why = "kept", "J  an old product, logged with it once among other amounts, not the first nor the last"
        else:
            fate, why = "dropped", "K  an old product, logged with it once, as the first or the last amount before 2026-08-18"
        self.count(f"serving: {why}: {fate}")
        self.count(f"serving, in all: {fate}")
        if fate == "pack":
            return None, pack or rounded(value, "0.1")
        return rounded(value, "0.1") if fate == "kept" else None, pack

    def add_food(self, new_id, in_library, v, macros, *, slug, source, code, sizes=(None, None), used=None, created):
        self.foods[new_id] = dict(
            user_id=self.id, id=new_id, in_library=in_library, name=v["name"], brand=text(v.get("brand")), source=source,
            catalog_slug=slug, has_image=slug is not None and image_slug(v.get("imageURL")) == slug, emoji=text(v.get("emoji")), barcode=code,
            is_liquid=bool(v.get("isLiquid")), kcal=macros[0], p=macros[1], f=macros[2], c=macros[3],
            serving_g=sizes[0], package_g=sizes[1], last_used=used, created_at=created)
        return self.foods[new_id]

    def load_foods(self):
        """Library products. Of two with one slug or barcode the one with a slug stays, then the older one: a rule that
        does not depend on what was logged since."""
        src = self.src["foods"]
        slugs = {i: f.get("slug") or image_slug(f.get("imageURL")) for i, f in src.items()}
        taken = {}
        for old_id in sorted(src, key=lambda i: (slugs[i] is None, instant(src[i]["createdAt"]), i)):
            f, slug = src[old_id], slugs[old_id]
            if slug and not f.get("slug"):
                self.count("foods: slug recovered from the picture")
            code = self.barcode(f.get("barcode"), "foods")
            source = self.source(f["source"], slug, "foods")
            keys = [k for k in (slug and ("slug", slug), code and ("barcode", code)) if k]
            same = next((taken[k] for k in keys if k in taken), None)
            sizes = self.sizes(old_id, f, slug, source)
            if same:
                self.food_by_old[old_id] = same
                kept = self.foods[same]
                if sizes[0] and kept["serving_g"] and sizes[0] != kept["serving_g"]:
                    self.count("foods: a merged product had another serving, the remaining product keeps its own")
                kept["serving_g"], kept["package_g"] = kept["serving_g"] or sizes[0], kept["package_g"] or sizes[1]
                self.count("foods: merged, the same barcode or slug as another product")
                continue
            new_id = id_of(old_id, instant(f["createdAt"]))
            taken.update(dict.fromkeys(keys, new_id))
            self.food_by_old[old_id] = new_id
            food = self.add_food(new_id, True, f, self.nutrition(f["per100g"], "foods"), slug=slug, source=source, code=code,
                                 sizes=sizes, created=moment(f["createdAt"]))
            if not food["emoji"]:
                food["emoji"] = next((e["emoji"] for e in reversed(self.eaten[old_id]) if text(e.get("emoji"))), None)
                if food["emoji"]:
                    self.count("foods: emoji recovered from an entry")
            self.count("foods: library product")
            if not self.eaten[old_id]:
                self.count("foods: library product that was never logged, kept")

    def load_deleted_foods(self):
        """A product deleted from the library comes back out of its entries, outside the library."""
        for old_id, entries in self.eaten.items():
            if old_id is None or old_id in self.food_by_old:
                continue
            newest = entries[-1]
            implied = [{k: e["cachedMacros"][k] * 100 / e["grams"] for k in MACROS} for e in entries]
            if any(abs(i[k] - implied[-1][k]) > max(Decimal("0.01"), implied[-1][k] / 1000) for i in implied for k in MACROS):
                self.count("deleted products: entries disagree, the newest wins")
            slug = image_slug(newest.get("imageURL"))
            created = moment(entries[0]["createdAt"])
            new_id = id_of(old_id, created)
            self.food_by_old[old_id] = new_id
            self.add_food(new_id, False, newest, self.nutrition(implied[-1], "deleted products"), slug=slug,
                          source=self.source(None, slug, ""), code=None, created=created)
            self.count("deleted products: rebuilt from their entries")

    def find(self, slug, code, name, brand, macros):
        """A product with this identity and the same numbers; the library first."""
        same = [f for f in self.foods.values()
                if (code and f["barcode"] == code or slug and f["catalog_slug"] == slug
                    or identity(f["name"], f["brand"]) == identity(name, brand))
                and (f["kcal"], f["p"], f["f"], f["c"]) == macros]
        return max(same, key=lambda f: f["in_library"], default=None)

    def load_ingredients(self):
        self.origin = {}  # new id -> what the clean-up reports
        for old_id, i in self.src["ingredients"].items():
            slug, code = image_slug(i.get("imageURL")), self.barcode(i.get("barcode"), "ingredients")
            macros, used, created = self.nutrition(i["per100g"], "ingredients"), moment(i["lastUsedAt"]), moment(i["createdAt"])
            food = self.find(slug, code, i["name"], i.get("brand"), macros)
            if food:
                food["last_used"] = max(used, food["last_used"] or used)
                food["emoji"] = food["emoji"] or text(i.get("emoji"))
                self.count("ingredients: merged into a product with the same numbers")
            else:
                food = self.add_food(id_of(old_id, created), False, i, macros, slug=slug, code=code, used=used, created=created,
                                     source=self.source(i["source"], slug, "ingredients"))
                self.origin[food["id"]] = food["source"]
                self.count("ingredients: product outside the library")
            self.food_by_old[f"ingredient/{old_id}"] = food["id"]

    def load_recipes(self):
        self.recipe_by_old = {}
        for old_id, d in self.src["dishes"].items():
            created = moment(d["createdAt"])
            recipe_id = self.recipe_by_old[old_id] = id_of(old_id, created)
            if not d["ingredients"]:
                raise ExportError("a recipe without ingredients")
            self.rows["recipes"].append((
                self.id, recipe_id, True, d["name"], text(d.get("descriptionText")), text(d.get("emoji")), photo_id(d.get("imageURL")),
                bool(d.get("isLiquid")), rounded(d.get("cookedWeightG"), "0.1"), created))
            for position, row in enumerate(d["ingredients"]):
                label = f"{old_id}/{position}"
                slug, macros = image_slug(row.get("imageURL")), self.nutrition(row["per100g"], "recipe rows")
                food = self.foods.get(self.food_by_old.get(f"ingredient/{bare(row.get('ingredientId'))}"))
                rule = "linked by id"
                if not food or (food["kcal"], food["p"], food["f"], food["c"]) != macros:
                    known = food or any(identity(f["name"], f["brand"]) == identity(row["name"], row.get("brand"))
                                        or slug and f["catalog_slug"] == slug for f in self.foods.values())
                    food, rule = self.find(slug, None, row["name"], row.get("brand"), macros), "found by name and numbers"
                    if food is None:
                        food = self.add_food(id_for(label, created), False, row, macros, slug=slug, code=None, created=created,
                                             source=self.source(row.get("source"), slug, "recipe rows"))
                        rule = "new product, other numbers than the known one" if known else "new product, known nowhere"
                self.count(f"recipe rows: {rule}")
                self.rows["recipe_ingredients"].append(
                    (self.id, id_for(f"row/{label}", created), recipe_id, food["id"], position, rounded(row["grams"], "0.1")))

    def load_diary(self):
        for old_id, e in self.src["diary"].items():
            food, recipe = bare(e.get("foodId")), bare(e.get("dishId"))
            if recipe and recipe not in self.recipe_by_old:
                raise ExportError("an entry of a deleted recipe")
            created = moment(e["createdAt"])
            self.rows["diary_entries"].append((
                self.id, id_of(old_id, created), e["day"], {"other": "snacks", "snack": "snacks"}.get(e["meal"], e["meal"]),
                self.food_by_old[food] if food else None, self.recipe_by_old[recipe] if recipe else None,
                rounded(e["grams"], "0.1"), *self.nutrition(e["cachedMacros"], "entries"), created))
            self.count("diary: " + ("of a recipe" if recipe else "of a product" if food in self.src["foods"] else "of a deleted product"))
            self.count_what_changes(e, food, recipe)

    def count_what_changes(self, e, food, recipe):
        """What an entry said about its product and no longer says itself."""
        if food:
            now = self.foods[self.food_by_old[food]]
            shown = {"name": now["name"], "brand": now["brand"], "unit": now["is_liquid"],
                     "picture": now["catalog_slug"] if now["has_image"] else None}
        else:
            d = self.src["dishes"][recipe]
            shown = {"name": d["name"], "brand": None, "unit": bool(d.get("isLiquid")), "picture": d.get("imageURL")}
        said = {"name": e["name"], "brand": text(e.get("brand")), "unit": bool(e.get("isLiquid")),
                "picture": image_slug(e.get("imageURL")) if food else e.get("imageURL")}
        for field in shown:
            if said[field] != shown[field]:
                self.count(f"entries: {field} now follows the {'product' if food else 'recipe'}")

    def drop_unused_foods(self):
        """Outside the library a product lives only as long as an entry or a recipe needs it."""
        used = {row[4] for row in self.rows["diary_entries"]} | {row[3] for row in self.rows["recipe_ingredients"]}
        for new_id in [i for i, f in self.foods.items() if not f["in_library"] and i not in used]:
            del self.foods[new_id]
            self.count(f"clean-up: ingredient used nowhere, not imported, from {self.origin[new_id]}")


# -- writing -----------------------------------------------------------------------------------------------------------

TABLES = {  # table: (key columns, other columns); the order is the order of the references
    "profiles": ("user_id", "display_name sex date_of_birth height_cm activity goal target_weight_kg pace_percent manual_kcal "
                            "manual_protein_g manual_fat_g manual_carbs_g"),
    "daily_targets": ("user_id first_day", "kcal protein_g fat_g carbs_g"),
    "weights": ("user_id day", "kg"),
    "foods": ("user_id id", "in_library name brand source catalog_slug has_image emoji barcode is_liquid kcal_per_100 protein_per_100 "
                            "fat_per_100 carbs_per_100 serving_g package_g last_used_in_recipe_at created_at"),
    "recipes": ("user_id id", "in_library name description emoji photo_id is_liquid cooked_weight_g created_at"),
    "recipe_ingredients": ("user_id id", "recipe_id food_id position grams"),
    "diary_entries": ("user_id id", "day meal food_id recipe_id grams kcal protein_g fat_g carbs_g created_at"),
}
DELETED = "one of these accounts was deleted by its owner"
WOULD_DELETE = "rows are in the database and not in the export"
RESTORED = "this database was restored and the phones may have more than the export: start the service first"
APP_WROTE = "the app has already written to one of these accounts"
NO_PHOTO = "a recipe photo is not on the server"
REAL = "one of these accounts was imported for real: --trial and --discard-app-changes are over"

LOCK_AND_GUARD = f"""
SELECT pg_advisory_xact_lock(hashtext('caloriest-import')) \\g /dev/null
DO $$ BEGIN
    -- The lock first: a change of the app that is under way ends before the guard looks, and a later one waits.
    PERFORM FROM users WHERE id IN (SELECT user_id FROM owner_map) ORDER BY id FOR UPDATE;
    -- A deletion takes the user and the line in imported_accounts away, so it looks like a first import.
    IF EXISTS (SELECT FROM deleted_accounts JOIN owner_map USING (user_id)) THEN
        RAISE EXCEPTION '{DELETED}';
    END IF;
    IF EXISTS (SELECT FROM users u JOIN owner_map o ON o.user_id = u.id LEFT JOIN imported_accounts i ON i.user_id = u.id
               WHERE i.revision IS DISTINCT FROM u.revision) THEN
        RAISE EXCEPTION '{APP_WROTE}';
    END IF;
    -- A restored account waits for a phone that is ahead of it. A new revision would send that phone to the download.
    IF EXISTS (SELECT FROM users JOIN owner_map ON user_id = id, jsonb_each_text(lineage) AS state (epoch, at)
               WHERE revision > 0 AND at::bigint = revision) THEN
        RAISE EXCEPTION '{RESTORED}';
    END IF;
    IF (SELECT is_trial FROM kind) AND EXISTS (SELECT FROM imported_accounts JOIN owner_map USING (firebase_uid) WHERE NOT trial) THEN
        RAISE EXCEPTION '{REAL}';
    END IF;
END $$;
-- A user that exists is never touched: the e-mail and the Apple fields may have been set since.
INSERT INTO users (id, email, created_at) SELECT user_id, email, created_at FROM owner_map ON CONFLICT (id) DO NOTHING;
INSERT INTO imported_accounts (user_id, firebase_uid, revision, trial) SELECT user_id, firebase_uid, 0, is_trial FROM owner_map, kind
    ON CONFLICT (user_id) DO UPDATE SET trial = EXCLUDED.trial;
CREATE TEMP TABLE touched (user_id uuid) ON COMMIT DROP;
CREATE TEMP TABLE gone (name text, rows bigint) ON COMMIT DROP;
"""
# The copy goes as a deleted account does, so its phones hear 410. The identity moves to the new one, which the import fills.
DISCARD = f"""
DO $$ BEGIN
    PERFORM FROM users JOIN discarded ON id = old_id ORDER BY id FOR UPDATE OF users;
    IF EXISTS (SELECT FROM discarded LEFT JOIN users ON id = old_id LEFT JOIN imported_accounts ON user_id = old_id
               WHERE users.revision IS DISTINCT FROM seen OR trial IS DISTINCT FROM true) THEN
        RAISE EXCEPTION '{APP_WROTE} meanwhile: start again';
    END IF;
END $$;
CREATE TEMP TABLE identity ON COMMIT DROP AS SELECT new_id, users.* FROM users JOIN discarded ON id = old_id;
DELETE FROM users WHERE id IN (SELECT old_id FROM discarded);
INSERT INTO users (id, email, created_at, apple_sub, apple_refresh_token, apple_linked_at)
    SELECT new_id, email, created_at, apple_sub, apple_refresh_token, apple_linked_at FROM identity;
INSERT INTO imported_accounts (user_id, firebase_uid, revision, trial) SELECT new_id, firebase_uid, 0, true FROM discarded;
UPDATE account_links SET target_id = new_id, revision_at_link = 1 FROM discarded WHERE target_id = old_id;
"""
PHOTOS = """
SELECT 'photos and shares: owner set', claim_old_uploads();
CREATE TEMP TABLE no_photo ON COMMIT DROP AS SELECT r.user_id, r.id FROM new_recipes r WHERE photo_id IS NOT NULL
    AND NOT EXISTS (SELECT FROM recipe_images i WHERE (i.user_id, i.id) = (r.user_id, r.photo_id));
SELECT 'recipes: photo not on the server', count(*) FROM no_photo;
"""
STOP_WITHOUT_PHOTO = f"DO $$ BEGIN IF EXISTS (SELECT FROM no_photo) THEN RAISE EXCEPTION '{NO_PHOTO}'; END IF; END $$;"
FORGET_PHOTOS = "UPDATE new_recipes r SET photo_id = NULL FROM no_photo n WHERE (n.user_id, n.id) = (r.user_id, r.id);"
STOP_BEFORE_DELETING = f"""
DO $$ BEGIN IF EXISTS (SELECT FROM gone) THEN
    RAISE EXCEPTION '% {WOULD_DELETE}: %', (SELECT sum(rows) FROM gone), (SELECT string_agg(name || ' ' || rows, ', ' ORDER BY name) FROM gone);
END IF; END $$;
"""
# A row that stays may give its barcode or slug to another one, so it leaves the library before the new rows come.
FREE_LIBRARY_KEYS = """
WITH x AS (UPDATE foods t SET in_library = false FROM new_foods n WHERE (n.user_id, n.id) = (t.user_id, t.id) AND t.in_library
    AND (n.in_library, n.barcode, n.catalog_slug) IS DISTINCT FROM (t.in_library, t.barcode, t.catalog_slug) RETURNING t.user_id)
INSERT INTO touched SELECT DISTINCT user_id FROM x;
"""
FINISH = """
SET CONSTRAINTS ALL IMMEDIATE;
-- An account that was made again, empty, after a restore (revision 0) and is imported now: the phones' copies grew out of
-- this import, so one that is ahead of it may still give its copy back.
WITH x AS (UPDATE users SET revision = revision + 1, lineage = CASE revision WHEN 0 THEN coalesce(
               (SELECT jsonb_object_agg(epoch, 1) FROM jsonb_object_keys(lineage) AS epoch), '{}') ELSE lineage END
           WHERE id IN (SELECT user_id FROM touched) RETURNING id, revision),
     y AS (UPDATE imported_accounts i SET revision = x.revision, imported_at = now() FROM x WHERE i.user_id = x.id)
SELECT 'users: revision raised', count(*) FROM x;
"""


def copy_text(value) -> str:
    if value is None:
        return "\\N"
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def copy(table: str, columns: str, rows) -> str:
    body = "".join("\t".join(map(copy_text, row)) + "\n" for row in rows)
    return f"COPY {table} ({', '.join(columns.split())}) FROM STDIN;\n{body}\\.\n"


def deletion(table: str, keys: str) -> str:
    new, old = (", ".join(f"{t}.{k}" for k in keys.split()) for t in "nt")
    return f"""WITH x AS (DELETE FROM {table} t USING owner_map o WHERE t.user_id = o.user_id
        AND NOT EXISTS (SELECT FROM new_{table} n WHERE ({new}) = ({old})) RETURNING t.user_id),
        y AS (INSERT INTO touched SELECT DISTINCT user_id FROM x),
        z AS (INSERT INTO gone SELECT '{table}', count(*) FROM x HAVING count(*) > 0)
        SELECT '{table}: gone from the export', count(*) FROM x HAVING count(*) > 0;"""


def upsert(table: str, keys: str, others: str) -> str:
    listed = ", ".join(f"{keys} {others}".split())
    pairs = ", ".join(f"{c} = EXCLUDED.{c}" for c in others.split())
    old, new = (", ".join(f"{p}.{c}" for c in others.split()) for p in ("t", "EXCLUDED"))
    return f"""WITH x AS (INSERT INTO {table} AS t ({listed}) SELECT {listed} FROM new_{table}
        ON CONFLICT ({', '.join(keys.split())}) DO UPDATE SET {pairs} WHERE ROW({old}) IS DISTINCT FROM ROW({new})
        RETURNING t.user_id, xmax = 0 AS added),
        y AS (INSERT INTO touched SELECT DISTINCT user_id FROM x)
        SELECT '{table}: added / changed', count(*) FILTER (WHERE added) || ' / ' || count(*) FILTER (WHERE NOT added) FROM x;"""


def script(accounts, *, trial=False, discarded=(), allow_missing_photos=False, allow_deletions=False, dry_run=False) -> str:
    out = ["BEGIN;", "CREATE TEMP TABLE owner_map (user_id uuid, firebase_uid text, email text, created_at timestamptz) ON COMMIT DROP;",
           f"CREATE TEMP TABLE kind ON COMMIT DROP AS SELECT {trial} AS is_trial;",
           "CREATE TEMP TABLE discarded (old_id uuid, new_id uuid, firebase_uid text, seen bigint) ON COMMIT DROP;"]
    out.append(copy("owner_map", "user_id firebase_uid email created_at",
                    [(a.id, a.uid, *a.rows["users"][0][1:]) for a in accounts]))
    out.append(copy("discarded", "old_id new_id firebase_uid seen", discarded))
    for table, (keys, others) in TABLES.items():
        columns = f"{keys} {others}"
        out.append(f"CREATE TEMP TABLE new_{table} ON COMMIT DROP AS SELECT {', '.join(columns.split())} FROM {table} WITH NO DATA;")
        out.append(copy(f"new_{table}", columns, (row for a in accounts for row in a.rows[table])))
    out += [DISCARD] * bool(discarded) + [LOCK_AND_GUARD]
    out += [PHOTOS, FORGET_PHOTOS if trial or allow_missing_photos else STOP_WITHOUT_PHOTO]
    out += [deletion(table, keys) for table, (keys, _) in reversed(TABLES.items())]
    out += [FREE_LIBRARY_KEYS] if allow_deletions else [STOP_BEFORE_DELETING, FREE_LIBRARY_KEYS]
    out += [upsert(table, keys, others) for table, (keys, others) in TABLES.items()]
    out += [FINISH, "ROLLBACK;" if dry_run else "COMMIT;"]
    return "\n".join(out)


# -- running -----------------------------------------------------------------------------------------------------------

def connection(url: str) -> dict:
    """The environment of psql. libpq reads each part from a variable, so the URL is not in the list of processes."""
    parts = urlsplit(url)
    if parts.scheme not in ("postgresql", "postgres"):
        raise SystemExit("the database URL has to start with postgresql://")
    env = {"PGHOST": parts.hostname, "PGPORT": parts.port, "PGUSER": parts.username and unquote(parts.username),
           "PGPASSWORD": parts.password and unquote(parts.password), "PGDATABASE": unquote(parts.path[1:])}
    names = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY",
             "connect_timeout": "PGCONNECT_TIMEOUT", "options": "PGOPTIONS", "host": "PGHOST", "port": "PGPORT"}
    for name, value in parse_qsl(parts.query):
        if name not in names:
            raise SystemExit(f"the database URL has a parameter that is not supported: {name}")
        env[names[name]] = value
    return {**os.environ, **{k: str(v) for k, v in env.items() if v}}


def psql(sql: str, env: dict) -> str:
    result = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-F", "  ", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=terse"],
                            input=sql, text=True, capture_output=True, env=env)
    if result.returncode:
        # An error may quote a value of the row, so only its first line is shown, without the quoted text.
        first = (result.stderr.splitlines() or ["psql failed"])[0]
        raise DatabaseError(re.sub(r'(invalid input.*?: ).*', r"\1(hidden)", first))
    return result.stdout


def read_catalogue(source, env: dict) -> dict:
    """slug -> the sizes of a pack the catalogue gives. For a shop its default_serving_g is a small pack."""
    if source is None:
        return {}
    if source == "database":
        lines = psql("COPY (SELECT slug, default_serving_g, package_g FROM products) TO STDOUT (FORMAT csv, HEADER);", env).splitlines()
    else:
        lines = Path(source).read_text().splitlines()
    return {row["slug"]: {Decimal(v) for v in (row["default_serving_g"], row["package_g"]) if v} for row in csv.DictReader(lines)}


def attempts(uid: str, email: str, created: datetime, env: dict, args) -> tuple:
    """(which id the account gets, the copy that is discarded for it or None), after asking."""
    ids = {str(account_id(uid, created, n)): n for n in range(1000)}
    found = psql(f"SELECT user_id, trial, u.revision, u.revision - i.revision, apple_sub IS NOT NULL"
                 f" FROM imported_accounts i JOIN users u ON u.id = user_id WHERE firebase_uid = '{uid}';", env)
    deleted = {ids[user]: trial == "t" for user, trial in
               (line.split("  ") for line in psql("SELECT user_id, trial FROM deleted_accounts;", env).splitlines()) if user in ids}
    if not all(deleted.values()):
        raise DatabaseError(DELETED)
    free = next(n for n in range(1000) if n not in deleted)
    if not found:
        if not deleted:
            return dict(args.attempt).get(uid, 0), None
        if not args.discard_app_changes:
            raise DatabaseError(f"{DELETED}. It was a trial copy: --discard-app-changes imports it again")
        confirm(f"The trial copy of {email} was DELETED, in the new app or in the old one. It is imported again, and has to be linked again.", email)
        return free, None
    user, trial, revision, changes, linked = found.split("\n")[0].split("  ")
    if not args.discard_app_changes:
        return ids[user], None
    if trial != "t":
        raise NotDiscarded(REAL)
    if changes == "0" and linked != "t":  # no phone ever had it
        return ids[user], None
    confirm(f"{changes} change(s) that the new app wrote to the trial copy of {email} are THROWN AWAY, and what its phone has not sent yet.", email)
    free = next(n for n in range(1000) if n not in deleted and n != ids[user])
    return free, (user, account_id(uid, created, free), uid, revision)


def confirm(what: str, answer: str) -> None:
    print(f"\n*** ONLY FOR THE TRIAL ***\n{what}\nNothing brings that back.")
    if input(f"Type {answer} to go on: ").strip() != answer:
        raise NotDiscarded("not confirmed")


def load(export: Path, wanted, catalogue: dict, env: dict, args) -> tuple:
    source, emails, accounts, discarded = Export(export), Export(export).emails(), [], []
    for uid, email in wanted:
        if not (export / "users" / uid).is_dir():
            raise ExportError(f"no account with the full uid {uid}")
        if (emails.get(uid) or "").lower() != email.lower():
            raise ExportError(f"the account {uid} has another e-mail in the Auth export")
    users = source.documents("users")
    for uid, _ in wanted:
        attempt, copy_of_the_trial = attempts(uid, emails[uid], instant(users[uid]["createdAt"]), env, args)
        accounts.append(Account(uid, emails[uid], export, catalogue, attempt))
        discarded += [copy_of_the_trial] if copy_of_the_trial else []
    return accounts, discarded


def report(accounts):
    print("rows and rules, one column for each account")
    for table in TABLES:
        print("  " + "".join(f"{len(a.rows[table]):7}" for a in accounts) + f"  {table}")
    for rule in sorted({r for a in accounts for r in a.rules}):
        print("  " + "".join(f"{a.rules[rule]:7}" for a in accounts) + f"  {rule}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("export", type=Path)
    parser.add_argument("--account", nargs=2, action="append", required=True, metavar=("UID", "EMAIL"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--database-url-file", type=Path)
    parser.add_argument("--catalogue")
    parser.add_argument("--allow-missing-photos", action="store_true")
    parser.add_argument("--allow-deletions", action="store_true")
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--discard-app-changes", action="store_true")
    parser.add_argument("--attempt", nargs=2, action="append", default=[], metavar=("UID", "N"))
    args = parser.parse_args(argv)
    args.attempt = [(uid, int(n)) for uid, n in args.attempt]
    url = args.database_url_file.read_text().strip() if args.database_url_file else os.environ.get("DATABASE_URL")
    if not url:
        parser.error("set DATABASE_URL or give --database-url-file")
    env = connection(url)
    try:
        accounts, discarded = load(args.export, args.account, read_catalogue(args.catalogue, env), env, args)
        report(accounts)
        if not Export(args.export).sealed:
            print("this export has no checksums: missing files and documents were looked for, changed fields were not")
        print("\ndatabase" + (", dry run" if args.dry_run else ""))
        print(psql(script(accounts, trial=args.trial, discarded=discarded, allow_missing_photos=args.allow_missing_photos,
                          allow_deletions=args.allow_deletions, dry_run=args.dry_run), env), end="")
    except DatabaseError as error:
        print(error, file=sys.stderr)
        return next((code for text, code in ((APP_WROTE, 4), (RESTORED, 4), (NO_PHOTO, 5), (WOULD_DELETE, 6), (DELETED, 7), (REAL, 8)) if text in str(error)), 1)
    except (NotDiscarded, EOFError) as refused:
        print(f"nothing was changed: {refused}", file=sys.stderr)
        return 8
    except (ExportError, KeyError, ValueError, OSError) as error:
        print(f"the export: {type(error).__name__}: {error if isinstance(error, ExportError) else 'an unexpected shape'}", file=sys.stderr)
        return 3
    for number, account in enumerate(accounts, 1):
        if account.attempt:
            print(f"account {number}: a restore of a backup from before this import needs --attempt UID {account.attempt}")
    if args.trial:
        print("*** A TRIAL COPY *** the person goes on in the old app; the import on the day of the switch replaces this one")
    print("rolled back" if args.dry_run else "committed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
