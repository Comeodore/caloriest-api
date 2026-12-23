"""Compares a raw Firestore export with the database after import.py. Shares no code with it.

    DATABASE_URL=postgresql://... python3 -I checks.py EXPORT_DIR UID [UID ...] [--catalogue FILE.csv] [--quiet]

Every check counts faults; the exit code is 1 when one is not 0. Prints counts and names of checks, never values.
Each rule of the import is written here a second time, from its description. A change of a rule belongs in both files.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal as D
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SPLIT = datetime(2026, 8, 18, tzinfo=timezone.utc)
DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
SHOP = ("zakaz", "silpo", "varus", "off")


# -- both sides --------------------------------------------------------------------------------------------------------

def plain(v):
    kind = next(iter(v))
    x = v[kind]
    return {"mapValue": lambda: {k: plain(y) for k, y in x.get("fields", {}).items()},
            "arrayValue": lambda: [plain(y) for y in x.get("values", [])],
            "integerValue": lambda: D(x), "doubleValue": lambda: D(repr(x) if isinstance(x, float) else x),
            "timestampValue": lambda: moment(x), "nullValue": lambda: None}.get(kind, lambda: x)()


def moment(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def read(export, *path):
    """The documents of one collection. What the export says about itself is a check like any other: a file that is not
    there, or has other documents than it had, must not pass for a person without data."""
    said = [x for x in json.loads((export / "_summary.json").read_text())["summary"] if x["path"] == "/".join(path)]
    file = export.joinpath(*path[:-1], path[-1] + ".json")
    if not said:
        sys.exit(f"FAULT  {path[-1]}: the export does not say how many there were")
    body = file.read_bytes() if file.is_file() else b"[]"
    try:
        docs = json.loads(body)
    except ValueError:
        docs = []
    names = {d["name"] for d in docs}
    if len(names) != said[0]["docs"] + said[0]["missingParents"] or len(names) != len(docs):
        sys.exit(f"FAULT  {path[-1]}: {len(names)} documents, the export wrote {said[0]['docs']}")
    if "sha256" in said[0] and hashlib.sha256(body).hexdigest() != said[0]["sha256"]:
        sys.exit(f"FAULT  {path[-1]}: changed after the export")
    return {d["name"].split("/")[-1]: {k: plain(v) for k, v in d.get("fields", {}).items()} for d in docs}


def rows(sql):
    url = urlsplit(os.environ["DATABASE_URL"])
    env = {**os.environ, "PGHOST": url.hostname or "", "PGPORT": str(url.port or 5432), "PGUSER": unquote(url.username or ""),
           "PGPASSWORD": unquote(url.password or ""), "PGDATABASE": url.path[1:], "PGTZ": "UTC"}
    done = subprocess.run(["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", f"SELECT coalesce(json_agg(x), '[]') FROM ({sql}) x"],
                          capture_output=True, text=True, env=env)
    if done.returncode:
        sys.exit("the database did not answer a check: " + done.stderr.splitlines()[0])
    return json.loads(done.stdout, parse_float=D, parse_int=D)


# -- the rules, a second time ------------------------------------------------------------------------------------------

def new_id(old, at):
    """UUIDv7: the millisecond of the creation, then the first 12 characters of the old id as a base 62 number."""
    n = sum(DIGITS.index(c) * 62 ** (11 - i) for i, c in enumerate(old[:12]))
    ms = (at - EPOCH) // timedelta(milliseconds=1)
    h = f"{ms:012x}7{n >> 62:03x}{(n & (1 << 62) - 1) | 1 << 63:016x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def r(x, places):
    return None if x is None else x.quantize(D(1).scaleb(-places), ROUND_HALF_UP)


def last(path):
    return path.split("/")[-1] if path else None


def packshot(url):
    return unquote(url.partition("/v1/image/")[2]) or None if url else None


def photo(url):
    return url.partition("/v1/recipe-image/")[2] or None if url else None


def numbers(m):
    """Calories without any macro meant that the macros are not known."""
    k = [r(m[x], 3) for x in ("kcal", "p", "f", "c")]
    return (k[0], None, None, None) if k[0] > 0 and k[1] == k[2] == k[3] == 0 else tuple(k)


def who(name, brand):
    return (" ".join(name.lower().split()), " ".join((brand or "").lower().split()))


def code14(raw):
    return raw.rjust(14, "0") if raw and not raw.startswith("novus") else None


def origin(said, slug):
    shop = re.match(r"[a-z]+", slug).group() if slug else None
    if said is None or said in SHOP and shop:
        return shop
    return {"userCreated": "user_created"}.get(said, said)


def pack_in_name(name, value):
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(кг|kg|л|l|мл|ml|гр|г|g)(?![\w])", name, re.I):
        one = D(m[1].replace(",", ".")) * (1000 if m[2].lower() in ("кг", "kg", "л", "l") else 1)
        times = re.search(r"(\d+)\s*(?:шт)?\s*[xх×*]\s*$", name[:m.start()], re.I)
        if value == one or times and value == one * int(times[1]):
            return True
    return False


def serving_fate(f, source, amounts, amounts_before, catalogue_sizes):
    """'none', 'kept', 'pack' or 'dropped' for the stored value."""
    v = f.get("defaultServingG")
    if v is None or v <= 0:
        return "none"
    if v == 100:
        return "dropped"
    edited = f["updatedAt"] >= SPLIT and f["updatedAt"] > f["createdAt"] + timedelta(minutes=1)
    if edited or source not in SHOP:
        return "kept"
    if pack_in_name(f["name"], v) or v in catalogue_sizes:
        return "pack"
    artefact = (f["createdAt"] < SPLIT and amounts.count(v) == 1 and len(amounts) > 1
                and amounts_before and v in (amounts_before[0], amounts_before[-1]))
    return "dropped" if artefact else "kept"


# -- one account -------------------------------------------------------------------------------------------------------

class Checks:
    def __init__(self):
        self.faults, self.sizes = Counter(), Counter()

    def that(self, name, ok):
        self.sizes[name] += 1
        self.faults[name] += not ok

    def same_set(self, name, expected, actual):
        """Counts what is missing and what is too much."""
        expected, actual = Counter(list(expected)), Counter(list(actual))
        self.sizes[name] += sum(expected.values())
        self.faults[name] += sum((expected - actual).values()) + sum((actual - expected).values())


def check_account(uid, export, catalogue, t):
    said = {x["path"].split("/")[2] for x in json.loads((export / "_summary.json").read_text())["summary"] if x["path"].startswith(f"users/{uid}/")}
    t.same_set("export: the files are the ones it lists", said, {p.stem for p in (export / "users" / uid).iterdir()})
    src = {c: read(export, "users", uid, c) for c in ("private", "weights", "foods", "ingredients", "dishes", "diary")}
    user = read(export, "users")[uid]
    said = json.loads((export / "_summary.json").read_text())
    if all("sha256" in x for x in said["summary"]) and \
            hashlib.sha256((export / "auth-users.json").read_bytes()).hexdigest() != said.get("files", {}).get("auth-users.json"):
        sys.exit("FAULT  auth-users.json: changed after the export, or not sealed")
    auth = json.loads((export / "auth-users.json").read_text())
    auth = {u["localId"]: u for u in (auth["users"] if isinstance(auth, dict) else auth)}
    # A trial copy that was thrown away gives the next one the id of a millisecond later.
    here = rows(f"SELECT user_id, trial FROM imported_accounts WHERE firebase_uid = '{uid}'")
    me = here[0]["user_id"] if here else new_id(uid, user["createdAt"])
    t.that("account: its id follows from the old one", me in {new_id(uid, user["createdAt"] + timedelta(milliseconds=n)) for n in range(1000)})
    trial = bool(here) and here[0]["trial"]
    table = lambda name, more="": rows(f"SELECT t.*{more} FROM {name} t WHERE user_id = '{me}'")
    at = lambda *names: "".join(f", (extract(epoch FROM {n}) * 1000000)::bigint AS {n}_us" for n in names)
    micro = lambda d: (d - EPOCH) // timedelta(microseconds=1)
    milli = lambda d: micro(d) // 1000 * 1000  # synced rows have no more

    # Account and profile
    t.that("account: its owner did not delete it", not rows(f"SELECT user_id FROM deleted_accounts WHERE user_id = '{me}'"))
    found = rows(f"SELECT u.*{at('created_at')}, i.firebase_uid, i.revision AS left_by_import FROM users u JOIN imported_accounts i ON i.user_id = u.id WHERE u.id = '{me}'")
    t.that("account: one user with the right id, e-mail, creation time and old uid", len(found) == 1 and
           (found[0]["email"] == auth[uid]["email"] or found[0]["apple_sub"] is not None) and found[0]["firebase_uid"] == uid
           and found[0]["created_at_us"] == micro(user["createdAt"]) and found[0]["revision"] == found[0]["left_by_import"] >= 1)
    p, = src["private"].values()
    grams = p.get("manualMacrosG") or {}
    born = p["dateOfBirth"].astimezone(ZoneInfo("Europe/Kyiv"))
    t.that("profile: the birthday was stored as midnight in Kyiv", (born.hour, born.minute) == (0, 0))
    want = {"display_name": user.get("displayName") or None, "date_of_birth": born.date().isoformat(),
            "sex": "prefer_not_to_say" if p["sex"] == "preferNotToSay" else p["sex"], "height_cm": r(p["heightCm"], 1),
            "activity": "very_active" if p["activity"] == "veryActive" else p["activity"], "goal": p["goal"],
            "target_weight_kg": r(p.get("targetKg"), 1), "pace_percent": r(abs(p["deficitPct"]) * 100, 0) if p.get("deficitPct") else None,
            "manual_kcal": p.get("manualDailyKcal"), "manual_protein_g": r(grams.get("p"), 3), "manual_fat_g": r(grams.get("f"), 3),
            "manual_carbs_g": r(grams.get("c"), 3)}
    got = table("profiles")
    for field, value in want.items():
        t.that("profile: every field", len(got) == 1 and got[0][field] == value)
    split = p["macroSplit"]
    kcal_of = {k: grams[k] * n for k, n in (("p", 4), ("f", 9), ("c", 4))} if grams else {"p": 30, "f": 30, "c": 40}
    t.that("profile: the dropped macro split follows from what is stored",
           all(abs(D(kcal_of[k]) / sum(kcal_of.values()) - split[k]) < D("1e-6") for k in "pfc"))
    t.same_set("daily targets: day, kcal and macros", [(d, x["kcal"], *(r(x[k], 3) for k in "pfc")) for d, x in (p.get("targetHistory") or {}).items()],
               [(x["first_day"], x["kcal"], x["protein_g"], x["fat_g"], x["carbs_g"]) for x in table("daily_targets")])
    t.same_set("weights: day and kg", [(d, r(w["kg"], 1)) for d, w in src["weights"].items()], [(w["day"], w["kg"]) for w in table("weights")])

    # Products
    foods = {f["id"]: f for f in table("foods", at("created_at", "last_used_in_recipe_at"))}
    for f in foods.values():
        f["numbers"] = tuple(f[k] for k in ("kcal_per_100", "protein_per_100", "fat_per_100", "carbs_per_100"))
    eaten = defaultdict(list)
    for e in sorted(src["diary"].values(), key=lambda e: e["createdAt"]):
        if e.get("foodId"):
            eaten[last(e["foodId"])].append(e)
    slug_of = {i: f.get("slug") or packshot(f.get("imageURL")) for i, f in src["foods"].items()}
    expected_food, library = {}, {}
    by_key = {}
    for i, f in sorted(src["foods"].items(), key=lambda x: (slug_of[x[0]] is None, x[1]["createdAt"], x[0])):
        keys = [k for k in (("s", slug_of[i]), ("b", code14(f.get("barcode")))) if k[1]]
        winner = next((by_key[k] for k in keys if k in by_key), i)
        if winner == i:
            by_key.update((k, i) for k in keys)
        library.setdefault(winner, []).append(i)
        expected_food[i] = new_id(winner, src["foods"][winner]["createdAt"])
    t.same_set("library: the ids", [expected_food[w] for w in library], [i for i, f in foods.items() if f["in_library"]])
    for w, group in library.items():
        f, row = src["foods"][w], foods.get(expected_food[w])
        if not row:
            continue
        source = origin(f["source"], slug_of[w])
        shown = f.get("emoji") or next((e["emoji"] for e in reversed(eaten[w]) if e.get("emoji")), None)
        ingredient_emoji = {i.get("emoji") for i in src["ingredients"].values()}
        t.that("library: name", row["name"] == f["name"])
        t.that("library: brand", row["brand"] == (f.get("brand") or None))
        t.that("library: calories and macros", row["numbers"] == numbers(f["per100g"]))
        t.that("library: barcode", row["barcode"] == code14(f.get("barcode")))
        t.that("library: slug", row["catalog_slug"] == slug_of[w])
        t.that("library: picture", (row["catalog_slug"] if row["has_image"] else None) == packshot(f.get("imageURL")))
        t.that("library: emoji", row["emoji"] == shown or shown is None and row["emoji"] in ingredient_emoji)
        t.that("library: source", row["source"] == source)
        t.that("library: g or ml", row["is_liquid"] == bool(f.get("isLiquid")))
        t.that("library: creation time", row["created_at_us"] == milli(f["createdAt"]))
        fates = []
        for i in group:
            x = src["foods"][i]
            amounts = [e["grams"] for e in eaten[i]]
            before = [e["grams"] for e in eaten[i] if e["createdAt"] < SPLIT]
            fates.append((serving_fate(x, origin(x["source"], slug_of[i]), amounts, before, catalogue.get(slug_of[i], ())), x))
        kept = next((r(x["defaultServingG"], 1) for fate, x in fates if fate == "kept"), None)
        pack = next((r(x.get("packageG") or x["defaultServingG"], 1) for fate, x in fates if fate == "pack" or x.get("packageG")), None)
        t.that("library: serving", row["serving_g"] == kept)
        t.that("library: pack", row["package_g"] == pack)
        for fate, x in fates:
            t.sizes[f"   (servings {fate})"] += 1

    # Entries
    diary = {e["id"]: e for e in table("diary_entries", at("created_at"))}
    dishes = {i: new_id(i, d["createdAt"]) for i, d in src["dishes"].items()}
    for i, group in eaten.items():
        if i not in expected_food:  # deleted from the library: rebuilt out of its entries, as the newest one had it
            expected_food[i] = new_id(i, group[0]["createdAt"])
            row, newest = foods.get(expected_food[i]), group[-1]
            slug = packshot(newest.get("imageURL"))
            per100 = numbers({k: v * 100 / newest["grams"] for k, v in newest["cachedMacros"].items()})
            t.that("deleted products: outside the library, as their newest entry had them", row and not row["in_library"] and
                   (row["name"], row["brand"], row["is_liquid"], row["catalog_slug"], row["has_image"], row["numbers"], row["source"],
                    row["barcode"], row["serving_g"], row["package_g"]) ==
                   (newest["name"], newest.get("brand") or None, bool(newest.get("isLiquid")), slug, bool(slug), per100, origin(None, slug),
                    None, None, None))
    ids = {i: new_id(i, e["createdAt"]) for i, e in src["diary"].items()}
    t.same_set("entries: the ids", ids.values(), diary)
    days, new_days = defaultdict(lambda: [D(0)] * 4), defaultdict(lambda: [D(0)] * 4)
    for i, e in src["diary"].items():
        days[e["day"]] = [a + e["cachedMacros"][k] for a, k in zip(days[e["day"]], ("kcal", "p", "f", "c"))]
        row = diary.get(ids[i])
        if not row:
            continue
        t.that("entries: day", row["day"] == e["day"])
        t.that("entries: meal", row["meal"] == ("snacks" if e["meal"] in ("other", "snack") else e["meal"]))
        t.that("entries: grams", row["grams"] == r(e["grams"], 1))
        got = (row["kcal"], row["protein_g"], row["fat_g"], row["carbs_g"])
        t.that("entries: calories and macros", got == numbers(e["cachedMacros"]))
        t.that("entries: time of logging", row["created_at_us"] == milli(e["createdAt"]))
        if e.get("foodId"):
            t.that("entries: point at the product their document named", row["recipe_id"] is None and row["food_id"] == expected_food[last(e["foodId"])])
            f = foods.get(row["food_id"])
            t.sizes["   (entries whose unit changes)"] += bool(f) and f["is_liquid"] != bool(e.get("isLiquid"))
            doc = src["foods"].get(last(e["foodId"]))
            t.that("entries: that product has the name or the code of the named one", f and (
                not doc and f["name"] == eaten[last(e["foodId"])][-1]["name"] or doc and (
                    f["name"] == doc["name"] or f["barcode"] == code14(doc.get("barcode")) or f["catalog_slug"] == slug_of[last(e["foodId"])])))
        else:
            t.that("entries: point at the recipe their document named", row["food_id"] is None and row["recipe_id"] == dishes.get(last(e["dishId"])))
    for row in diary.values():
        new_days[row["day"]] = [a + (row[k] or 0) for a, k in zip(new_days[row["day"]], ("kcal", "protein_g", "fat_g", "carbs_g"))]
    for day in days.keys() | new_days.keys():
        t.that("days: totals (0.01), and the calories shown", all(abs(a - b) < D("0.01") for a, b in zip(days[day], new_days[day]))
               and r(days[day][0], 0) == r(new_days[day][0], 0))
    was = sorted(src["diary"], key=lambda i: (src["diary"][i]["day"], src["diary"][i]["createdAt"], i))
    now = sorted(diary, key=lambda i: (diary[i]["day"], diary[i]["created_at_us"], i))
    t.that("days: the order of the entries", [ids[i] for i in was] == now)

    # Recipes
    recipes = {x["id"]: x for x in table("recipes", at("created_at"))}
    lines = defaultdict(list)
    for x in sorted(table("recipe_ingredients"), key=lambda x: x["position"]):
        lines[x["recipe_id"]].append(x)
    t.same_set("recipes: the ids", dishes.values(), recipes)
    needed = {e["food_id"] for e in diary.values()}
    for i, d in src["dishes"].items():
        row, mine = recipes.get(dishes[i]), lines[dishes[i]]
        if not row:
            continue
        t.that("recipes: name, text, emoji, unit, cooked weight, time", (row["name"], row["description"], row["emoji"], row["is_liquid"],
               row["cooked_weight_g"], row["created_at_us"], row["in_library"]) == (d["name"], d.get("descriptionText") or None,
               d.get("emoji") or None, bool(d.get("isLiquid")), r(d.get("cookedWeightG"), 1), milli(d["createdAt"]), True))
        t.that("recipes: photo", row["photo_id"] == (None if trial else photo(d.get("imageURL"))))
        t.that("recipes: number of rows and their order", [x["position"] for x in mine] == list(range(len(d["ingredients"]))))
        total = [D(0)] * 4
        for x, s in zip(mine, d["ingredients"]):
            f = foods.get(x["food_id"])
            needed.add(x["food_id"])
            t.that("recipe rows: grams", x["grams"] == r(s["grams"], 1))
            if not f:
                t.that("recipe rows: a product", False)
                continue
            t.that("recipe rows: the same numbers for 100 g", f["numbers"] == numbers(s["per100g"]))
            linked = src["ingredients"].get(last(s.get("ingredientId")) or "")
            names = {who(s["name"], s.get("brand"))} | ({who(linked["name"], linked.get("brand"))} if linked else set())
            codes = {packshot(s.get("imageURL")), linked and packshot(linked.get("imageURL")), linked and code14(linked.get("barcode"))} - {None}
            t.that("recipe rows: the product that was named", who(f["name"], f["brand"]) in names or bool({f["catalog_slug"], f["barcode"]} & codes))
            flags = {bool(x.get("isLiquid")) for x in (*src["foods"].values(), *src["ingredients"].values())
                     if who(x["name"], x.get("brand")) == who(f["name"], f["brand"])}
            t.that("recipe rows: g or ml, as the row or its product had it", f["is_liquid"] in flags | {bool(s.get("isLiquid"))})
            t.sizes["   (recipe rows whose unit changes)"] += f["is_liquid"] != bool(s.get("isLiquid"))
            t.that("recipe rows: a picture or emoji is still there", bool(f["has_image"] or f["emoji"]) or not (s.get("imageURL") or s.get("emoji")))
            total = [a + (n or 0) * x["grams"] / 100 for a, n in zip(total, f["numbers"])]
        raw = sum((x["grams"] for x in mine), D(0))
        t.that("recipes: weight before cooking", raw == r(d["rawWeightG"], 1))
        weight = row["cooked_weight_g"] or raw or D(1)
        for n, k in enumerate(("kcal", "p", "f", "c")):
            t.that("recipes: totals (0.05)", abs(total[n] - d["totals"][k]) < D("0.05"))
            t.that("recipes: values of 100 g (0.05)", abs(total[n] * 100 / weight - d["per100g"][k]) < D("0.05"))
            t.that("recipes: totals and values of 100 g as shown (kcal whole, g to 0.1)", all(r(a, int(n > 0)) == r(b, int(n > 0)) for a, b in (
                (total[n], d["totals"][k]), (total[n] * 100 / weight, d["per100g"][k]))))
    t.same_set("recipes: no rows without a recipe", [], lines.keys() - recipes.keys())

    # What is outside the library, and the recent ingredients
    outside = {i for i, f in foods.items() if not f["in_library"]}
    t.that("products outside the library: each one is used", outside <= needed)
    used_at = {i: f["last_used_in_recipe_at_us"] for i, f in foods.items() if f["last_used_in_recipe_at_us"] is not None}
    expected = {}
    for x in src["ingredients"].values():
        keys = {packshot(x.get("imageURL")), code14(x.get("barcode"))} - {None}
        same = [i for i, f in foods.items() if f["numbers"] == numbers(x["per100g"])
                and (keys & {f["catalog_slug"], f["barcode"]} or who(f["name"], f["brand"]) == who(x["name"], x.get("brand")))]
        t.that("recent ingredients: an ingredient is a product, or nothing uses it", len(same) >= 1 or not any(
            last(s.get("ingredientId")) and src["ingredients"].get(last(s["ingredientId"])) is x for d in src["dishes"].values() for s in d["ingredients"]))
        holder = [i for i in same if i in used_at]
        if same:
            t.that("recent ingredients: the product has a time of use", bool(holder))
        for i in holder:
            expected[i] = max(expected.get(i, 0), milli(x["lastUsedAt"]))
    t.that("recent ingredients: only from the ingredient's own time", expected == used_at)
    t.sizes["   (recent ingredients)"] += len(used_at)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("export", type=Path)
    parser.add_argument("uid", nargs="+")
    parser.add_argument("--catalogue", type=Path)
    parser.add_argument("--quiet", action="store_true", help="only the checks that failed")
    args = parser.parse_args()
    catalogue = {}
    if args.catalogue:
        for x in csv.DictReader(args.catalogue.open()):
            catalogue[x["slug"]] = {D(x[k]) for k in ("default_serving_g", "package_g") if x[k]}
    t = Checks()
    users = rows("SELECT id FROM users")
    t.that("accounts: only the wanted ones", len(users) == len(args.uid))
    for uid in args.uid:
        check_account(uid, args.export, catalogue, t)
    for name, size in t.sizes.items():
        if not args.quiet or t.faults[name]:
            print(f"{'' if name.startswith(' ') else 'FAULT' if t.faults[name] else 'ok':6}{t.faults[name]:6} of {size:6}  {name}")
    sys.exit(any(t.faults.values()))


if __name__ == "__main__":
    main()
