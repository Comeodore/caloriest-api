"""The one place that chooses an emoji (app/emoji.py): the closed list, what a question says and which questions are one,
how an answer is read, and what is kept of it in a real Postgres."""
import asyncio
import re

import pytest

from app import emoji, main
from app.emoji import EMOJI, Picker, product_question, read_pick, recipe_question
from app.restaurants import _DISHES
from conftest import FakeGemini, as_json
from test_answers import food, recipe
from test_backfill import Gemini, emoji_job, product
from test_gemini_call import client, google  # noqa: F401
from test_new_app import running  # noqa: F401

# Unicode's group Food & Drink without its dishware (🍴 🍽 🥄 🥢 🔪 🏺), typed from the code charts up to Unicode 15.0, whose
# last food is U+1FADB. The jar 🫙 is of that block too.
FOOD_AND_DRINK = [(0x2615, 0x2615), (0x1F32D, 0x1F330), (0x1F336, 0x1F336), (0x1F33D, 0x1F33D), (0x1F345, 0x1F373),
                  (0x1F375, 0x1F37C), (0x1F37E, 0x1F37F), (0x1F382, 0x1F382), (0x1F942, 0x1F943), (0x1F950, 0x1F961),
                  (0x1F963, 0x1F96F), (0x1F980, 0x1F980), (0x1F990, 0x1F991), (0x1F99E, 0x1F99E), (0x1F9AA, 0x1F9AA),
                  (0x1F9C0, 0x1F9CB), (0x1FAD0, 0x1FADB)]
OF_OTHER_GROUPS = "🍄🐟💧🌿🌻🌾"  # what stands for a food that has no picture of its own
VARIATION, JOINER = "\ufe0f", "\u200d"


# -- the list --------------------------------------------------------------------------------------------------------

def test_the_list_has_every_emoji_once():
    assert len(EMOJI) == len(set(EMOJI)) == len({entry.replace(VARIATION, "") for entry in EMOJI}) == 127


@pytest.mark.parametrize("entry", EMOJI)
def test_an_entry_of_the_list_is_one_emoji_of_food_or_drink(entry):
    sign = entry.removesuffix(VARIATION)

    assert len(sign) == 1 and JOINER not in entry  # one code point, so an iPhone that is not new draws it as one picture
    assert sign in OF_OTHER_GROUPS or any(first <= ord(sign) <= last for first, last in FOOD_AND_DRINK)


@pytest.mark.parametrize("not_food", ["🐚", "💩", "🍴", "🍽️", "🥢", "🙂", "🐔", "🐷", "🇺🇦", "\U0001fadc", "🍋\u200d🟩", "?", ""])
def test_the_list_has_nothing_else(not_food):
    assert not_food not in EMOJI
    with pytest.raises(ValueError):
        read_pick(as_json({"what": "something", "emoji": not_food}))


@pytest.mark.parametrize("dish", _DISHES, ids=lambda dish: dish.name)
def test_the_emoji_typed_for_a_restaurant_dish_is_of_the_list(dish):
    assert dish.emoji in EMOJI


def allowed(field):
    """Every value that this part of a JSON schema lets through, in both ways to write "one of these or null"."""
    if "anyOf" in field:
        return [value for part in field["anyOf"] for value in allowed(part)]
    if "enum" in field:
        return list(field["enum"])
    assert field.get("type") == "null", f"a field that takes anything: {field}"
    return [None]


def test_the_form_lets_the_model_say_an_emoji_of_the_list_or_none_and_one_prompt_serves_both(client, google):  # noqa: F811
    google.text = as_json({"what": "bread", "emoji": "🍞"})
    questions = [product("Хліб", "Хлібодар"), "Recipe: Юшка\nIngredients by weight: 70% Короп; 30% Картопля"]

    for question in questions:
        assert asyncio.run(client.emoji_answer(question)) == google.text

    (_, about_a_product), (_, about_a_recipe) = google.requests
    schema = about_a_product["generationConfig"]["responseJsonSchema"]
    assert list(schema["properties"]) == ["what", "emoji"]  # what it is comes first, the emoji follows from it
    assert sorted(schema["required"]) == ["emoji", "what"]
    assert sorted(allowed(schema["properties"]["emoji"]), key=str) == sorted([*EMOJI, None], key=str)
    assert [body["contents"][0]["parts"] for body in (about_a_product, about_a_recipe)] == [[{"text": q}] for q in questions]
    instruction = about_a_product["systemInstruction"]
    assert instruction == about_a_recipe["systemInstruction"] and "Recipe" in str(instruction) and "Product" in str(instruction)
    assert about_a_product["generationConfig"] == about_a_recipe["generationConfig"]


