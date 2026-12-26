"""The synced tables, as both sides see them: names, keys and columns. The user is never part of a row.

The names here are the wire names, and the columns of the phone are called the same. A column of Postgres is the wire
name with "_" before each capital letter and before the digits, in lower case: kcalPer100, kcal_per_100. The server
translates only the names listed here and refuses any other.

A recipe travels with its whole ingredient list, as one more field. The list is always replaced as a whole.

Versions. COLUMNS is the newest contract, CONTRACT its number. Every request of the sync carries the number the app was
built for in the header X-Caloriest-Contract, and the server speaks that version with it:
  * ADDED: a field that came later. An older app sends rows without it, and new rows get the default. Its update of a
    group (GROUPS) that got a new member sets that member to the default, because it was a part of the old numbers. A row
    that an older app replaces (weights, targets, the profile) keeps the newer field. It is not sent to an older app.
  * REMOVED: a field that is gone. An older app must still send it, and it is ignored; it is sent the constant given here.
  * ADDED_VALUES: a new value of a closed set, with what an older app is sent instead. None: the value itself. Only
    `source` may be None: the app only shows it, and keeps one it does not know. meal, goal, activity and sex decide what
    a screen does, so an older app always gets a value it knows.
What an older app loses for good, by rule: a whole copy it gives back after a restore has defaults for newer fields and
the older value for a newer one; and an entry it edits keeps the older value it was shown.
  * COMPUTED: a field that the server makes from other rows and never stores. An app sends what it was sent, and it is ignored.
  * ADDED_TABLES: a table that came later, with the fields that refer to the KEY of another one. An older app never hears of
    it. When it deletes a row that such a table refers to, or gives a copy back without that row, the rows that refer to it
    go too; every other one stays.
What never happens while an app is supported (OLDEST): a limit gets narrower, a value leaves a closed set, a field that may
be empty must not be, a table goes. An older app would be refused for being older, and its user would lose the change. First
OLDEST is raised, so that such an app hears 426 and keeps everything; the migration comes after it.
An app that was updated brings its copy and its queue up to the new version by itself (`upgraded`), and then downloads
everything once, because the copy it has was made for the older one.
"""
import re

NUMBER_1, NUMBER_3 = 1, 3  # digits after the point; a value with more is refused, never rounded

CONTRACT = 3
OLDEST = 2  # an older app hears 426: it keeps everything and asks for the update
ADDED = {}  # (table, field): (the version that brought it, the default)
REMOVED = {}  # (table, field): (the first version without it, what an older app is sent)
COMPUTED = {  # (table, field): (the version that brought it, its kind, the value of a row that an app makes)
    ("recipes", "isReceived"): (3, "bool", False),  # it follows a recipe of somebody else, and only that person changes it
    ("recipes", "authorName"): (3, "text", None),  # of that person, when there is a name
}
ADDED_TABLES = {}  # table: (the version that brought it, {field: the table it refers to})
ADDED_VALUES = {}  # (table, field): {value: (the version that brought it, what an older app is sent, or None for itself)}

COLUMNS = {
    "foods": {
        "id": "uuid", "inLibrary": "bool", "name": "text", "brand": "text", "source": "text", "catalogSlug": "text",
        "hasImage": "bool", "emoji": "text", "barcode": "text", "isLiquid": "bool", "kcalPer100": NUMBER_3,
        "proteinPer100": NUMBER_3, "fatPer100": NUMBER_3, "carbsPer100": NUMBER_3, "servingG": NUMBER_1,
        "packageG": NUMBER_1, "lastUsedInRecipeAt": "time", "createdAt": "time",
    },
    "recipes": {
        "id": "uuid", "inLibrary": "bool", "name": "text", "description": "text", "emoji": "text", "photoId": "text",
        "isLiquid": "bool", "cookedWeightG": NUMBER_1, "createdAt": "time", "ingredients": "ingredients",
    },
    "profiles": {
        "displayName": "text", "sex": "text", "dateOfBirth": "date", "heightCm": NUMBER_1, "activity": "text",
        "goal": "text", "targetWeightKg": NUMBER_1, "pacePercent": "int", "manualKcal": "int",
        "manualProteinG": NUMBER_3, "manualFatG": NUMBER_3, "manualCarbsG": NUMBER_3,
    },
    "dailyTargets": {
        "firstDay": "date", "kcal": "int", "proteinG": NUMBER_3, "fatG": NUMBER_3, "carbsG": NUMBER_3,
    },
    "weights": {"day": "date", "kg": NUMBER_1},
    "diaryEntries": {
        "id": "uuid", "day": "date", "meal": "text", "foodId": "uuid", "recipeId": "uuid", "grams": NUMBER_1,
        "kcal": NUMBER_3, "proteinG": NUMBER_3, "fatG": NUMBER_3, "carbsG": NUMBER_3, "createdAt": "time",
    },
}

