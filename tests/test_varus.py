import asyncio
import json

import httpx
import pytest

from app.sources import Found, SourceUnavailable
from app.varus import VarusClient


def recorded(sku, code, name, brand, kcal, protein, fat, carb, weight, volume, photo):
    """One product as varus.ua answered in December 2026; a value it left out is None."""
    source = {
        "sku": sku, "barCode": code, "name": name, "brand_data": {"name": brand}, "energyKcal": kcal,
        "protein": protein, "fat": fat, "carb": carb, "weight": weight, "volume": volume, "fv_image_timestamp": photo,
    }
    return {k: v for k, v in source.items() if v is not None}


CREAMO = recorded("2650473", "4823105816972", "Батончик АВК Королівський шарм Creamo з фруктозою 25 г", "АВК",
                  "550 ккал/100г\t", "8.2 г/100г", "37.0 г/100г", "33.1 г/100г", 25, "0", 1797806314)
OIL = recorded("2606984", "2060698400009", "Олія соняшникова Varto рафінована дезодорована виморожена з вітамінами А, D 850 мл",
               "Varto", "899 ккал", "0 г/100г", "92 г/100г", "0 г/100г", 0, "850", 1797842709)
MILK_BY_WEIGHT = recorded("158826", "4820003483763", "Молоко Бурьонка 3.2% ультрапастеризоване 1 л", "Бурьонка",
                          "58 ккал/100г", "2.8 г/100г", "3.2 г/100г", "4.7 г/100г", 1000, "0", 1797877176)
MILK_IN_GRAMS = recorded("2586538", "4823005207146", "Молоко Яготинське 2.6% пастеризоване 900 г", "Яготинське",
                         "53 ккал/100г", "2.8 г/100г", "2.6 г/100г", "4.7 г/100г", 900, "900", 1797733076)
WEIGHED_SAUSAGE = recorded("2614157", "2206409", "Ковбаски Бащинський Кабаносі напівкопчені перший гатунок вагові",
                           "Бащинський", "341", "15 г", "30 г", "2.7 г", 0, "0", 1734696411)
SMOKED_SAUSAGE = recorded("2604190", "4823036503392", "Ковбаса Алан Українська сирокопчена вищий гатунок 80г", "Алан",
                          "416 ккал/100г", "25.7 г/100г", "34.6 г/100г", "<0.5 г/100г", 80, "0", 1797884545)
WINE = recorded("2540693", "854559000062", "Вино Stemmari Moscato біле напівсолодке 0.75 л", "Stemmari",
                "50-150 ккал/100г", "0 г/100г", "0 г/100г", "10 г/100г", 0, "750", 1762349595)
NUTS = recorded("2569322", "4820153750302", "Фундук смажений 200 г", "Без бренду",
                "632 ккал/100г", "18 г/100г", "56.7 г/100г", "13.1 г/100г", 200, "0", 1762349595)


def answer(*products, **extra):
    return {
        "timed_out": False,
        "_shards": {"total": 3, "successful": 3, "skipped": 0, "failed": 0},
        "hits": {"total": {"value": len(products)}, "hits": [{"_source": p} for p in products]},
        **extra,
    }


@pytest.fixture
def ask(upstreams):
    """`ask(method, argument, answer)`: calls a client while the shop gives this answer."""

    def call(method, argument, shop_answer, delay=0.0, timeout=5.0, **kwargs):
        upstreams.on("varus.ua", shop_answer, delay)
        client = VarusClient(timeout)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(upstreams), base_url=client._client.base_url)
        return asyncio.run(getattr(client, method)(argument, **kwargs))

    return call


@pytest.fixture
def numbers(ask):
    """The numbers of a product with this label: kcal, protein, fat, carbs. None when it has no usable ones."""

    def read(name="Товар", **label):
        found = ask("search", "x", answer({**CREAMO, "name": name, **label}))
        return tuple(found[0]["per100g"].values()) if found else None

    return read


def sent(upstreams) -> dict:
    return json.loads(httpx.URL(upstreams.requests[-1]).params["request"])["query"]