# -- the question ----------------------------------------------------------------------------------------------------

def test_a_product_is_asked_about_by_its_name_without_the_pack_and_the_brand_which_has_its_own_line():
    text = product_question("Кетчуп ХУТІР® Ніжний 380г", "Хутір").text

    assert text == "Product: Кетчуп Ніжний\nBrand: Хутір"
    assert product_question("Кетчуп Ніжний", None).text == product_question("Кетчуп Ніжний", "").text == "Product: Кетчуп Ніжний"


# name, brand, grams, kcal in 100 g. The water weighs but is not listed: 675 + 300 + 100 + 20 + 10 = 1105 g.
WRAP = [("Сметана 15%", None, 100, 160), ("Вода питна", None, 20, 0), ("Куряче стегно", None, 675, 180),
        ("Гірчиця", None, 10, 90), ("Лаваш тонкий", None, 300, 270)]


def test_a_recipe_is_asked_about_by_its_name_and_its_ingredients_with_calories_heaviest_first():
    text = recipe_question("Рол з куркою", WRAP).text

    assert text == "Recipe: Рол з куркою\nIngredients by weight: 61% Куряче стегно; 27% Лаваш тонкий; 9% Сметана 15%; 1% Гірчиця"


def stew(*grams):
    return [(f"Овоч {number}", None, weight, 40) for number, weight in enumerate(grams, 1)]


def test_a_recipe_names_six_ingredients_at_most():
    six = recipe_question("Рагу", stew(100, 600, 500, 400, 300, 200)).text  # 2100 g
    seven = recipe_question("Рагу", stew(100, 600, 500, 400, 300, 200, 700)).text  # 2800 g
    eight = recipe_question("Рагу", stew(100, 200, 300, 400, 500, 600, 700, 800)).text  # 3600 g

    assert six == "Recipe: Рагу\nIngredients by weight: 29% Овоч 2; 24% Овоч 3; 19% Овоч 4; 14% Овоч 5; 10% Овоч 6; 5% Овоч 1"
    assert seven == "Recipe: Рагу\nIngredients by weight: 25% Овоч 7; 21% Овоч 2; 18% Овоч 3; 14% Овоч 4; 11% Овоч 5; 7% Овоч 6"
    assert eight == "Recipe: Рагу\nIngredients by weight: 22% Овоч 8; 19% Овоч 7; 17% Овоч 6; 14% Овоч 5; 11% Овоч 4; 8% Овоч 3"


@pytest.mark.parametrize("ingredients", [[], [("Вода питна", None, 1000, 0)], [("Вода питна", None, 900, 0), ("Сіль", None, 5, 0)]])
def test_a_recipe_of_nothing_with_calories_is_asked_about_by_its_name_alone(ingredients):
    assert recipe_question("Узвар", ingredients).text == "Recipe: Узвар"


@pytest.mark.parametrize("name, brand", [
    ("кетчуп НІЖНИЙ", "хутір"),  # letter case
    ("  Кетчуп    Ніжний ", " Хутір  "),  # spaces
    ("Кетчуп® Ніжний™", "Хутір®"),
    ("Кетчуп Ніжний 380г", "Хутір"), ("Кетчуп Ніжний 0,5 л", "Хутір"),  # the size of the pack
    ("Кетчуп Хутір Ніжний", "Хутір"), ("Кетчуп ХУТІР® Ніжний 380 г", "хутір™"),  # the brand once more in the name
])
def test_the_same_product_written_another_way_is_the_same_question(name, brand):
    assert product_question(name, brand).key == product_question("Кетчуп Ніжний", "Хутір").key


@pytest.mark.parametrize("name, brand", [
    ("Кетчуп Ніжний", "Городина"), ("Кетчуп Ніжний", None), ("Кетчуп Гострий", "Хутір"), ("Майонез Ніжний", "Хутір"),
])
def test_another_product_or_brand_is_another_question(name, brand):
    assert product_question(name, brand).key != product_question("Кетчуп Ніжний", "Хутір").key


def test_the_fat_of_a_product_is_not_the_size_of_its_pack():
    assert product_question("Сметана 15%").key != product_question("Сметана 20%").key
    assert product_question("Сметана 15% 350 г").key == product_question("Сметана 15%").key


PILAF = [("Рис", None, 400, 130), ("Свинина", None, 300, 250), ("Морква", None, 200, 35)]