# None: the user has one row and it has no key of its own.
KEY = {"foods": "id", "recipes": "id", "profiles": None, "dailyTargets": "firstDay", "weights": "day",
       "diaryEntries": "id"}

# One change is applied in this order on both sides: deletes, updates, inserts. Updates come before inserts because
# "take the old product out of the library and add a new one with the same barcode" is one change.
INSERT_ORDER = ["foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries"]
DELETE_ORDER = ["diaryEntries", "recipes", "foods", "weights", "dailyTargets"]

# The key says what the row is ("the weight of this day"), so two phones can make the same row. An insert replaces it.
REPLACED_BY_INSERT = {"profiles", "dailyTargets", "weights"}

# Fields that mean something only together: an update carries all of a group or none.
GROUPS = {
    "foods": [{"kcalPer100", "proteinPer100", "fatPer100", "carbsPer100"}, {"catalogSlug", "hasImage"}],
    "diaryEntries": [{"grams", "kcal", "proteinG", "fatG", "carbsG"}, {"foodId", "recipeId"}],
    "profiles": [{"goal", "targetWeightKg", "pacePercent"}, {"manualKcal", "manualProteinG", "manualFatG", "manualCarbsG"}],
    "dailyTargets": [{"kcal", "proteinG", "fatG", "carbsG"}],
}


def known_tables(version):
    return [table for table in INSERT_ORDER if ADDED_TABLES.get(table, (0,))[0] <= version]


def computed(table):
    return {name: (since, kind, value) for (of, name), (since, kind, value) in COMPUTED.items() if of == table}


def known_fields(table, version):
    """The names of the fields that an app of this version sends and gets."""
    names = {name for name in COLUMNS[table] if ADDED.get((table, name), (0,))[0] <= version}
    names |= {name for name, (since, _, _) in computed(table).items() if since <= version}
    return names | {name for (of, name), (gone, _) in REMOVED.items() if of == table and version < gone}


def upgraded(table, row, version, whole):
    """A row, or a part of one, that an app of an older version wrote, in the newest one."""
    new = {name: value for name, value in row.items() if name in COLUMNS[table] or (table, name) in COMPUTED}
    if whole:
        new |= {name: value for name, (since, _, value) in computed(table).items() if since > version}
    for (of, name), (since, default) in ADDED.items():
        if of == table and since > version and (
                whole or any(name in group and group & set(row) for group in GROUPS.get(table, []))):
            new[name] = default
    return new


def as_known(table, row, version):
    """A row of the newest version as an app of an older one gets it."""
    known = {}
    for name in [*COLUMNS[table], *computed(table), *(name for of, name in REMOVED if of == table)]:
        if name in known_fields(table, version):
            value = row[name] if name in row else REMOVED[table, name][1]
            since, older = ADDED_VALUES.get((table, name), {}).get(value, (0, None)) if isinstance(value, str) else (0, None)
            known[name] = older if since > version and older is not None else value
    return known


def key_of(table, row):
    return row[KEY[table]] if KEY[table] else ""


def in_postgres(name):
    return re.sub(r"(?<!^)([A-Z]|\d+)", r"_\1", name).lower()


def empty_change():
    return {"inserts": {}, "updates": {}, "deletes": {}}
