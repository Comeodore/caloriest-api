"""A received recipe is a row of the receiver, with products of his own that are not in his library, that follows the author's
row. The author's change and the rows of everybody who follows are one transaction. The line in followed_recipes is all that
makes a recipe a received one. While it is there, only this module writes the recipe and its products. It ends when either side
deletes or hides the recipe (in_library), or the author the account; what the receiver still has is then his own.

Locks: whoever writes to several accounts first locks all their rows in `users`, in the order of their ids (`lock`). Whoever
holds the lock of an account may read what it receives: an author cannot write without the locks of all who follow him.

An account that came back from a backup is not written until its phone wrote (Session.restored_from): a step of the revision
would hide from its phones that they may hold more than the backup, and they would download over it. Its lines may end
meanwhile, without a step of the revision.
"""
import json
import logging
import uuid
from typing import NamedTuple, Optional

import asyncpg

from app.sessions import Refused, Session
from app.tables import COLUMNS, in_postgres

logger = logging.getLogger(__name__)

MAX_READERS = 20  # they are all written while the author saves

# Every column goes to the receivers but the ones named here.
OF_A_RECIPE = [in_postgres(name) for name in COLUMNS["recipes"] if name not in ("id", "inLibrary", "photoId", "createdAt", "ingredients")]
OF_A_FOOD = [in_postgres(name) for name in COLUMNS["foods"] if name not in ("id", "inLibrary", "lastUsedInRecipeAt", "createdAt")]


class Again(Exception):
    """Somebody began to follow while the locks were taken: the transaction starts anew, so that the order of the locks holds."""


class Line(NamedTuple):
    id: uuid.UUID
    user_id: uuid.UUID
    recipe_id: uuid.UUID
    author_id: uuid.UUID
    author_recipe_id: uuid.UUID
    created_at: object

    def own(self, thing) -> uuid.UUID:
        """The id of the receiver's row for a row of the author: always the same one, and never one that he has already."""
        return uuid.uuid5(self.id, str(thing))


class Contents(NamedTuple):
    recipe: Optional[dict]
    ingredients: list
    foods: dict

    @property
    def shown(self) -> bool:
        return self.recipe is not None and self.recipe["in_library"]


async def readers_of(db, author_id) -> set:
    return {row["user_id"] for row in await db.fetch("SELECT DISTINCT user_id FROM followed_recipes WHERE author_id = $1", author_id)}


async def lock(db, user_id, more: set) -> None:
    await db.execute("SELECT FROM users WHERE id = ANY($1) ORDER BY id FOR UPDATE", [user_id, *more])


async def lock_with_readers(db, user_id) -> None:
    readers = await readers_of(db, user_id)
    await lock(db, user_id, readers)
    if not await readers_of(db, user_id) <= readers:
        raise Again


async def lines_of(db, column: str, user_id) -> list[Line]:
    return [Line(*row) for row in await db.fetch(
        f"SELECT {', '.join(Line._fields)} FROM followed_recipes WHERE {column} = $1 ORDER BY id", user_id)]


async def add_line(db, line: Line) -> None:
    await db.execute(f"INSERT INTO followed_recipes ({', '.join(Line._fields)}) VALUES ($1, $2, $3, $4, $5, $6)", *line)


async def contents(db, recipes: list) -> dict:
    if not recipes:
        return {}
    keys = [user for user, _ in recipes], [recipe for _, recipe in recipes]
    these = "IN (SELECT * FROM unnest($1::uuid[], $2::uuid[]))"
    rows = {(row["user_id"], row["id"]): dict(row) for row in await db.fetch(
        f"SELECT user_id, id, in_library, photo_id, {', '.join(OF_A_RECIPE)} FROM recipes WHERE (user_id, id) {these}", *keys)}
    found = {key: Contents(rows.get(key), [], {}) for key in recipes}
    for row in await db.fetch(
            f"SELECT i.user_id, i.recipe_id, i.id AS line, i.grams, f.id, f.in_library, {', '.join('f.' + name for name in OF_A_FOOD)}"
            f" FROM recipe_ingredients i JOIN foods f ON (f.user_id, f.id) = (i.user_id, i.food_id)"
            f" WHERE (i.user_id, i.recipe_id) {these} ORDER BY i.user_id, i.recipe_id, i.position", *keys):
        of = found[row["user_id"], row["recipe_id"]]
        of.ingredients.append((row["line"], row["id"], row["grams"]))
        of.foods[row["id"]] = {name: row[name] for name in ("in_library", *OF_A_FOOD)}
    return found