def test_find_returns_the_product(ask):
    assert ask("find", "4823105816972", answer(CREAMO)) == Found(asked=1, product={
        "provenance": "varus",
        "id": "2650473",
        "ean": "04823105816972",
        "barcodes": ["04823105816972"],
        "name": "Батончик АВК Королівський шарм Creamo з фруктозою 25 г",
        "brand": "АВК",
        "per100g": {"kcal": 550.0, "protein": 8.2, "fat": 37.0, "carbs": 33.1},
        "isLiquid": False,
        "weight": 25.0,
        "packSize": 25.0,
        "hasNutrition": True,
        "macrosDerived": [],
        "imageURL": "https://varus.ua/img/product/300/300/2650473",
        "imageLargeURL": "https://varus.ua/img/product/1140/1140/2650473",
    })


@pytest.mark.parametrize("scanned, spellings", [
    ("04823105816972", ["4823105816972"]),
    ("2060698400009", ["2060698400009"]),
    ("0854559000062", ["854559000062", "0854559000062"]),
    ("80935100", ["80935100", "000080935100", "0000080935100"]),
])
def test_a_barcode_is_asked_as_the_shop_writes_it(ask, upstreams, scanned, spellings):
    assert ask("find", scanned, answer()) == Found(asked=1)
    assert sent(upstreams) == {"terms": {"barCode": spellings}}


@pytest.mark.parametrize("code", [
    "2860414002223", "2200037001234", "novus02860414000000", "14820000000021", "20001234", "код", "",
])
def test_codes_that_are_not_of_this_shop_are_not_asked(ask, upstreams, code):
    assert ask("find", code, answer(CREAMO)) == Found()
    assert upstreams.requests == []


@pytest.mark.parametrize("product, code", [
    (CREAMO, "04823105816972"),
    (OIL, "02060698400009"),
    (WINE, "00854559000062"),
    (WEIGHED_SAUSAGE, None),
    ({**CREAMO, "barCode": "48201135781201"}, None),
    ({**CREAMO, "barCode": "4823105816973"}, None),
    ({**CREAMO, "barCode": None}, None),
])
def test_the_barcode_of_a_product(ask, product, code):
    mapped = ask("product", product["sku"], answer(product))

    assert (mapped["ean"], mapped["barcodes"]) == (code, [code] if code else [])


def test_find_never_returns_another_product(ask):
    assert ask("find", "4823105816972", answer(NUTS, WEIGHED_SAUSAGE)) == Found(asked=1)


def test_find_knows_the_name_of_a_product_without_numbers(ask):
    found = ask("find", "854559000062", answer(WINE))

    assert (found.product, found.known["name"], found.known["hasNutrition"]) == (None, WINE["name"], False)


def test_a_complete_record_goes_before_an_incomplete_one(ask):
    found = ask("find", "4823105816972", answer({**CREAMO, "sku": "1", "energyKcal": None}, CREAMO))

    assert (found.product["id"], found.known) == ("2650473", None)


def test_a_product_is_asked_by_its_number(ask, upstreams):
    product = ask("product", "2614157", answer({**CREAMO, "sku": "26141570"}, WEIGHED_SAUSAGE))

    assert (product["id"], product["ean"], product["hasNutrition"]) == ("2614157", None, True)
    assert sent(upstreams) == {"term": {"sku": "2614157"}}
    assert ask("product", "2614157", answer(CREAMO)) is None


@pytest.mark.parametrize("sku", ["", "26-14", "2614157 ", "2614157/..", "номер", '1"}'])
def test_a_number_is_letters_and_digits_only(ask, upstreams, sku):
    assert ask("product", sku, answer(CREAMO)) is None
    assert upstreams.requests == []


def test_search_returns_only_complete_products(ask, upstreams):
    found = ask("search", "горіх", answer(CREAMO, WINE, NUTS, {**CREAMO, "sku": "1/2"}, {**CREAMO, "name": " "}), limit=40)

    assert [p["id"] for p in found] == ["2650473", "2569322"]
    assert httpx.URL(upstreams.requests[0]).params["size"] == "40"
    assert sent(upstreams)["bool"]["must"] == [{"match": {"name": {"query": "горіх", "operator": "and"}}}]


