"""The emoji job of app/backfill.py against accounts in a real Postgres, with phones over the routes of the sync: what gets
an emoji, what is left alone, and how a phone hears of it."""
import asyncio
import uuid

import asyncpg
import pytest

from accounts import finish_restore
from app import emoji, main
from app.backfill import EmojiBackfiller
from app.config import Settings
from app.emoji import Picker
from conftest import ADMIN, FakeGemini
from test_answers import entry, food, recipe
from test_new_app import JPEG, WEIGHT

SHOP = "zakaz:04820000000017"


def numbered(number, name, **fields):
    """A product whose place in the order of the job is known: it goes through an account by id."""
    return {**food(name), "id": f"00000000-0000-4000-8000-{number:012}", **fields}


def product(name, brand=None):
    """The question about a product, as Gemini reads it."""
    return f"Product: {name}" + (f"\nBrand: {brand}" if brand else "")


def dish(name, *ingredients):
    return f"Recipe: {name}\nIngredients by weight: " + "; ".join(ingredients)


def has_one(name):
    """A product that needs no emoji, so no run without force asks about it."""
    return {**food(name), "emoji": "🥄"}


def made_of(name, *parts, **fields):
    """A recipe of these (product, grams), in this order."""
    ingredients = [{"id": str(uuid.uuid4()), "foodId": part["id"], "grams": grams} for part, grams in parts]
    return {**recipe(parts[0][0]["id"]), "name": name, "ingredients": ingredients, **fields}


class Gemini(FakeGemini):
    """Answers the questions about an emoji with `picks`. `during[question]` runs while that question is on its way."""

    def __init__(self, picks):
        super().__init__()
        self.picks, self.during = picks, {}

    async def emoji_answer(self, question):
        if question in self.during:
            await self.during[question]()
        return await super().emoji_answer(question)


def emoji_job(gemini, server=None, **options):
    """The job with the answers it keeps in the database of the test."""
    return EmojiBackfiller(server or main.server, Picker(main.db, gemini), delay_seconds=0, **options)


async def downloaded(phone, known):
    """What a phone that has `known` gets: the rows by table and id, and the revision. None when it has everything."""
    copy = await phone.client.get("/v1/data", headers=phone.headers, params={"epoch": phone.epoch, "knownRevision": known})
    if copy.status_code == 204:
        return None
    assert copy.status_code == 200, copy.text[:300]
    copy = copy.json()
    return {table: {row["id"]: row for row in copy["data"][table]} for table in ("foods", "recipes")}, copy["revision"]