async def _photo(db, photos, line: Line, photo_id) -> Optional[str]:
    if photo_id is None:
        return None
    own = str(line.own(photo_id))
    if not await db.fetchval("SELECT true FROM recipe_images WHERE user_id = $1 AND id = $2", line.user_id, own):
        size = await photos.copy(photo_id, own)     # the file first, as in Server.add_photo
        if size is None:
            return None
        await db.execute("INSERT INTO recipe_images (id, user_id, size_bytes) VALUES ($1, $2, $3)", own, line.user_id, size)
    return own


async def follow(db, photos, line: Line, author: Contents, mine: Contents) -> tuple[bool, list[str]]:
    user, changed, lost = line.user_id, False, []
    foods = {line.own(key): {**food, "in_library": False} for key, food in author.foods.items()}
    ingredients = [(line.own(key), line.own(food), grams) for key, food, grams in author.ingredients]
    recipe = {**{name: author.recipe[name] for name in OF_A_RECIPE},
              "photo_id": await _photo(db, photos, line, author.recipe["photo_id"])}

    async def write(table, key, row, old):
        nonlocal changed
        if old is None:
            row = {**row, "user_id": user, "id": key, "created_at": line.created_at}
            await db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(f'${n}' for n in range(1, len(row) + 1))})",
                             *row.values())
        elif different := {name: value for name, value in row.items() if old[name] != value}:
            sets = ", ".join(f"{name} = ${n}" for n, name in enumerate(different, 3))
            await db.execute(f"UPDATE {table} SET {sets} WHERE user_id = $1 AND id = $2", user, key, *different.values())
        else:
            return
        changed = True

    for key, food in foods.items():
        await write("foods", key, food, mine.foods.get(key))
    await write("recipes", line.recipe_id, recipe if mine.recipe else {**recipe, "in_library": True}, mine.recipe)
    if ingredients != mine.ingredients:
        changed = True
        await db.execute("DELETE FROM recipe_ingredients WHERE user_id = $1 AND recipe_id = $2", user, line.recipe_id)
        await db.executemany(
            "INSERT INTO recipe_ingredients (user_id, recipe_id, position, id, food_id, grams) VALUES ($1, $2, $3, $4, $5, $6)",
            [(user, line.recipe_id, position, *item) for position, item in enumerate(ingredients)])
        await forget_foods(db, user, mine.foods.keys() - foods.keys())
    if mine.recipe and mine.recipe["photo_id"] not in (None, recipe["photo_id"]):
        lost = [row["id"] for row in await db.fetch(
            "DELETE FROM recipe_images p WHERE user_id = $1 AND id = $2 AND NOT EXISTS"
            " (SELECT FROM recipes r WHERE (r.user_id, r.photo_id) = (p.user_id, p.id)) RETURNING id", user, mine.recipe["photo_id"])]
    return changed, lost


async def forget_foods(db, user_id, foods) -> None:
    await db.execute(
        "DELETE FROM foods f WHERE user_id = $1 AND id = ANY($2) AND NOT in_library"
        " AND NOT EXISTS (SELECT FROM recipe_ingredients i WHERE (i.user_id, i.food_id) = (f.user_id, f.id))"
        " AND NOT EXISTS (SELECT FROM diary_entries e WHERE (e.user_id, e.food_id) = (f.user_id, f.id))", user_id, list(foods))


