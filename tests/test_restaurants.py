"""Dishes of restaurants are answered from the table of their own numbers, before Gemini."""

import pytest

from app import main
from app.nutrition import macros_consistent
from app.restaurants import _DISHES, _row, find_dish

LARGE, MEDIUM, SMALL = "Картопля Фрі велика", "Картопля Фрі середня", "Картопля Фрі маленька"
WEDGES, KETCHUP, TASTY, NUGGETS = "Картопляні діпи", "Кетчуп", "Біг Тейсті Сингл", "Чікен МакНагетс, 6 шт."


@pytest.mark.parametrize("question, name", [
    ("картопля фрі велика mcdonald's", LARGE),
    ("картопля фрі велика мак", LARGE),
    ("Картопля Фрі велика Мак Дональдс", LARGE),
    ("макдональдз большая картошка фри", LARGE),
    ("картопля фрі маленька мак", SMALL),
    ("картопля фрі середня макдональдс", MEDIUM),
    ("картопля фрі mcdonalds", MEDIUM),
    ("діпи mcdonalds", WEDGES),
    ("картопляні діпи McDonald’s", WEDGES),
    ("соус кетчуп мак дональдс", KETCHUP),
    ("соус кетчуп мак дональдс 1 порція", KETCHUP),
    ("big tasty single", TASTY),
    ("биг тейсти сингл бургер мак дональдс", TASTY),
    ("біг тейсті", TASTY),
    ("Біг Тейсті® Сингл", TASTY),
    ("макнагетси 6 шт макдональдс", NUGGETS),
    ("нагетси mcdonald’s", NUGGETS),
    ("нагетси mcdonalds 6 штук", NUGGETS),
    ("мак нагетс", NUGGETS),
    ("Чікен МакНагетс®", NUGGETS),
    ("mcnuggets", NUGGETS),
])
def test_a_dish_is_found_however_it_is_asked(question, name):
    assert find_dish(question)["name"] == name


@pytest.mark.parametrize("question", [
    "кетчуп", "кетчуп торчин лагідний", "картопля фрі", "нагетси", "картопляні діпи",  # nobody named the restaurant
    "макдональдс", "мак", "картопля макдональдс", "",  # nor the dish
    "біг тейсті дабл", "мак нагетс 9 шт мак дональдс", "картопля фрі велика сільпо", "кисло-солодкий соус мак дональдс",
    "mcdonalds картопля по-селянські", "біг мак бургер мак дональдс", "булочка з маком", "фрі і кетчуп макдональдс",
])
def test_another_question_is_left_to_gemini(question):
    assert find_dish(question) is None


@pytest.mark.parametrize("dish", _DISHES, ids=lambda dish: dish.name)
def test_the_typed_numbers_add_up(dish):
    row = _row(dish)
    ok, expected = macros_consistent(row["kcal"], row["protein"], row["fat"], row["carbs"])

    assert ok and abs(row["kcal"] - expected) <= 0.05 * expected


def test_the_answer(api, upstreams, db, gemini):
    db.down = True
    gemini.enabled = False

    for refresh in ("false", "true"):
        response = api.get("/v1/ai", params={"q": "Кетчуп Макдональдс", "refresh": refresh})

        assert response.status_code == 200
        body = response.json()
        assert body["per100g"] == {"kcal": 103.6, "protein": 1.4, "fat": 0, "carbs": 23.9}
        assert (body["found"], body["source"], body["name"], body["brand"]) == (True, "gemini", "Кетчуп", "McDonald's")
        assert (body["defaultServingG"], body["servingName"], body["unit"]) == (28, "1 порція", "g")
    assert (gemini.calls, upstreams.requests) == ([], [])


def test_it_has_the_fields_of_any_other_answer(api, gemini):
    gemini.answers["снікерс"] = {"found": True, "product_name": "Snickers", "calories": 485, "protein": 8.6, "fat": 22.8,
                                 "carbs": 60.5}

    ours, other = (api.get("/v1/ai", params={"q": q}).json() for q in ("біг тейсті", "снікерс"))

    assert set(ours) == set(other)


def test_a_wrong_stored_answer_is_not_served_any_more(api, db, gemini):
    db.products["gemini-old"] = {**dict.fromkeys(db.FIELDS), "slug": "gemini-old", "name": "Tomato ketchup", "source": "gemini",
                                 "kcal": 139, "protein": 1.6, "fat": 0.2, "carbs": 30.7}
    db.aliases["соус кетчуп мак дональдс"] = {"slug": "gemini-old", "found": True, "created_at": None}

    assert api.get("/v1/ai", params={"q": "соус кетчуп мак дональдс"}).json()["per100g"]["kcal"] == 103.6
    assert main.lookup.gemini.calls == []


def test_a_dish_keeps_the_emoji_typed_here_and_the_picker_is_not_asked(api, gemini):
    gemini.picks["Product: Картопля Фрі велика\nBrand: McDonald's"] = "🥔"

    body = api.get("/v1/ai", params={"q": "картопля фрі велика макдональдс"}).json()

    assert (body["found"], body["name"], body["emoji"]) == (True, LARGE, "🍟")
    assert (gemini.calls, gemini.questions) == ([], [])