@pytest.mark.parametrize("text, macros, kcal", [
    ("550 ккал/100г\t", ("8.2 г/100г", "37.0 г/100г", "33.1 г/100г"), 550),
    ("546,9 ккал/100 г", ("8.2 г/100г", "37.0 г/100г", "33.1 г/100г"), 546.9),
    ("596  ккал/100г", ("27.5 г /100г", "49.4 г /100г", "10.24г /100г"), 596),
    ("478ккал /100г", ("6г /100г", "20г /100г", "68г /100г"), 478),
    ("41 ккал/100 мл", ("0 г/100 мл", "0 г/100 мл", "10.2 г/100 мл"), 41),
    ("332 ккал/100гр", ("11 г/100гр", "35 г/100гр", "0 г/100гр"), 332),
    ("824 ккал", ("0 г/100 г", "91.6 г/100 г", "0 г/100 г"), 824),
    ("133", ("2.9 г", "3.7 г", "21 г"), 133),
    ("364 ккал, 1510 кДж/100г", ("23 г/ 100 г", "30 г/ 100 г", "0.5 г/100г"), 364),
    ("131.6 ккал/100г\t~551 кДж/100г*", ("11.1 г/100г", "6.4 г/100г", "7.4 г/100г"), 131.6),
])
def test_energy_text(numbers, text, macros, kcal):
    protein, fat, carb = macros

    assert numbers(energyKcal=text, protein=protein, fat=fat, carb=carb)[0] == kcal


@pytest.mark.parametrize("name, text, macros, kcal", [
    ("Цукерки Milka Великдень", "539 кДж/100 г", ("6.1 г/100 г", "31 г/100 г", "57 г/100 г"), 539),
    ("Креветки Vici", "98 кДж/100 г", ("20 г/100 г", "1.8 г/100 г", "0 г/100 г"), 98),
    ("Коньяк Kaheturi 3 роки", "239 кДж/100 г", ("0 г/100 г", "0 г/100 г", "1.5 г/100 г"), 239),
    ("Коньяк Bolgrad 3 зірки", "1000 кДж/100г", ("0 г/100г", "0 г/100г", "1.5 г/100г"), 239),
    ("Майонез Coosur", "2385 кДж/100г", ("0.6 г/100г", "60 г/100г", "6 г/100г"), 570),
    ("Напій Mirinda Апельсин Zero Sugar", "179 ккал/100мл", ("0 г/100мл", "0 г/100мл", "11.2 г/100мл"), 42.8),
])
def test_the_macros_tell_kilocalories_from_kilojoules(numbers, name, text, macros, kcal):
    protein, fat, carb = macros

    assert numbers(name, energyKcal=text, protein=protein, fat=fat, carb=carb)[0] == pytest.approx(kcal, abs=0.1)


def test_kilojoules_are_not_read_without_all_the_macros(ask):
    drink = {**CREAMO, "energyKcal": "347 кДж/100мл", "protein": "0 г/100мл", "fat": None, "carb": "8.3 г/100мл"}

    assert ask("product", CREAMO["sku"], answer(drink))["per100g"]["kcal"] is None


@pytest.mark.parametrize("text", [
    "80-90 ккал/100г", "603/437/455 ккал/100г", "180 ккал/порция", "10.74 ккал/4.5г", "252 г/100гр", "-", None,
])
def test_energy_that_is_not_per_100_is_missing(ask, text):
    assert ask("product", CREAMO["sku"], answer({**CREAMO, "energyKcal": text}))["per100g"]["kcal"] is None


@pytest.mark.parametrize("text, grams", [
    ("26.6 г/100 г", 26.6),
    ("0,48  г/100г", 0.48),
    ("27.5 г /100г", 27.5),
    ("5.9г/100г", 5.9),
    ("23.5 г100г", 23.5),
    ("9.6/100 г", 9.6),
    ("2.9 г", 2.9),
    ("7.6", 7.6),
    ("20 г/100гр ", 20),
    ("≥14.4 г/100 г", None),
    ("<0.5 г/100г", None),
    ("3-5 г/100г", None),
    ("8.2/3.5/3 г/100г", None),
    ("5.1 г/порция", None),
    ("0.37 г/4.5г", None),
    ("2.82 мг/100г", None),
    ("г/100г", None),
    ("92 из них сахара, г/100г", None),
])
def test_macro_text(ask, text, grams):
    # Without energy nothing is derived and nothing is rejected: this is the text alone.
    product = {**CREAMO, "energyKcal": None, "protein": text}

    assert ask("product", CREAMO["sku"], answer(product))["per100g"]["protein"] == grams