@pytest.mark.parametrize("name, ingredients", [
    ("Плов домашній", [("Морква", None, 150, 35), ("Свинина", None, 500, 250), ("Рис", None, 350, 130)]),  # grams and order
    ("плов  ДОМАШНІЙ ", PILAF),
    ("Плов домашній", [*PILAF, ("Вода питна", None, 600, 0)]),  # what has no calories is not of the question
    ("Плов домашній", [("РИС", None, 400, 130), ("свинина ", None, 300, 250), ("Морква", None, 200, 35)]),
])
def test_the_same_dish_with_other_grams_or_in_another_order_is_the_same_question(name, ingredients):
    assert recipe_question(name, ingredients).key == recipe_question("Плов домашній", PILAF).key


@pytest.mark.parametrize("name, ingredients", [
    ("Плов", PILAF),  # renamed
    ("Плов домашній", [("Рис", None, 400, 130), ("Курка", None, 300, 190), ("Морква", None, 200, 35)]),
    ("Плов домашній", PILAF[:2]),
    ("Плов домашній", [*PILAF, ("Часник", None, 20, 140)]),
    ("Плов домашній", []),
])
def test_a_renamed_dish_or_one_of_other_main_ingredients_is_another_question(name, ingredients):
    assert recipe_question(name, ingredients).key != recipe_question("Плов домашній", PILAF).key


def test_only_the_six_heaviest_ingredients_make_the_question():
    six = stew(700, 600, 500, 400, 300, 200)
    with_a_seventh = [*six, ("Часник", None, 10, 140)]
    with_another_seventh = [*six, ("Кріп", None, 15, 40)]
    with_another_sixth = [*six[:5], ("Кріп", None, 200, 40)]

    assert recipe_question("Рагу", with_a_seventh).key == recipe_question("Рагу", with_another_seventh).key
    assert recipe_question("Рагу", with_a_seventh).key == recipe_question("Рагу", six).key
    assert recipe_question("Рагу", with_another_sixth).key != recipe_question("Рагу", six).key


def test_a_product_and_a_recipe_of_one_name_are_two_questions_and_a_key_tells_nothing():
    bought, cooked = product_question("Борщ український"), recipe_question("Борщ український", [])

    assert bought.key != cooked.key
    for key in (bought.key, cooked.key, recipe_question("Плов домашній", PILAF).key):
        assert re.fullmatch("[0-9a-f]{64}", key)  # a SHA-256: nothing of the name can be read from it


# -- the answer ------------------------------------------------------------------------------------------------------

def test_an_emoji_of_the_list_is_the_answer():
    assert read_pick('{"what": "wrap", "emoji": "🌯"}') == "🌯"
    assert [read_pick(as_json({"what": "something", "emoji": entry})) for entry in EMOJI] == list(EMOJI)


def test_null_is_the_answer_none():
    assert read_pick('{"what": "unknown", "emoji": null}') is None


@pytest.mark.parametrize("said, listed", [("☕\ufe0f", "☕"), ("☕", "☕"), ("🌶", "🌶\ufe0f"), ("🌶\ufe0f", "🌶\ufe0f")])
def test_an_emoji_is_taken_with_and_without_its_variation_sign_and_kept_as_the_list_writes_it(said, listed):
    assert listed in EMOJI and read_pick(as_json({"what": "something", "emoji": said})) == listed


@pytest.mark.parametrize("text", ["", "🌯", "wrap, 🌯", '{"what": "wrap"}', '{"what": "wrap", "emoji": ', "[]", '["🌯"]', "null"])
def test_an_answer_out_of_form_is_a_failure(text):
    with pytest.raises(ValueError):
        read_pick(text)


@pytest.mark.parametrize("said", ["🐚", "💩", "🍋\u200d🟩", "🍗🍗", "🍗 ", " 🍗", "a 🍗", "chicken", "null", "", "\ufe0f",
                                  5, 0, ["🌯"], [], True, False, {"emoji": "🌯"}])
def test_anything_but_an_emoji_of_the_list_or_null_is_out_of_form(said):
    with pytest.raises(ValueError):
        read_pick(as_json({"what": "wrap", "emoji": said}))


# -- what is kept ----------------------------------------------------------------------------------------------------

class Saying(FakeGemini):
    """Says this text to every question, or raises this exception."""

    def __init__(self, said):
        super().__init__()
        self.said = said

    async def emoji_answer(self, question):
        self.questions.append(question)
        if isinstance(self.said, Exception):
            raise self.said
        return self.said


