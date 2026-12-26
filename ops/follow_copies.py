"""Run once, after both people have an app that speaks contract 3: the copies that the old sharing made become received recipes.

    DATABASE_URL=... python follow_copies.py --photos FOLDER                 print what would happen, change nothing
    DATABASE_URL=... python follow_copies.py --photos FOLDER --for-real      do it, in one transaction
    ... --leave "Name of a recipe"                                           not this one; may be repeated

As caloriest_migrator, after a dump, when both phones have sent what they had. It prints names of recipes and products, so its
output is for the owner's screen only.

Nothing in the rows says "imported". Two recipes in two accounts are one recipe when their names are equal and they share a
product with the same numbers, and the older one is the original. The copy keeps its row, so every diary entry of it stays as it is.
From then on it is what the author's recipe is, as app/following.py does it for every received recipe.
"""
import argparse
import asyncio
import collections
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

from app.following import OF_A_RECIPE, Contents, Line, add_line, contents, follow, lock
from app.photos import Photos
from app.sessions import Session

NUMBERS = ("kcal_per_100", "protein_per_100", "fat_per_100", "carbs_per_100")


class CopiesRefused(Exception):
    """Something the operator has to look at. Nothing was changed."""


class NoFiles:
    """For the look before the real run: every photo can be copied, and nothing is written."""

    async def copy(self, photo_id, new_id):
        return 1

    async def remove(self, photo_ids):
        pass


def name_of(recipe) -> str:
    return " ".join(recipe["name"].lower().split())


def in_words(of: Contents) -> list[str]:
    lines = [f"{grams} g {of.foods[food]['name']}" + (f" ({of.foods[food]['brand']})" if of.foods[food]["brand"] else "")
             + f", {of.foods[food]['kcal_per_100'].normalize():f} kcal" for _, food, grams in of.ingredients]
    return lines + [f"{field}: {of.recipe[field]}" for field in OF_A_RECIPE if of.recipe[field] not in (None, False)]


async def pairs(conn) -> tuple[list, list]:
    """[(name, original, copy)] and the names that are left alone, with why. A recipe is (user id, id, when it was made)."""
    named = collections.defaultdict(list)
    for row in await conn.fetch("SELECT user_id, id, name, created_at FROM recipes r WHERE in_library AND NOT EXISTS"
                                " (SELECT FROM followed_recipes l WHERE (l.user_id, l.recipe_id) = (r.user_id, r.id)) ORDER BY name"):
        named[name_of(row)].append(row)
    found, left = [], []
    for name, rows in named.items():
        if len(rows) == 1:
            continue
        rows.sort(key=lambda row: row["created_at"])
        both = await contents(conn, [(row["user_id"], row["id"]) for row in rows])
        numbers = [{tuple(food[name] for name in NUMBERS) for food in both[row["user_id"], row["id"]].foods.values()} for row in rows]
        if len(rows) != 2 or rows[0]["user_id"] == rows[1]["user_id"]:
            left.append((rows[0]["name"], "the name is there more than twice, or twice in one account"))
        elif rows[0]["created_at"] == rows[1]["created_at"]:
            left.append((rows[0]["name"], "both are equally old"))
        elif not numbers[0] & numbers[1]:
            left.append((rows[0]["name"], "only the name is the same"))
        else:
            found.append((rows[0]["name"], *rows))
    return found, left


async def diary(conn) -> dict:
    return {row["user_id"]: row["sum"] for row in await conn.fetch(
        "SELECT user_id, md5(string_agg(e::text, '|' ORDER BY id)) AS sum FROM diary_entries e GROUP BY user_id")}


async def follow_copies(conn, photos, leave=(), for_real=False, say=print) -> int:
    """How many copies follow now, or would."""
    lost, tx = [], conn.transaction()
    await tx.start()
    try:
        users = await conn.fetch("SELECT id, revision, lineage FROM users ORDER BY id")
        await lock(conn, users[0]["id"], {user["id"] for user in users})
        users = await conn.fetch("SELECT id, revision, lineage FROM users ORDER BY id")
        if any(Session(user["id"], user["revision"], json.loads(user["lineage"])).restored_from for user in users):
            raise CopiesRefused("an account came back from a backup and no phone has written to it since")
        before = await diary(conn)
        found, left = await pairs(conn)
        unwanted = {name_of({"name": name}) for name in leave}
        if unknown := unwanted - {name_of({"name": name}) for name, _, _ in found}:
            raise CopiesRefused(f"no such pair: {', '.join(sorted(unknown))}")
        done, letters = collections.Counter(), {user["id"]: chr(65 + n) for n, user in enumerate(users)}
        for name, original, copy in found:
            if name_of({"name": name}) in unwanted:
                left.append((name, "asked for"))
                continue
            both = await contents(conn, [(original["user_id"], original["id"]), (copy["user_id"], copy["id"])])
            author, mine = both[original["user_id"], original["id"]], both[copy["user_id"], copy["id"]]
            has, gets = in_words(mine), in_words(author)
            say(f"{letters[copy['user_id']]} follows {letters[original['user_id']]}: {name}" + ("" if sorted(has) == sorted(gets) else ", which changes"))
            for line in [line for line in has if line not in gets]:
                say(f"    - {line}")
            for line in [line for line in gets if line not in has]:
                say(f"    + {line}")
            line = Line(uuid.uuid4(), copy["user_id"], copy["id"], original["user_id"], original["id"], datetime.now(timezone.utc))
            await add_line(conn, line)
            lost += (await follow(conn, photos, line, author, mine))[1]
            done[copy["user_id"]] += 1
        for name, why in left:
            say(f"stays as it is: {name}: {why}")
        await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        if await diary(conn) != before:
            raise CopiesRefused("a diary entry would change")
        await conn.execute("UPDATE users SET revision = revision + 1 WHERE id = ANY($1)", list(done))
    except BaseException:
        await tx.rollback()
        raise
    if for_real:
        await tx.commit()
        await photos.remove(lost)
    else:
        await tx.rollback()
    say(f"{sum(done.values())} copies {'follow' if for_real else 'would follow'} their original, {len(left)} pairs stay as they are,"
        " and no diary entry changes" + ("" if for_real else ". Nothing was changed"))
    return sum(done.values())


async def main(asked: argparse.Namespace) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        photos = Photos(asked.photos) if asked.for_real else NoFiles()
        await follow_copies(conn, photos, asked.leave, asked.for_real)
    except CopiesRefused as refused:
        raise SystemExit(f"Refused, nothing was changed: {refused}") from None
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--photos", type=Path, required=True)
    parser.add_argument("--leave", action="append", default=[], metavar="NAME")
    parser.add_argument("--for-real", action="store_true")
    asyncio.run(main(parser.parse_args()))
