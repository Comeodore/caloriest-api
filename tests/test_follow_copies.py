"""The copies of the old sharing become received recipes: ops/follow_copies.py, on made-up pairs like the real ones."""
import uuid

import pytest

from accounts import finish_restore
from follow_copies import CopiesRefused, NoFiles, follow_copies
from app import main
from test_answers import food, recipe
from test_following import Person, entry
from test_user_content import upload


def dish(name, *items, **more):
    made = {**recipe(items[0][0]["id"]), "name": name, **more}
    made["ingredients"] = [{"id": str(uuid.uuid4()), "foodId": item["id"], "grams": grams} for item, grams in items]
    return made


async def two_people(phone):
    """Ann made the soup and the cake first, Bob the toast. Bob logged his copies, and Ann has changed the cake since."""
    ann, bob = [await Person.start(phone, name) for name in ("ann", "bob")]
    old, new = {"createdAt": "2026-01-01T00:00:00.000Z"}, {"createdAt": "2026-02-01T00:00:00.000Z"}
    beet, flour, egg = food("Beet"), {**food("Flour"), "kcalPer100": 340}, {**food("Egg"), "kcalPer100": 155}
    copies = {name: {**food(name), "kcalPer100": kcal, "inLibrary": name == "Flour"} for name, kcal in (("Beet", 100), ("Flour", 340), ("Egg", 155), ("Beetroot", 100))}
    await ann.write(inserts={"foods": [beet, flour, egg], "recipes": [
        dish("Soup", (beet, 200), photoId=await upload(ann.phone), **old), dish("Cake", (flour, 300), (egg, 120), **old), dish("toast ", (flour, 50), **new),
        dish("Stew", (beet, 10), **old), dish("Porridge", (beet, 10), **old)]})
    mine = {"Soup": dish("Soup", (copies["Beetroot"], 200), photoId=await upload(bob.phone), **new), "Cake": dish("Cake", (copies["Flour"], 250), (copies["Egg"], 120), **new),
            "Toast": dish("Toast", (copies["Flour"], 50), **old), "Stew": dish("Stew", (copies["Egg"], 10), **new)}
    await bob.write(inserts={"foods": list(copies.values()), "recipes": list(mine.values()), "diaryEntries": [
        entry(recipeId=mine["Soup"]["id"]), entry(recipeId=mine["Cake"]["id"], kcal=99), entry(foodId=copies["Beet"]["id"], kcal=10)]})
    await ann.look()
    await bob.look()
    return ann, bob, mine


def test_a_look_and_the_real_run(running, photo_folder):
    async def scenario(phone, pool):
        ann, bob, mine = await two_people(phone)
        before, said = (ann.rows, bob.rows), []
        async with pool.acquire() as conn:
            assert await follow_copies(conn, NoFiles(), say=said.append) == 3
            assert (await ann.look(), await bob.look(), (ann.rows, bob.rows)) == (0, 0, before), "it only looked"
            text = "\n".join(said)
            assert "Soup, which changes\n    - 200.0 g Beetroot, 100 kcal\n    + 200.0 g Beet, 100 kcal" in text
            assert "Cake, which changes\n    - 250.0 g Flour, 340 kcal\n    + 300.0 g Flour, 340 kcal" in text
            assert "stays as it is: Stew: only the name is the same" in text and "Porridge" not in text
            assert await follow_copies(conn, main.server.photos, leave=["cake"], for_real=True, say=said.append) == 2
            assert await follow_copies(conn, main.server.photos, leave=[], for_real=True, say=said.append) == 1, "only what is left"

        assert (await ann.look(), await bob.look()) == (1, 2)
        assert bob.rows["diaryEntries"] == before[1]["diaryEntries"]
        by_name = lambda person: {row["name"].strip().lower(): row for row in person.recipes}  # noqa: E731
        for name in ("Soup", "Cake"):
            row = by_name(bob)[name.lower()]
            assert (row["id"], row["isReceived"], bob.of(row)) == (mine[name]["id"], True, ann.of(by_name(ann)[name.lower()]))
        assert by_name(bob)["soup"]["photoId"] not in (None, mine["Soup"]["photoId"], by_name(ann)["soup"]["photoId"])
        assert by_name(ann)["toast"]["isReceived"] and not by_name(bob)["toast"]["isReceived"] and not by_name(bob)["stew"]["isReceived"]
        own = {row["name"] for row in bob.rows["foods"]} - {"Beetroot"}
        assert own == {"Beet", "Flour", "Egg"} and "Beetroot" not in str(bob.rows["foods"]), "what nothing uses any more is gone, the rest stays"

        soup = by_name(ann)["soup"]
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Borscht"}]})
        assert await bob.look() == 1 and "borscht" in by_name(bob)
    running(scenario)


def test_what_it_refuses(running):
    async def scenario(phone, pool):
        ann, bob, mine = await two_people(phone)
        async with pool.acquire() as conn:
            with pytest.raises(CopiesRefused, match="no such pair: borscht"):
                await follow_copies(conn, NoFiles(), leave=["Borscht"], for_real=True, say=lambda text: None)
            await finish_restore(conn)
            with pytest.raises(CopiesRefused, match="came back from a backup"):
                await follow_copies(conn, NoFiles(), for_real=True, say=lambda text: None)
            assert not await conn.fetchval("SELECT count(*) FROM followed_recipes")
    running(scenario)