class Following:
    """`look` comes before the write, with the locks of `lock_with_readers` when the write touches products, recipes or the
    profile. The rest comes after it."""

    def __init__(self, db, photos, user_id):
        self.db, self.photos, self.user_id = db, photos, user_id
        self.lost_files = []  # to delete after the COMMIT

    @classmethod
    async def look(cls, db, photos, user_id) -> "Following":
        self = cls(db, photos, user_id)
        self.given, self.received = await lines_of(db, "author_id", user_id), await lines_of(db, "user_id", user_id)
        self.was = await contents(db, [(user_id, line.recipe_id) for line in self.received])
        self.name = await self._name()
        return self

    async def _name(self):
        return await self.db.fetchval("SELECT display_name FROM profiles WHERE user_id = $1", self.user_id)

    async def _end(self, lines) -> None:
        await self.db.execute("DELETE FROM followed_recipes WHERE id = ANY($1)", [line.id for line in lines])

    async def check_received(self) -> bool:
        """True when a line ended: rows of the receiver's phone are then not what it thinks, and it has to download."""
        now = await contents(self.db, [(self.user_id, line.recipe_id) for line in self.received])
        removed = [line for line in self.received if not now[self.user_id, line.recipe_id].shown]
        followed = [line for line in self.received if line not in removed]
        if any(now[self.user_id, line.recipe_id] != self.was[self.user_id, line.recipe_id] for line in followed):
            raise Refused(422, "refused", reason="received_recipe")
        foods = {food: line.recipe_id for line in followed for food in now[self.user_id, line.recipe_id].foods}
        if foods and await self.db.fetchval(
                "SELECT EXISTS (SELECT FROM diary_entries WHERE user_id = $1 AND food_id = ANY($2)) OR EXISTS ("
                " SELECT FROM recipe_ingredients WHERE user_id = $1 AND food_id = ANY($2) AND recipe_id <> ALL($3))",
                self.user_id, list(foods), list(foods.values())):
            raise Refused(422, "refused", reason="received_product")
        await self._end(removed)
        for line in removed:
            if now[self.user_id, line.recipe_id].recipe is None:
                await forget_foods(self.db, self.user_id, self.was[self.user_id, line.recipe_id].foods)
        self.received = followed
        return bool(removed)

    async def pass_on(self) -> None:
        touched = await self._bring_up(self.given)
        if self.name != await self._name():
            touched |= {line.user_id for line in self.given}
        await self.db.execute(
            "UPDATE users SET revision = revision + 1 WHERE id = ANY($1)", [user for user in touched if not await self._restored(user)])

    async def catch_up(self) -> None:
        await self._bring_up(self.received, even_restored=True)

    async def _restored(self, user_id) -> bool:
        row = await self.db.fetchrow("SELECT revision, lineage FROM users WHERE id = $1", user_id)
        return bool(Session(user_id, row["revision"], json.loads(row["lineage"])).restored_from)

    async def _bring_up(self, lines: list[Line], even_restored: bool = False) -> set:
        if not lines:
            return set()
        there = {row["id"] for row in await self.db.fetch(
            "SELECT id FROM followed_recipes WHERE id = ANY($1)", [line.id for line in lines])}
        now = await contents(self.db, list({key for line in lines for key in (
            (line.author_id, line.author_recipe_id), (line.user_id, line.recipe_id))}))
        ended = [line for line in lines if line.id not in there
                 or not now[line.author_id, line.author_recipe_id].shown or not now[line.user_id, line.recipe_id].shown]
        await self._end(ended)
        touched = {line.user_id for line in ended}
        for line in lines:
            if line in ended or not even_restored and await self._restored(line.user_id):
                continue
            if await self._write(line, now[line.author_id, line.author_recipe_id], now[line.user_id, line.recipe_id]):
                touched.add(line.user_id)
        return touched

    async def _write(self, line: Line, author: Contents, mine: Contents) -> bool:
        """A savepoint with its own checks: a fault in the rows of one person must not undo the change of another. The night
        tries it again."""
        try:
            async with self.db.transaction():
                changed, lost = await follow(self.db, self.photos, line, author, mine)
                await self.db.execute("SET CONSTRAINTS ALL IMMEDIATE")
                await self.db.execute("SET CONSTRAINTS ALL DEFERRED")
        except (asyncpg.IntegrityConstraintViolationError, asyncpg.DataError, OSError) as error:
            logger.error(f"a received recipe was not brought up to date: {getattr(error, 'constraint_name', None) or type(error).__name__}")
            return False
        self.lost_files += lost
        return changed
