import pytest

from conftest import off_product, silpo_product, zakaz_product

from app import nutrition


def label(kcal, protein, fat, carbs, name=None):
    values = nutrition.usable_label({"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs}, name)
    return values["kcal"]


@pytest.mark.parametrize("name, strongest", [
    ("Пиво світле Львівське", "beer"), ("Сидр яблучний", "beer"), ("Craft beer IPA", "beer"),
    ("Вино червоне сухе", "wine"), ("Шампанське України брют", "wine"), ("Red wine", "wine"),
    ("Горілка Хортиця", "spirit"), ("Коньяк Шустов", "spirit"), ("Віскі Jameson", "spirit"), ("Лікер Baileys", "spirit"),
    ("Ром Captain Morgan", "spirit"), ("Джин Beefeater", "spirit"), ("Текіла Olmeca", "spirit"), ("Vodka", "spirit"),
    ("Напій алкогольний Shake", "spirit"), ("Напиток алкогольный", "spirit"), ("Напій спиртний Becherovka", "spirit"),
    ("Аперитив Aperol", "wine"), ("Напій слабоалкогольний Revo", "beer"), ("Сидр алкогольний", "beer"),
])
def test_alcohol_is_read_from_the_name(name, strongest):
    beer, wine, spirit = (nutrition.alcohol_limit(n) for n in ("пиво", "вино", "горілка"))
    assert nutrition.alcohol_limit(name) == {"beer": beer, "wine": wine, "spirit": spirit}[strongest]
    assert 0 < beer < wine < spirit


@pytest.mark.parametrize("name", [
    None, "", "Виноград білий", "Оцет винний", "Red wine vinegar", "Ромашка", "Ромова баба", "Джинджер ель безалкогольний",
    "Пиво безалкогольне", "Пиво Heineken 0,0", "Non-alcoholic beer", "Ginger", "Печиво", "Вафлі", "Сік",
    "Напій безалкогольний", "Напиток безалкогольный", "Аперитив безалкогольний Crodino", "Спирулина", "Оцет спиртовий",
])
def test_what_is_not_alcohol(name):
    assert nutrition.alcohol_limit(name) == 0


def test_the_strength_on_the_label_sets_the_limit():
    assert nutrition.alcohol_limit("Напій Shake 7% об.") == pytest.approx(7 * 0.789)
    assert nutrition.alcohol_limit("Пиво безалкогольне 0,5% об") == pytest.approx(0.5 * 0.789)
    assert nutrition.alcohol_limit("Bitter 4.5% vol") == pytest.approx(4.5 * 0.789)
    assert nutrition.alcohol_limit("Молоко 2,5% обезжирене") == 0


def test_alcohol_explains_energy_above_the_macros_only():
    beer = nutrition.alcohol_limit("Пиво")
    assert nutrition.macros_consistent(43, 0.5, 0, 3.6, alcohol_up_to=beer)[0]
    assert not nutrition.macros_consistent(43 * 4.184, 0.5, 0, 3.6, alcohol_up_to=beer)[0]
    assert not nutrition.macros_consistent(100, 0, 0, 60, alcohol_up_to=beer)[0]
    assert not nutrition.macros_consistent(43, 0.5, 0, 3.6)[0]


def test_known_alcohol_counts_both_ways():
    vodka = 40 * 0.789
    assert nutrition.macros_consistent(224, 0, 0, 0, alcohol=vodka)[0]
    assert not nutrition.macros_consistent(100, 0, 0, 0, alcohol=vodka)[0]


def test_a_label_may_have_less_energy_than_its_carbohydrates():
    assert label(180, 8, 5, 60, "Хлібці з клітковиною") == 180
    assert label(52, 2.9, 2.5, 4.7) == 52


@pytest.mark.parametrize("kcal, protein, fat, carbs, name", [
    (263, 5, 43, 9, "Песто"),
    (600, 5, 5, 50, None),
    (85, 0, 0, 2.6, "Zinfandel California"),
    (160, 0, 0, 25, "Aperol"),
])
def test_a_label_that_does_not_add_up_has_no_numbers(kcal, protein, fat, carbs, name):
    values = {"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs}
    assert nutrition.usable_label(values, name) == dict.fromkeys(values)


def test_macros_weigh_no_more_than_the_product():
    assert label(632, 12.1, 25.5, 88.6, "Багет") is None
    assert label(2644, 12.1, 25.5, 88.6, "Багет") is None
    assert label(884, None, 100, 5, "Олія") is None
    assert label(899, 0, 99.9, 0, "Олія") == 899
    assert label(400, 1, 0.5, 100, "Цукор") == 400
    assert nutrition.macros_consistent(421, 11, 13, 79)[0] is False


def test_kilojoules_in_the_kcal_field_are_converted():
    assert label(1799, 7, 15, 66, "Печиво") == pytest.approx(430, abs=0.1)
    assert label(63, 0.7, 0.1, 2.9, "Огірок") == pytest.approx(15.1, abs=0.1)
    assert label(180, 0.5, 0, 3.6, "Пиво світле") == pytest.approx(43, abs=0.1)


def test_an_incomplete_label_keeps_what_is_possible():
    assert label(263, 5, None, None) == 263
    assert label(None, 5, 43, 9) is None
    assert label(1000, 7, None, None) is None
    assert label(100, 5, 43, None) is None


def test_beer_from_open_food_facts_is_found(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", off_product("Lager", "Brewery", 43, 0.5, 0, 3.6, alcohol_100g=5))

    response = api.get("/v1/barcode/4820000000017")

    assert (response.status_code, response.json()["source"]) == (200, "off")
    assert gemini.calls == []


def test_open_food_facts_beer_without_its_strength_is_told_by_name(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", off_product("Пиво світле", "Броварня", 43, 0.5, 0, 3.6))

    assert api.get("/v1/barcode/4820000000017").json()["source"] == "off"


def test_gemini_may_answer_for_wine(api, gemini):
    gemini.answers["вино червоне"] = {
        "found": True, "product_name": "Вино червоне сухе", "calories": 76, "protein": 0.1, "fat": 0, "carbs": 2.6,
        "is_liquid": True,
    }
    gemini.answers["морс"] = {
        "found": True, "product_name": "Морс", "calories": 76, "protein": 0.1, "fat": 0, "carbs": 2.6, "is_liquid": True,
    }

    assert api.get("/v1/ai", params={"q": "вино червоне"}).json()["per100g"]["kcal"] == 76
    assert api.get("/v1/ai", params={"q": "морс"}).status_code == 404


PESTO = zakaz_product("04820000000017", "Песто", 263, 5, 43, 9)
COOKIES_IN_KJ = zakaz_product("04820000000024", "Печиво", 1799, 7, 15, 66)


def test_search_leaves_out_numbers_that_do_not_add_up(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", {"results": [PESTO, COOKIES_IN_KJ]})
    upstreams.on("/products/s1", silpo_product("s1", "Соус", 263, 5, 43, 9))
    upstreams.on("/products/s2", silpo_product("s2", "Хлібці", 180, 8, 5, 60))
    upstreams.on("search=", {"items": [silpo_product("s1", "Соус"), silpo_product("s2", "Хлібці")]})

    items = api.get("/v1/search", params={"q": "соус"}).json()["items"]

    assert [(i["slug"], i["kcal100"]) for i in items] == [("zakaz:04820000000024", 430.0), ("silpo:s2", 180.0)]


def test_a_scan_goes_on_when_the_numbers_do_not_add_up(api, upstreams, db):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", {"product": PESTO})
    upstreams.on("/stores/48215611/", {"product": zakaz_product("04820000000017", "Песто", 442, 5, 43, 9)})

    body = api.get("/v1/barcode/4820000000017").json()

    assert body["per100g"]["kcal"] == 442
    assert db.products["zakaz:04820000000017"]["kcal"] == 442