def test_the_emoji_job_fills_what_has_neither_and_the_phone_downloads_it(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        soup, bread = food("Борщ"), {**food("Хліб"), "inLibrary": False}
        cooked = recipe(soup["id"])
        assert await anna.change(inserts={"foods": [soup, bread], "recipes": [cooked]}) == {"revision": 1}

        summary = await emoji_job(Gemini({product("Борщ"): "🍲", product("Хліб"): "🍞", dish("Soup", "100% Борщ"): "🥣"})).run()

        assert (summary["status"], summary["updated"]) == ("completed", {"foods": 2, "recipes": 1})
        assert (summary["scanned"], summary["gemini_calls"], summary["skipped"], summary["errors"]) == (3, 3, 0, 0)
        rows, revision = await downloaded(anna, known=1)
        # Only the emoji is new, and the account moved one step for all three rows.
        assert rows["foods"] == {soup["id"]: {**soup, "emoji": "🍲"}, bread["id"]: {**bread, "emoji": "🍞"}}
        assert rows["recipes"] == {cooked["id"]: {**cooked, "emoji": "🥣"}}
        assert revision == 2
        # A change that the phone made before it heard of the emoji is sent again on top of the download.
        assert await anna.change(409, base=1, inserts=WEIGHT) == {"code": "stale", "revision": 2}
        assert await anna.change(base=2, inserts=WEIGHT) == {"revision": 3}
    running(scenario)


def test_the_emoji_job_leaves_a_product_with_a_picture_or_an_emoji_and_a_recipe_with_its_choice(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        chosen = {**food("Сир"), "emoji": "🧀"}
        cooked = {**recipe(chosen["id"]), "emoji": "🥗"}
        await anna.change(inserts={"foods": [pictured, chosen], "recipes": [cooked]})
        gemini = Gemini({dish("Soup", "100% Сир"): "🥗"})

        summary = await emoji_job(gemini).run()

        assert (summary["status"], summary["updated"]) == ("completed", {"foods": 0, "recipes": 0})
        # Only the recipe is asked about: its emoji is always the choice, and here it has it already.
        assert (summary["skipped_with_image"], summary["errors"], gemini.questions) == (1, 0, [dish("Soup", "100% Сир")])
        assert await downloaded(anna, known=1) is None  # nothing was written, so no phone downloads anything
    running(scenario)


def test_the_emoji_job_asks_once_for_a_name_and_brand(running):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        hers = [{**food("Кефір"), "brand": "Ферма"}, {**food("Рис"), "emoji": "🍚"}]
        his = [{**food("кефір "), "brand": "ФЕРМА"}, food("Рис"), food("Кефір")]
        await anna.change(inserts={"foods": hers})
        await boris.change(inserts={"foods": his})
        gemini = Gemini({product("Кефір", "Ферма"): "🥛", product("кефір", "ФЕРМА"): "🥛", product("Кефір"): "🥛",
                         product("Рис"): "🍚"})

        summary = await emoji_job(gemini).run()

        # The kefir of the brand once for both accounts, however it is written; the one without a brand and the rice
        # that has no emoji once each.
        assert sorted("Brand" in question for question in gemini.questions) == [False, False, True]
        assert (summary["gemini_calls"], summary["updated"]["foods"]) == (3, 4)
        rows, _ = await downloaded(boris, known=1)
        assert {row["name"]: row["emoji"] for row in rows["foods"].values()} == {"кефір ": "🥛", "Рис": "🍚", "Кефір": "🥛"}
        assert (await downloaded(anna, known=1))[0]["foods"][hers[0]["id"]]["emoji"] == "🥛"
    running(scenario)


def test_the_emoji_job_keeps_what_the_phone_changed_meanwhile(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        renamed, deleted, chosen, same = food("Борщ"), food("Рис"), food("Сир"), food("Хліб")
        base = (await anna.change(inserts={"foods": [renamed, deleted, chosen, same]}))["revision"]

        def meanwhile(**parts):
            async def change():
                nonlocal base
                base = (await anna.change(base=base, **parts))["revision"]
            return change

        gemini = Gemini({product("Борщ"): "🍲", product("Рис"): "🍚", product("Сир"): "🫕", product("Хліб"): "🍞"})
        gemini.during[product("Борщ")] = meanwhile(updates={"foods": [{"id": renamed["id"], "name": "Борщ червоний"}]})
        gemini.during[product("Рис")] = meanwhile(deletes={"foods": [deleted["id"]]})
        gemini.during[product("Сир")] = meanwhile(updates={"foods": [{"id": chosen["id"], "emoji": "🧀"}]})

        summary = await emoji_job(gemini).run()

        assert (summary["updated"]["foods"], summary["skipped"], summary["errors"]) == (1, 3, 0)
        rows, revision = await downloaded(anna, known=1)
        assert rows["foods"] == {
            renamed["id"]: {**renamed, "name": "Борщ червоний"},
            chosen["id"]: {**chosen, "emoji": "🧀"},
            same["id"]: {**same, "emoji": "🍞"},
        }
        assert revision == 5  # three changes of the phone, then one step of the job
    running(scenario)


def test_the_emoji_job_writes_what_it_found_before_it_had_to_stop(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        first, second, third = numbered(1, "Борщ"), numbered(2, "Рис"), numbered(3, "Сир")
        await anna.change(inserts={"foods": [first, second, third]})
        out_of_quota = Gemini({product("Борщ"): "🍲", product("Рис"): RuntimeError("429 RESOURCE_EXHAUSTED"), product("Сир"): "🧀"})

        summary = await emoji_job(out_of_quota).run()

        assert (summary["status"], summary["updated"]["foods"]) == ("stopped_rate_limited", 1)
        assert out_of_quota.questions == [product("Борщ"), product("Рис")]
        rows, revision = await downloaded(anna, known=1)
        assert ([rows["foods"][food["id"]]["emoji"] for food in (first, second, third)], revision) == (["🍲", None, None], 2)

        limited = Gemini({product("Рис"): "🍚", product("Сир"): "🧀"})
        summary = await emoji_job(limited, max_per_run=1).run()

        assert (summary["status"], summary["updated"]["foods"], limited.questions) == ("partial_max_reached", 1, [product("Рис")])
        rows, revision = await downloaded(anna, known=2)
        assert ([rows["foods"][food["id"]]["emoji"] for food in (first, second, third)], revision) == (["🍲", "🍚", None], 3)
    running(scenario)


def test_a_forced_run_replaces_the_emoji_of_a_product_and_leaves_what_has_a_picture(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        old = {**food("Хліб"), "emoji": "🍞"}
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        await anna.change(inserts={"foods": [old, pictured]})

        summary = await emoji_job(Gemini({product("Хліб"): "🥖"})).run(reason="forced", force=True)

        assert (summary["updated"]["foods"], summary["skipped_with_image"], summary["errors"]) == (1, 1, 0)
        rows, _ = await downloaded(anna, known=1)
        assert rows["foods"] == {old["id"]: {**old, "emoji": "🥖"}, pictured["id"]: pictured}
    running(scenario)


def test_the_emoji_job_does_nothing_without_gemini(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts={"foods": [food("Борщ")]})
        gemini = Gemini({})
        gemini.enabled = False

        assert await emoji_job(gemini).run() == {"status": "gemini_disabled"}
        assert await downloaded(anna, known=1) is None
    running(scenario)


def test_an_account_that_cannot_be_written_is_an_error_and_names_nothing(running, caplog):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts={"foods": [food("Борщ домашній")]})

        class Locked:
            pool = main.server.pool

            async def fill(self, user_id, fills):
                raise asyncpg.LockNotAvailableError("canceling statement due to lock timeout: Борщ домашній")

        summary = await emoji_job(Gemini({product("Борщ домашній"): "🍲"}), Locked()).run()

        assert (summary["status"], summary["updated"]["foods"], summary["skipped"], summary["errors"]) == ("completed", 0, 0, 1)
        assert await downloaded(anna, known=1) is None
        assert "Борщ" not in caplog.text and anna.user not in caplog.text
        assert await main.server.fill(uuid.uuid4(), [("foods", uuid.uuid4(), {}, {"emoji": "🍲"})]) == [False]  # an account that is gone
    running(scenario)


def test_an_account_that_cannot_be_read_is_an_error_and_the_run_goes_on_with_the_next(running, caplog):
    async def scenario(phone, pool):
        people = [phone(name) for name in ("anna", "boris", "vira")]
        for person in people:
            await person.sign_in()
            await person.change(inserts={"foods": [food("Борщ домашній")]})

        class Timing:
            """The server, whose database is too slow for the second account that the run reads."""
            fill, read = main.server.fill, 0

            @property
            def pool(self):
                return self

            def fetch(self, *query):
                return main.server.pool.fetch(*query)

            def acquire(self):
                self.read += 1
                if self.read == 2:
                    raise asyncpg.QueryCanceledError("canceling statement due to statement timeout: Борщ домашній")
                return main.server.pool.acquire()

        gemini = Gemini({product("Борщ домашній"): "🍲"})

        summary = await emoji_job(gemini, Timing()).run()

        # The first account keeps what it got, the third gets it too, and the run is not a failed one.
        assert (summary["status"], summary["errors"], summary["scanned"], summary["updated"]["foods"]) == ("completed", 1, 2, 2)
        assert sorted([await downloaded(person, known=1) is None for person in people]) == [False, False, True]
        assert "Борщ" not in caplog.text and not any(person.user in caplog.text for person in people)

        summary = await emoji_job(gemini).run()

        assert (summary["status"], summary["errors"], summary["updated"]["foods"]) == ("completed", 0, 1)
        assert gemini.questions == [product("Борщ домашній")]  # asked once for all three
        assert [(await downloaded(person, known=1))[1] for person in people] == [2, 2, 2]
    running(scenario)


def test_a_recipe_always_has_the_choice_whatever_it_came_with(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        chicken, part = has_one("Куряче стегно"), "100% Куряче стегно"
        photo = await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG)
        # A released app copies the emoji of the first ingredient into a new recipe.
        copied = {**made_of("Рол у лаваші", (chicken, 200)), "emoji": "🍗"}
        nothing_fits = {**made_of("Проба 2", (chicken, 200)), "emoji": "🍗"}
        not_of_the_list = {**made_of("Курка по-домашньому", (chicken, 200)), "emoji": "🍗"}
        pictured = {**made_of("Салат із куркою", (chicken, 200)), "photoId": photo["id"]}
        right = {**made_of("Курка запечена", (chicken, 200)), "emoji": "🍗"}
        await anna.change(inserts={"foods": [chicken], "recipes": [copied, nothing_fits, not_of_the_list, pictured, right]})
        gemini = Gemini({dish("Рол у лаваші", part): "🌯", dish("Проба 2", part): None, dish("Курка по-домашньому", part): "🐚",
                         dish("Салат із куркою", part): "🥗", dish("Курка запечена", part): "🍗"})

        summary = await emoji_job(gemini).run()

        # An emoji that is not of the list is no answer but a failure: that recipe stays as it is.
        assert (summary["status"], summary["updated"]) == ("completed", {"foods": 0, "recipes": 3})
        assert (summary["gemini_calls"], summary["skipped"], summary["errors"]) == (5, 0, 1)
        rows, revision = await downloaded(anna, known=1)
        assert rows["recipes"] == {
            copied["id"]: {**copied, "emoji": "🌯"},
            nothing_fits["id"]: {**nothing_fits, "emoji": None},
            not_of_the_list["id"]: not_of_the_list,
            pictured["id"]: {**pictured, "emoji": "🥗"},
            right["id"]: right,
        }
        assert (rows["foods"], revision) == ({chicken["id"]: chicken}, 2)
        # The phone gets it as any other change, in the form it knows: no table and no field came with the emoji.
        copy = await anna.ask("GET", "/v1/data", 200)
        assert set(copy) == {"epoch", "revision", "lineage", "data"}
        assert set(copy["data"]) == {"foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries"}
        assert set(copy["data"]["foods"][0]) == {
            "id", "inLibrary", "name", "brand", "source", "catalogSlug", "hasImage", "emoji", "barcode", "isLiquid", "kcalPer100",
            "proteinPer100", "fatPer100", "carbsPer100", "servingG", "packageG", "lastUsedInRecipeAt", "createdAt"}
        assert {frozenset(row) for row in copy["data"]["recipes"]} == {frozenset((
            "id", "inLibrary", "name", "description", "emoji", "photoId", "isLiquid", "cookedWeightG", "createdAt", "ingredients",
            "isReceived", "authorName"))}

        # Every answer is kept, also the one that says none. The failure is not: the next run asks that one again.
        again = Gemini({dish("Курка по-домашньому", part): "🍗"})
        summary = await emoji_job(again).run()

        assert again.questions == [dish("Курка по-домашньому", part)]
        assert (summary["gemini_calls"], summary["errors"], summary["updated"]) == (1, 0, {"foods": 0, "recipes": 0})
        assert await downloaded(anna, known=2) is None
    running(scenario)


def test_a_recipe_is_asked_about_by_its_name_and_main_ingredients_and_by_nothing_else_of_it(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        cream, mustard, bread = has_one("Сметана 15%"), has_one("Гірчиця"), has_one("Лаваш тонкий")
        chicken, water = {**has_one("Куряче стегно"), "emoji": "🍗"}, {**has_one("Вода питна"), "kcalPer100": 0}
        vegetables = [has_one(f"Овоч {number}") for number in range(1, 9)]
        # 675 + 300 + 100 + 20 + 10 = 1105 g, and the water in it is not named.
        wrap = made_of("Рол з куркою", (cream, 100), (water, 20), (chicken, 675), (mustard, 10), (bread, 300),
                       description="Секрет: смажити на грилі 🔥")
        stew = made_of("Рагу", *zip(vegetables, (100, 200, 300, 400, 500, 600, 700, 800)))  # 3600 g
        drink = made_of("Узвар", (water, 1000))
        await anna.change(inserts={"foods": [cream, mustard, bread, chicken, water, *vegetables], "recipes": [wrap, stew, drink]})
        about_the_wrap = dish("Рол з куркою", "61% Куряче стегно", "27% Лаваш тонкий", "9% Сметана 15%", "1% Гірчиця")
        about_the_stew = dish("Рагу", "22% Овоч 8", "19% Овоч 7", "17% Овоч 6", "14% Овоч 5", "11% Овоч 4", "8% Овоч 3")
        gemini = Gemini({about_the_wrap: None, about_the_stew: None, "Recipe: Узвар": "🥤"})

        summary = await emoji_job(gemini).run()

        assert sorted(gemini.questions) == sorted([about_the_wrap, about_the_stew, "Recipe: Узвар"])
        assert not any(word in question for question in gemini.questions for word in ("Секрет", "грилі", "🔥", "🍗", "🥄"))
        assert (summary["updated"], summary["errors"]) == ({"foods": 0, "recipes": 1}, 0)
        assert (await downloaded(anna, known=1))[0]["recipes"][drink["id"]]["emoji"] == "🥤"
    running(scenario)


def test_the_same_dish_in_two_accounts_is_asked_about_once(running):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()

        def kitchen():
            return {name: has_one(name) for name in ("Рис", "Свинина", "Морква", "Курка")}

        hers, his = kitchen(), kitchen()
        her_pilaf = made_of("Плов", (hers["Рис"], 400), (hers["Свинина"], 300), (hers["Морква"], 200))
        his_pilaf = made_of("плов ", (his["Морква"], 150), (his["Свинина"], 500), (his["Рис"], 350))  # other grams, another order
        with_chicken = made_of("Плов", (his["Рис"], 400), (his["Курка"], 300), (his["Морква"], 200))
        renamed = made_of("Плов святковий", (his["Рис"], 400), (his["Свинина"], 300), (his["Морква"], 200))
        await anna.change(inserts={"foods": list(hers.values()), "recipes": [her_pilaf]})
        await boris.change(inserts={"foods": list(his.values()), "recipes": [his_pilaf, with_chicken, renamed]})
        gemini = Gemini({
            # The one of the two that is asked about first: the shares differ, the question is the same.
            dish("Плов", "44% Рис", "33% Свинина", "22% Морква"): "🥘", dish("плов", "50% Свинина", "35% Рис", "15% Морква"): "🥘",
            dish("Плов", "44% Рис", "33% Курка", "22% Морква"): "🍗",
            dish("Плов святковий", "44% Рис", "33% Свинина", "22% Морква"): "🍚",
        })

        summary = await emoji_job(gemini).run()

        assert (len(gemini.questions), summary["gemini_calls"], summary["updated"]["recipes"]) == (3, 3, 4)
        assert (await downloaded(anna, known=1))[0]["recipes"][her_pilaf["id"]]["emoji"] == "🥘"
        rows, _ = await downloaded(boris, known=1)
        assert [rows["recipes"][row["id"]]["emoji"] for row in (his_pilaf, with_chicken, renamed)] == ["🥘", "🍗", "🍚"]
    running(scenario)


def test_a_renamed_recipe_and_one_made_of_something_else_are_chosen_anew(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        chicken, fish = has_one("Куряче стегно"), has_one("Короп")
        cooked = made_of("Рол у лаваші", (chicken, 200))
        await anna.change(inserts={"foods": [chicken, fish], "recipes": [cooked]})

        async def after(revision, picks, **change):
            """What the recipe has and where the account is after this change of the phone and a run."""
            if change:
                await anna.change(base=revision, **change)
            gemini = Gemini(picks)
            await emoji_job(gemini).run()
            copy = await anna.ask("GET", "/v1/data", 200)
            return gemini.questions, copy["data"]["recipes"][0]["emoji"], copy["revision"]

        first = dish("Рол у лаваші", "100% Куряче стегно")
        assert await after(1, {first: "🌯"}) == ([first], "🌯", 2)
        other_name = dish("Суп із куркою", "100% Куряче стегно")
        renamed = {"recipes": [{"id": cooked["id"], "name": "Суп із куркою"}]}
        assert await after(2, {other_name: "🍲"}, updates=renamed) == ([other_name], "🍲", 4)
        other_food = dish("Суп із куркою", "100% Короп")
        remade = {"recipes": [{"id": cooked["id"], "ingredients": [{"id": str(uuid.uuid4()), "foodId": fish["id"], "grams": 500}]}]}
        assert await after(4, {other_food: "🐟"}, updates=remade) == ([other_food], "🐟", 6)
        # Other grams of the same things are the same question, and the answer to it is kept.
        heavier = {"recipes": [{"id": cooked["id"], "ingredients": [{"id": str(uuid.uuid4()), "foodId": fish["id"], "grams": 900}]}]}
        assert await after(6, {other_food: "🍣"}, updates=heavier) == ([], "🐟", 7)
    running(scenario)


def test_a_forced_run_gives_the_choice_to_whatever_has_another_emoji_and_asks_only_what_was_never_asked(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        bread, nails = food("Хліб"), {**food("Цвяхи"), "emoji": "🍬"}
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True, "emoji": "🧃"}
        toast, cooked = dish("Тост", "100% Хліб"), made_of("Тост", (bread, 100))
        await anna.change(inserts={"foods": [bread, nails, pictured], "recipes": [cooked]})

        async def emoji_after(picks, force=False):
            gemini = Gemini(picks)
            summary = await emoji_job(gemini).run(force=force)
            data = (await anna.ask("GET", "/v1/data", 200))["data"]
            names = {row["name"]: row["emoji"] for row in data["foods"] + data["recipes"]}
            return gemini.questions, names, summary["skipped_with_image"]

        asked, names, _ = await emoji_after({product("Хліб"): "🍞", toast: "🥪"})
        assert sorted(asked) == sorted([product("Хліб"), toast])  # not the nails: they have an emoji
        assert names == {"Хліб": "🍞", "Цвяхи": "🍬", "Молоко": "🧃", "Тост": "🥪"}

        # An emoji that a phone gives to a product stays; the recipe goes back to the choice.
        await anna.change(base=2, updates={"foods": [{"id": bread["id"], "emoji": "🥖"}], "recipes": [{"id": cooked["id"], "emoji": "🍕"}]})
        asked, names, _ = await emoji_after({product("Хліб"): "🥯", toast: "🍕"})
        assert (asked, names) == ([], {"Хліб": "🥖", "Цвяхи": "🍬", "Молоко": "🧃", "Тост": "🥪"})

        # Forced: the bread gets the answer that is kept, the nails the answer none, and what has a picture nothing.
        asked, names, with_image = await emoji_after({product("Хліб"): "🥯", product("Цвяхи"): None, toast: "🍕"}, force=True)
        assert (asked, with_image) == ([product("Цвяхи")], 1)
        assert names == {"Хліб": "🍞", "Цвяхи": None, "Молоко": "🧃", "Тост": "🥪"}
        assert (await anna.ask("GET", "/v1/data", 200))["revision"] == 5  # three runs wrote, one step each
    running(scenario)


def test_a_dry_run_chooses_and_keeps_but_writes_nothing_and_the_run_after_it_asks_nothing(running, gemini, monkeypatch):
    monkeypatch.setattr(main.backfiller, "last_summary", None)

    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        bread, old = food("Хліб"), {**food("Батон"), "emoji": "🍞"}
        pictured = {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True, "emoji": "🧃"}
        cooked = {**made_of("Тост", (bread, 100)), "emoji": "🍗"}
        await anna.change(inserts={"foods": [bread, old, pictured], "recipes": [cooked]})
        gemini.picks.update({product("Хліб"): "🍞", product("Батон"): "🥖", dish("Тост", "100% Хліб"): "🥪"})

        async def operator(**how):
            """Starts a run as the operator does and reads what the service says of it afterwards."""
            started = await anna.client.post("/v1/backfill/emoji", params={"delay": 0.001, **how}, headers=ADMIN)
            status = await anna.client.get("/v1/backfill/emoji/status", headers=ADMIN)
            assert (started.status_code, status.status_code, status.json()["running"]) == (200, 200, False)
            return started.json(), status.json()["last_summary"]

        started, summary = await operator(force="true", dry_run="true")

        assert started == {"status": "started", "force": True, "dry_run": True, "delay": 0.001}
        assert (summary["status"], summary["force"], summary["dry_run"]) == ("completed", True, True)
        # What it would write: both products without a picture and the recipe.
        assert (summary["updated"], summary["gemini_calls"], summary["skipped_with_image"]) == ({"foods": 2, "recipes": 1}, 3, 1)
        assert await downloaded(anna, known=1) is None  # the account did not move
        rows, revision = await downloaded(anna, known=0)
        assert rows == ({"foods": {row["id"]: row for row in (bread, old, pictured)}, "recipes": {cooked["id"]: cooked}})
        assert (revision, await pool.fetchval("SELECT count(*) FROM emoji_picks")) == (1, 3)

        gemini.picks.clear()  # whatever is asked now would be answered "none"
        asked = list(gemini.questions)
        started, summary = await operator(force="true")

        assert (started["dry_run"], summary["dry_run"], gemini.questions) == (False, False, asked)
        assert (summary["status"], summary["gemini_calls"], summary["updated"]) == ("completed", 0, {"foods": 2, "recipes": 1})
        rows, revision = await downloaded(anna, known=1)
        assert rows["foods"] == {bread["id"]: {**bread, "emoji": "🍞"}, old["id"]: {**old, "emoji": "🥖"}, pictured["id"]: pictured}
        assert (rows["recipes"], revision) == ({cooked["id"]: {**cooked, "emoji": "🥪"}}, 2)
    running(scenario)


async def everything(pool, but=()):
    """Every row of every table but the answers kept for the picker, without the columns `but` = {table: column}."""
    tables = [row["tablename"] for row in await pool.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    return {
        table: sorted(str({name: value for name, value in row.items() if name != dict(but).get(table)})
                      for row in await pool.fetch(f'SELECT * FROM "{table}"'))
        for table in tables if table != "emoji_picks"
    }


def test_the_emoji_job_changes_nothing_but_the_emoji_whatever_the_model_says(running):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        soup = {**food("Борщ"), "brand": "Хутір", "proteinPer100": 2, "fatPer100": 2.5, "carbsPer100": 6, "servingG": 300}
        bread, pictured = {**food("Хліб"), "emoji": "🥖"}, {**food("Молоко"), "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        cooked = {**made_of("Обід", (soup, 300), (bread, 50)), "emoji": "🍗", "description": "На двох"}
        await anna.change(inserts={"foods": [soup, bread, pictured], "recipes": [cooked], "diaryEntries": [entry(soup["id"])], **WEIGHT})
        his = {**food("Сир"), "emoji": "🧀"}
        await boris.change(inserts={"foods": [his]})

        def says(pick):
            """An answer that carries more than was asked for."""
            return {"what": "food", "emoji": pick, "name": "Інша назва", "brand": "Інший", "kcal": 1, "kcalPer100": 1,
                    "calories": 1, "proteinPer100": 1, "hasImage": True, "inLibrary": False}

        lunch = dish("Обід", "86% Борщ", "14% Хліб")  # 300 and 50 of 350 g
        gemini = Gemini({product("Борщ", "Хутір"): says("🍲"), lunch: says("🥘"), product("Хліб"): says("🍞"), product("Сир"): says(None)})
        only_emoji = {"foods": "emoji", "recipes": "emoji", "users": "revision"}

        async def revisions():
            return [await pool.fetchval("SELECT revision FROM users WHERE id = $1", person.user) for person in (anna, boris)]

        async def shown():
            return {row["name"]: row["emoji"] for table in ("foods", "recipes") for row in await pool.fetch(f"SELECT * FROM {table}")}

        before, before_but_the_emoji = await everything(pool), await everything(pool, only_emoji)

        await emoji_job(gemini).run(force=True, dry_run=True)
        assert await everything(pool) == before  # a dry run: not even the emoji

        await emoji_job(gemini).run()
        assert await everything(pool, only_emoji) == before_but_the_emoji
        assert await shown() == {"Борщ": "🍲", "Хліб": "🥖", "Молоко": None, "Обід": "🥘", "Сир": "🧀"}
        assert await revisions() == [2, 1]  # one step for the two rows of the one account, none for the other

        await emoji_job(gemini).run(force=True)
        assert await everything(pool, only_emoji) == before_but_the_emoji
        assert await shown() == {"Борщ": "🍲", "Хліб": "🍞", "Молоко": None, "Обід": "🥘", "Сир": None}
        assert await revisions() == [3, 2]
    running(scenario)


def test_the_emoji_job_keeps_a_recipe_that_got_another_name_and_a_product_that_got_a_picture_meanwhile(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        chicken, milk, part = has_one("Куряче стегно"), food("Молоко"), "100% Куряче стегно"
        renamed, same = made_of("Рол у лаваші", (chicken, 200)), made_of("Суп із куркою", (chicken, 200))
        base = (await anna.change(inserts={"foods": [chicken, milk], "recipes": [renamed, same]}))["revision"]

        def meanwhile(**parts):
            async def change():
                nonlocal base
                base = (await anna.change(base=base, **parts))["revision"]
            return change

        gemini = Gemini({product("Молоко"): "🥛", dish("Рол у лаваші", part): "🌯", dish("Суп із куркою", part): "🍲"})
        from_the_shop = {"id": milk["id"], "source": "zakaz", "catalogSlug": SHOP, "hasImage": True}
        gemini.during[product("Молоко")] = meanwhile(updates={"foods": [from_the_shop]})
        gemini.during[dish("Рол у лаваші", part)] = meanwhile(updates={"recipes": [{"id": renamed["id"], "name": "Рол великий"}]})

        summary = await emoji_job(gemini).run()

        assert (summary["updated"], summary["skipped"], summary["errors"]) == ({"foods": 0, "recipes": 1}, 2, 0)
        rows, revision = await downloaded(anna, known=1)
        assert rows["foods"][milk["id"]] == {**milk, **from_the_shop}  # it has a picture now, so it gets no emoji
        assert rows["recipes"] == {renamed["id"]: {**renamed, "name": "Рол великий"}, same["id"]: {**same, "emoji": "🍲"}}
        assert revision == 4  # two changes of the phone, then one step of the job
    running(scenario)


def test_a_question_that_fails_is_counted_and_asked_again_by_the_next_run(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        first, second, third, fourth = numbered(1, "Борщ"), numbered(2, "Рис"), numbered(3, "Сир"), numbered(4, "Хліб")
        await anna.change(inserts={"foods": [first, second, third, fourth]})
        # An error of the service, an answer out of form, and two answers around them.
        failing = Gemini({product("Борщ"): "🍲", product("Рис"): RuntimeError("500 INTERNAL"), product("Сир"): {"what": "cheese"},
                          product("Хліб"): "🍞"})

        summary = await emoji_job(failing).run()

        assert (summary["status"], summary["errors"], summary["gemini_calls"]) == ("completed", 2, 4)
        assert (summary["updated"]["foods"], failing.questions) == (2, [product(name) for name in ("Борщ", "Рис", "Сир", "Хліб")])
        rows, revision = await downloaded(anna, known=1)
        assert ([rows["foods"][row["id"]]["emoji"] for row in (first, second, third, fourth)], revision) == (["🍲", None, None, "🍞"], 2)
        assert await pool.fetchval("SELECT count(*) FROM emoji_picks") == 2  # a failure is not an answer: nothing is kept of it

        working = Gemini({product("Рис"): "🍚", product("Сир"): "🧀"})
        summary = await emoji_job(working).run()

        assert (summary["errors"], working.questions) == (0, [product("Рис"), product("Сир")])
        rows, revision = await downloaded(anna, known=2)
        assert ([rows["foods"][row["id"]]["emoji"] for row in (first, second, third, fourth)], revision) == (["🍲", "🍚", "🧀", "🍞"], 3)
    running(scenario)


@pytest.mark.parametrize("error", ["429 Too Many Requests", "RESOURCE_EXHAUSTED: the quota of the day is used up"])
def test_a_used_up_quota_ends_the_run_however_gemini_names_it(running, error):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        first, second, third = numbered(1, "Борщ"), numbered(2, "Рис"), numbered(3, "Сир")
        await anna.change(inserts={"foods": [first, second, third]})
        gemini = Gemini({product("Борщ"): "🍲", product("Рис"): RuntimeError(error), product("Сир"): "🧀"})

        summary = await emoji_job(gemini).run()

        assert (summary["status"], summary["updated"]["foods"], summary["errors"]) == ("stopped_rate_limited", 1, 0)
        assert gemini.questions == [product("Борщ"), product("Рис")]
        rows, revision = await downloaded(anna, known=1)
        assert ([rows["foods"][row["id"]]["emoji"] for row in (first, second, third)], revision) == (["🍲", None, None], 2)
        assert await pool.fetchval("SELECT count(*) FROM emoji_picks") == 1
    running(scenario)


def test_the_limit_of_a_run_counts_the_questions_and_a_run_that_needs_no_more_is_complete(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        foods = [numbered(number, name) for number, name in enumerate(("Борщ", "Рис", "Сир", "Хліб"), 1)]
        await anna.change(inserts={"foods": foods})
        picks = {product("Борщ"): "🍲", product("Рис"): "🍚", product("Сир"): "🧀", product("Хліб"): "🍞"}

        async def run(most):
            gemini = Gemini(picks)
            summary = await emoji_job(gemini, max_per_run=most).run()
            copy = await anna.ask("GET", "/v1/data", 200)
            found = {row["id"]: row["emoji"] for row in copy["data"]["foods"]}
            return summary["status"], gemini.questions, [found[row["id"]] for row in foods], copy["revision"]

        # Four are needed and two allowed: the third is not asked.
        assert await run(most=2) == ("partial_max_reached", [product("Борщ"), product("Рис")], ["🍲", "🍚", None, None], 2)
        # Two are needed and two allowed: the limit ends nothing.
        assert await run(most=2) == ("completed", [product("Сир"), product("Хліб")], ["🍲", "🍚", "🧀", "🍞"], 3)
        assert await run(most=1) == ("completed", [], ["🍲", "🍚", "🧀", "🍞"], 3)
    running(scenario)


def test_a_new_prompt_chooses_for_every_recipe_again_and_for_a_product_with_an_emoji_only_when_forced(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        bread, toast = food("Хліб"), dish("Тост", "100% Хліб")
        cooked = made_of("Тост", (bread, 100))
        await anna.change(inserts={"foods": [bread], "recipes": [cooked]})

        async def run(picks, **how):
            gemini = Gemini(picks)
            await emoji_job(gemini).run(**how)
            data = (await anna.ask("GET", "/v1/data", 200))["data"]
            return sorted(gemini.questions), data["foods"][0]["emoji"], data["recipes"][0]["emoji"]

        assert await run({product("Хліб"): "🍞", toast: "🥪"}) == (sorted([product("Хліб"), toast]), "🍞", "🥪")
        newer = {product("Хліб"): "🥖", toast: "🍕"}
        assert await run(newer) == ([], "🍞", "🥪")  # the same prompt: every answer is kept

        monkeypatch.setattr(emoji, "PROMPT_VERSION", emoji.PROMPT_VERSION + 1)

        assert await run(newer) == ([toast], "🍞", "🍕")  # the bread has an emoji, and that is all a product needs
        assert await run(newer, force=True) == ([product("Хліб")], "🥖", "🍕")
        assert await run({}, force=True) == ([], "🥖", "🍕")
    running(scenario)


@pytest.mark.parametrize("setting, runs", [(None, ["scheduled"]), ("false", [])])
def test_the_nightly_start_can_be_turned_off(monkeypatch, setting, runs):
    """deploy.sh tries a new container beside the running one with BACKFILL_ENABLED=false. BACKFILL_COLLECTIONS, which
    the server still has in its .env, switches nothing."""
    monkeypatch.setenv("BACKFILL_COLLECTIONS", "")
    monkeypatch.delenv("BACKFILL_ENABLED", raising=False)
    if setting:
        monkeypatch.setenv("BACKFILL_ENABLED", setting)
    started = []

    class Job:
        running = False

        async def run(self, reason):
            started.append(reason)

    class NoShares:
        async def delete_expired_shares(self):
            return 0

    async def nothing():
        pass

    monkeypatch.setattr(main.settings, "backfill_enabled", Settings(_env_file=None, database_url="unused").backfill_enabled)
    monkeypatch.setattr(main.settings, "backfill_start_hour", 0)
    monkeypatch.setattr(main.settings, "backfill_end_hour", 24)
    monkeypatch.setattr(main.settings, "backfill_check_interval_seconds", 0)
    monkeypatch.setattr(main, "backfiller", Job())
    monkeypatch.setattr(main, "db", NoShares())
    monkeypatch.setattr(main, "_clean_up", nothing)

    async def a_few_rounds():
        scheduler = asyncio.create_task(main._emoji_scheduler())
        await asyncio.sleep(0.05)
        scheduler.cancel()
        await asyncio.gather(scheduler, return_exceptions=True)

    asyncio.run(a_few_rounds())

    assert started == runs  # once a night, however often the scheduler looks


# -- after a change of a phone ---------------------------------------------------------------------------------------

class AtWork:
    """The job as the running service has it, which no test starts: it hears of the changes of the phones and looks at an
    account `after` seconds after its last one. `heard` is every account it was told of, in that order."""

    def __init__(self, gemini, monkeypatch, after=0.05):
        self.job, self.heard = emoji_job(gemini, after_change_seconds=after), []
        monkeypatch.setattr(main.server, "food_changed", self._changed)

    def _changed(self, user_id):
        self.heard.append(str(user_id))
        self.job.changed(user_id)

    async def __aenter__(self):
        self._worker = asyncio.create_task(self.job.work())
        return self

    async def __aexit__(self, error, *more):
        still_at_work = not self._worker.done()
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        assert still_at_work or error, "the worker ended by itself"

    async def settled(self):
        """Waits until every account that was named has been looked at."""
        async with asyncio.timeout(10):
            while self.job.waiting:
                await asyncio.sleep(0.01)


def test_a_product_gets_its_emoji_soon_after_the_change_which_does_not_wait_for_it(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        soup = food("Борщ")
        gemini, asked, answer = Gemini({product("Борщ"): "🍲"}), asyncio.Event(), asyncio.Event()

        async def thinking():
            asked.set()
            await answer.wait()

        gemini.during[product("Борщ")] = thinking

        async with AtWork(gemini, monkeypatch) as work:
            assert await anna.change(inserts={"foods": [soup]}) == {"revision": 1}
            await asyncio.wait_for(asked.wait(), 10)
            # Gemini is still thinking. The change was answered long ago, and the phone goes on.
            assert await downloaded(anna, known=1) is None
            assert await anna.change(base=1, inserts=WEIGHT) == {"revision": 2}
            assert work.job.waiting == 1

            answer.set()
            await work.settled()

            rows, revision = await downloaded(anna, known=2)
            assert (rows["foods"], revision) == ({soup["id"]: {**soup, "emoji": "🍲"}}, 3)
            # What the job wrote by itself starts nothing: three times its wait later nobody was named again.
            await asyncio.sleep(0.15)
            assert (work.heard, gemini.questions, work.job.waiting) == ([anna.user], [product("Борщ")], 0)
            assert await downloaded(anna, known=3) is None
    running(scenario)


def test_changes_that_follow_each_other_quickly_get_one_look_and_one_step(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        foods = [food("Борщ"), food("Рис"), food("Сир")]
        gemini = Gemini({product("Борщ"): "🍲", product("Рис"): "🍚", product("Сир"): "🧀"})

        async with AtWork(gemini, monkeypatch, after=0.3) as work:
            for base, row in enumerate(foods):
                assert await anna.change(base=base, inserts={"foods": [row]}) == {"revision": base + 1}
            assert (gemini.questions, work.job.waiting) == ([], 1)  # its turn has not come, and it is one turn
            await work.settled()

            rows, revision = await downloaded(anna, known=3)
            assert ([rows["foods"][row["id"]]["emoji"] for row in foods], revision) == (["🍲", "🍚", "🧀"], 4)
            assert (work.heard, len(gemini.questions)) == ([anna.user] * 3, 3)
    running(scenario)


def test_only_a_change_that_wrote_a_product_or_a_recipe_starts_a_look(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        soup = food("Борщ")
        gemini = Gemini({product("Борщ"): "🍲"})

        async with AtWork(gemini, monkeypatch) as work:
            await anna.change(inserts=WEIGHT)
            assert (work.heard, work.job.waiting) == ([], 0)

            await anna.change(base=1, inserts={"foods": [soup]})
            assert (work.heard, work.job.waiting) == ([anna.user], 1)
            await work.settled()  # the emoji is the third step of the account

            eaten = entry(soup["id"])
            await anna.change(base=3, inserts={"diaryEntries": [eaten], "weights": [{"day": "2026-01-02", "kg": 70}]})
            await anna.change(base=4, updates={"diaryEntries": [{"id": eaten["id"], "meal": "dinner"}]})
            await anna.change(base=5, deletes={"diaryEntries": [eaten["id"]]})
            # Nothing of these two is written: the one is behind the account, the other is refused.
            await anna.change(409, base=1, inserts={"foods": [food("Рис")]})
            await anna.change(422, base=6, inserts={"foods": [{**food("Сир"), "kcalPer100": -1}]})
            await anna.change(base=6, deletes={"foods": [soup["id"]]})
            assert (work.heard, work.job.waiting, gemini.questions) == ([anna.user], 0, [product("Борщ")])

            # A product that comes with its emoji is looked at, and nothing is asked or written for it.
            await anna.change(base=7, inserts={"foods": [{**food("Хліб"), "emoji": "🍞"}]})
            await work.settled()
            assert (work.heard, gemini.questions) == ([anna.user] * 2, [product("Борщ")])
            assert await downloaded(anna, known=8) is None
    running(scenario)


def test_a_copy_that_a_phone_gives_back_after_a_restore_gets_its_emoji_too(running, monkeypatch):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        old = anna.epoch
        async with pool.acquire() as conn:
            await finish_restore(conn)
        await anna.sign_in()
        await boris.sign_in()
        empty = {table: [] for table in ("foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries")}
        soup = food("Борщ")
        gemini = Gemini({product("Борщ"): "🍲"})

        async with AtWork(gemini, monkeypatch) as work:
            hers = {"epoch": anna.epoch, "lineage": {old: 4}, "data": {**empty, "foods": [soup]}}
            given = await anna.ask("POST", "/v1/data", 200, json=hers)
            await boris.ask("POST", "/v1/data", 200, json={"epoch": boris.epoch, "lineage": {old: 4}, "data": {**empty, **WEIGHT}})
            assert (given["data"]["foods"], work.heard) == ([soup], [anna.user])  # his copy has no product and no recipe
            await work.settled()

            rows, revision = await downloaded(anna, known=given["revision"])
            assert (rows["foods"], revision) == ({soup["id"]: {**soup, "emoji": "🍲"}}, given["revision"] + 1)
            assert await downloaded(boris, known=5) is None
    running(scenario)


def test_an_account_that_came_back_from_a_backup_is_left_alone_until_a_phone_wrote_to_it(running):
    async def scenario(phone, pool):
        anna, boris = phone("anna"), phone("boris")
        await anna.sign_in()
        await boris.sign_in()
        soup, rice, bread = food("Борщ"), food("Рис"), food("Хліб")
        assert await anna.change(inserts={"foods": [soup]}) == {"revision": 1}
        assert await boris.change(inserts={"foods": [rice]}) == {"revision": 1}
        old = anna.epoch
        async with pool.acquire() as conn:
            await finish_restore(conn)  # the backup has both at revision 1. Her phone is at 3 by now, with the bread
        await anna.sign_in()
        await boris.sign_in()
        gemini = Gemini({product("Борщ"): "🍲", product("Рис"): "🍚", product("Хліб"): "🍞"})

        summary = await emoji_job(gemini).run()

        # The answers are kept, but no account moves. A step of the revision would say that something was written since
        # the restore: her phone would not be told what it may hold more of, and would download over it.
        assert (summary["status"], summary["updated"]["foods"], summary["skipped"], summary["errors"]) == ("completed", 0, 2, 0)
        assert sorted(gemini.questions) == sorted([product("Борщ"), product("Рис")])
        for person, known in ((anna, 3), (boris, 1)):
            assert await person.ask("GET", "/v1/data", 409, params={"epoch": old, "knownRevision": known}) == {
                "code": "epoch_changed", "epoch": person.epoch, "restoredFrom": {old: 1}}

        # She gives back what she holds. He holds what the backup has, downloads it and goes on.
        empty = {table: [] for table in ("foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries")}
        hers = {"epoch": anna.epoch, "lineage": {old: 3}, "data": {**empty, "foods": [soup, bread]}}
        given = await anna.ask("POST", "/v1/data", 200, json=hers)
        assert (await downloaded(boris, known=0))[1] == 1
        assert await boris.change(base=1, inserts=WEIGHT) == {"revision": 3}  # the first one after a restore: his phone looks again

        summary = await emoji_job(gemini).run()

        assert (summary["updated"]["foods"], summary["skipped"], gemini.questions[2:]) == (3, 0, [product("Хліб")])
        rows, revision = await downloaded(anna, known=given["revision"])
        assert revision == given["revision"] + 1
        assert {row["name"]: row["emoji"] for row in rows["foods"].values()} == {"Борщ": "🍲", "Хліб": "🍞"}
        rows, revision = await downloaded(boris, known=3)
        assert (rows["foods"][rice["id"]]["emoji"], revision) == ("🍚", 4)
    running(scenario)


def test_an_account_that_changes_while_it_is_looked_at_waits_once_and_is_looked_at_again(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        soup, rice = food("Борщ"), food("Рис")
        gemini, asked, answer = Gemini({product("Борщ"): "🍲", product("Рис"): "🍚"}), asyncio.Event(), asyncio.Event()

        async def thinking():
            asked.set()
            await answer.wait()

        gemini.during[product("Борщ")] = thinking

        async with AtWork(gemini, monkeypatch) as work:
            assert await anna.change(inserts={"foods": [soup]}) == {"revision": 1}
            await asyncio.wait_for(asked.wait(), 10)
            assert await anna.change(base=1, inserts={"foods": [rice]}) == {"revision": 2}
            assert (work.heard, work.job.waiting) == ([anna.user] * 2, 1)  # named twice, and it is one account

            answer.set()
            await work.settled()

            rows, revision = await downloaded(anna, known=2)
            assert ([rows["foods"][row["id"]]["emoji"] for row in (soup, rice)], revision) == (["🍲", "🍚"], 4)
            assert (gemini.questions, work.job.waiting) == ([product("Борщ"), product("Рис")], 0)
    running(scenario)


@pytest.mark.parametrize("error", ["500 INTERNAL", "429 RESOURCE_EXHAUSTED"])
def test_a_choice_that_fails_costs_the_phone_nothing_and_is_made_after_its_next_change(running, monkeypatch, error):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        gemini = Gemini({product("Борщ"): RuntimeError(error)})

        async with AtWork(gemini, monkeypatch) as work:
            assert await anna.change(inserts={"foods": [food("Борщ")]}) == {"revision": 1}
            await work.settled()
            assert (gemini.questions, await downloaded(anna, known=1)) == ([product("Борщ")], None)

            gemini.picks.update({product("Борщ"): "🍲", product("Хліб"): "🍞"})
            assert await anna.change(base=1, inserts={"foods": [food("Хліб")]}) == {"revision": 2}
            await work.settled()

            rows, revision = await downloaded(anna, known=2)
            assert ({row["name"]: row["emoji"] for row in rows["foods"].values()}, revision) == ({"Борщ": "🍲", "Хліб": "🍞"}, 3)
            assert sorted(gemini.questions) == sorted([product("Борщ"), product("Борщ"), product("Хліб")])
    running(scenario)


def test_a_recipe_that_a_phone_sends_or_renames_has_the_choice_soon_after(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        chicken, part = has_one("Куряче стегно"), "100% Куряче стегно"
        cooked = {**made_of("Рол у лаваші", (chicken, 200)), "emoji": "🍗"}  # the emoji of its first ingredient, as an app sends it
        gemini = Gemini({dish("Рол у лаваші", part): "🌯", dish("Суп із куркою", part): "🍲", dish("Проба 2", part): None})

        async def emoji_after(revision, **change):
            assert await anna.change(base=revision, **change) == {"revision": revision + 1}
            await work.settled()
            copy = await anna.ask("GET", "/v1/data", 200)
            return copy["data"]["recipes"][0]["emoji"], copy["revision"]

        async with AtWork(gemini, monkeypatch) as work:
            assert await emoji_after(0, inserts={"foods": [chicken], "recipes": [cooked]}) == ("🌯", 2)
            assert await emoji_after(2, updates={"recipes": [{"id": cooked["id"], "name": "Суп із куркою"}]}) == ("🍲", 4)
            assert await emoji_after(4, updates={"recipes": [{"id": cooked["id"], "name": "Проба 2"}]}) == (None, 6)
            assert await emoji_after(6, updates={"recipes": [{"id": cooked["id"], "description": "На двох"}]}) == (None, 7)
            assert len(gemini.questions) == 3
    running(scenario)


def test_without_gemini_a_change_is_followed_by_nothing(running, monkeypatch):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        gemini = Gemini({product("Борщ"): "🍲"})
        gemini.enabled = False

        async with AtWork(gemini, monkeypatch) as work:
            assert await anna.change(inserts={"foods": [food("Борщ")]}) == {"revision": 1}
            await work.settled()
            assert (work.heard, gemini.questions, await downloaded(anna, known=1)) == ([anna.user], [], None)
    running(scenario)


@pytest.mark.parametrize("setting, at_work", [(None, True), ("false", False)])
def test_the_look_after_a_change_starts_with_the_service_unless_the_job_is_turned_off(monkeypatch, setting, at_work):
    """BACKFILL_ENABLED=false is how deploy.sh tries a new container beside the running one: it must choose nothing."""
    monkeypatch.delenv("BACKFILL_ENABLED", raising=False)
    if setting:
        monkeypatch.setenv("BACKFILL_ENABLED", setting)

    class Part:
        """Stands in for whatever the service opens when it starts and closes when it ends."""

        def prepare(self):
            pass

        def connect(self):
            pass

        async def close(self):
            pass

    class Store(Part):
        async def connect(self):
            pass

    async def pool(dsn):
        return Part()

    async def no_nightly_start():
        await asyncio.sleep(3600)

    without_a_key = FakeGemini()
    without_a_key.enabled = False  # so the worker has nothing to read for the account that is named below
    for name in ("images", "photos", "zakaz", "silpo", "varus", "off", "apple_http"):
        monkeypatch.setattr(main, name, Part())
    monkeypatch.setattr(main, "db", Store())
    monkeypatch.setattr(main, "connect", pool)
    monkeypatch.setattr(main, "_emoji_scheduler", no_nightly_start)
    monkeypatch.setattr(main.server, "pool", None)
    monkeypatch.setattr(main.server, "food_changed", main.server.food_changed)  # put back after the test
    monkeypatch.setattr(main.settings, "backfill_enabled", Settings(_env_file=None, database_url="unused").backfill_enabled)
    monkeypatch.setattr(main, "backfiller", EmojiBackfiller(main.server, Picker(None, without_a_key), after_change_seconds=0))

    async def a_change_in_the_running_service():
        async with main.lifespan(main.app):
            main.server.food_changed(uuid.uuid4())
            named = main.backfiller.waiting
            await asyncio.sleep(0.05)
            return named, main.backfiller.waiting

    # Named and then looked at; or, turned off, not even named.
    assert asyncio.run(a_change_in_the_running_service()) == ((1, 0) if at_work else (0, 0))