async def kept(pool):
    return sorted((row["emoji"] or "none", row["prompt_version"]) for row in await pool.fetch("SELECT * FROM emoji_picks"))


def test_an_answer_is_kept_and_none_is_an_answer_too(running):  # noqa: F811
    async def scenario(phone, pool):
        gemini = Gemini({product("Хліб"): "🍞", product("Цвяхи"): None})
        picker = Picker(main.db, gemini)

        for _ in range(2):
            picked = [await picker.pick(product_question(name)) for name in ("Хліб", "Цвяхи")]
            assert picked == ["🍞", None]

        assert gemini.questions == [product("Хліб"), product("Цвяхи")]  # each once
        assert await kept(pool) == [("none", emoji.PROMPT_VERSION), ("🍞", emoji.PROMPT_VERSION)]
        assert await Picker(main.db, Gemini({})).kept(product_question("ХЛІБ  ")) == (True, "🍞")
        assert await Picker(main.db, Gemini({})).kept(product_question("Цвяхи")) == (True, None)
        assert await Picker(main.db, Gemini({})).kept(product_question("Булка")) == (False, None)
    running(scenario)


@pytest.mark.parametrize("said", [RuntimeError("500 INTERNAL"), TimeoutError(), "", "🍞", '{"what": "bread"}', "[]",
                                  '{"what": "shell", "emoji": "🐚"}', '{"what": "bread", "emoji": "🍞 "}', '{"what": "bread", "emoji": 5}'],
                         ids=["error", "timeout", "nothing", "not a form", "no emoji in the form", "a list",
                              "an emoji that is not of the list", "text around the emoji", "a number"])
def test_a_failure_is_not_kept_and_the_question_is_asked_again(running, said):  # noqa: F811
    async def scenario(phone, pool):
        question = product_question("Хліб")

        with pytest.raises(Exception):
            await Picker(main.db, Saying(said)).pick(question)

        assert await kept(pool) == []
        now = Gemini({product("Хліб"): "🍞"})
        assert (await Picker(main.db, now).pick(question), now.questions) == ("🍞", [product("Хліб")])
    running(scenario)


def test_an_answer_of_another_prompt_version_is_not_an_answer_and_the_next_one_replaces_it(running, monkeypatch):  # noqa: F811
    async def scenario(phone, pool):
        first = emoji.PROMPT_VERSION
        question = product_question("Хліб")
        assert await Picker(main.db, Gemini({product("Хліб"): "🍞"})).pick(question) == "🍞"

        # A newer prompt, then the older one again, as after a release that was taken back.
        for version, says in ((first + 1, "🥖"), (first, None), (first + 2, "🥯")):
            monkeypatch.setattr(emoji, "PROMPT_VERSION", version)
            gemini = Gemini({product("Хліб"): says})
            picker = Picker(main.db, gemini)

            assert await picker.kept(question) == (False, None)
            assert [await picker.pick(question) for _ in range(2)] == [says, says]
            assert gemini.questions == [product("Хліб")]  # asked once for this version
            assert await kept(pool) == [(says or "none", version)]  # one row for the question, of the last prompt
    running(scenario)


def test_the_kept_answers_name_no_product_no_recipe_and_no_account(running):  # noqa: F811
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        bought = {**food("Вареники Бабусині 900г"), "brand": "Смакота"}
        cooked = {**recipe(bought["id"]), "name": "Юшка рибальська", "description": "Таємний рецепт дідуся"}
        await anna.change(inserts={"foods": [bought], "recipes": [cooked]})
        gemini = Gemini({product("Вареники Бабусині", "Смакота"): "🥟",
                         "Recipe: Юшка рибальська\nIngredients by weight: 100% Вареники Бабусині": "🍲"})

        summary = await emoji_job(gemini).run()

        assert (summary["updated"], len(gemini.questions)) == ({"foods": 1, "recipes": 1}, 2)
        rows = [dict(row) for row in await pool.fetch("SELECT * FROM emoji_picks")]
        assert sorted(row["emoji"] for row in rows) == ["🍲", "🥟"]
        assert all(re.fullmatch("[0-9a-f]{64}", row["question_key"]) for row in rows)
        everything = " ".join(str(value) for row in rows for value in row.values()).casefold()
        for word in ("вареники", "бабусині", "смакота", "юшка", "рибальська", "рецепт", anna.user, anna.user.replace("-", "")):
            assert word not in everything
        refers = await pool.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND 'emoji_picks'::regclass IN (conrelid, confrelid)")
        assert refers == 0  # no row of a user leads to an answer, and no answer to a user
    running(scenario)