def test_a_trace_that_the_energy_leaves_no_room_for_is_zero(ask):
    product = ask("search", "ковбаса", answer(SMOKED_SAUSAGE))[0]

    assert product["per100g"] == {"kcal": 416.0, "protein": 25.7, "fat": 34.6, "carbs": 0.0}
    assert product["macrosDerived"] == ["carbs"]


def test_numbers_that_do_not_add_up_are_left_out(numbers):
    assert numbers("Сир Тофу", energyKcal="132,4 ккал", protein="5 г/100г", fat="5,3 г/100г", carb="3,6 г/100г") is None
    assert numbers("Горілка Перепілка 40%", energyKcal="234 ккал/100г", protein="0 г/100г", fat="0 г/100г",
                   carb="0.1 г/100г") == (234, 0, 0, 0.1)


@pytest.mark.parametrize("name, plausible", [
    ("Вода Akvile слабогазована зі смаком гранату 1500 мл", True),
    ("Напій Ізоtа з вмістом соди 950 мл", True),
    ("Чай Лорд Байрон зелений натуральний 25х1.8 г", True),
    ("Кава мелена Kurukahveci Mehmet Efendi 100 г", True),
    ("Сіль Морячка морська Екстра йодована виварна 1 кг", True),
    ("Сода Dr.Oetker харчова 50 г", True),
    ("Замінник цукру Health Hunter Еритритол 280 г", True),
    ("Стевія Green Leaf солодка 1:1 100 г", True),
    ("Горілка Staritsky Levitsky Reserve 40% 0.5 л", False),
    ("Напій алкогольний Black Duck Honey 40% 0.5 л", False),
    ("Напій слабоалкогольний MIX 0,33 л", False),
    ("Перець Еко чорний мелений 10 г", False),
    ("Суміш спецій Еко італійські трави 10 г", False),
    ("Чипси морська сіль 100 г", False),
    ("Чайна ковбаса", False),
    ("Олія соняшникова 850 мл", False),
])
def test_zero_for_everything_counts_only_where_it_can_be_true(ask, name, plausible):
    zeros = {"energyKcal": "0 ккал/100г", "protein": "0 г/100г", "fat": "0 г/100г", "carb": "0 г/100г"}
    product = ask("product", CREAMO["sku"], answer({**CREAMO, "name": name, **zeros}))

    assert (product["name"], product["hasNutrition"]) == (name, plausible)
    assert set(product["per100g"].values()) == ({0} if plausible else {None})


@pytest.mark.parametrize("product, liquid, pack", [
    (CREAMO, False, 25),
    (OIL, True, 850),
    (MILK_BY_WEIGHT, True, 1000),
    (MILK_IN_GRAMS, False, 900),
    (WEIGHED_SAUSAGE, None, None),
])
def test_liquid_and_pack_size(ask, product, liquid, pack):
    mapped = ask("search", "x", answer(product))[0]

    assert (mapped["isLiquid"], mapped["packSize"]) == (liquid, pack)


def test_no_brand_is_not_a_brand(ask):
    assert ask("search", "фундук", answer(NUTS))[0]["brand"] is None


def test_a_product_without_a_photo_has_no_address(ask):
    product = ask("search", "x", answer({**CREAMO, "fv_image_timestamp": None}))[0]

    assert (product["imageURL"], product["imageLargeURL"]) == (None, None)


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("slow"),
    httpx.ConnectError("no route"),
    403,
    404,
    503,
    httpx.Response(302, headers={"location": "https://varus.ua/"}),
    httpx.Response(200, text="<html>checking your browser</html>"),
    httpx.Response(200, json=[]),
    {"error": "bad request"},
    {"hits": {}},
    {"hits": {"hits": [{"_id": "1"}]}},
    {"hits": {"hits": [{"_source": "text"}]}},
    answer(timed_out=True),
    answer(_shards={"total": 3, "successful": 2, "failed": 1}),
])
@pytest.mark.parametrize("method, argument", [("search", "молоко"), ("find", "4823105816972"), ("product", "2650473")])
def test_a_source_that_is_down_is_not_an_empty_answer(ask, failure, method, argument):
    with pytest.raises(SourceUnavailable):
        ask(method, argument, failure)


def test_a_slow_answer_is_not_waited_for(ask):
    with pytest.raises(SourceUnavailable):
        ask("search", "x", answer(CREAMO), delay=2, timeout=0.05)
