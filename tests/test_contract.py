"""What the installed app (no header) and the new one (X-Caloriest-Contract: 2) read."""
import pytest

from conftest import ADMIN, silpo_product, zakaz_product

NEW = {**ADMIN, "X-Caloriest-Contract": "2"}
JUICE = zakaz_product("04820000000017", "Сік 0,5л", 45, 0.5, 0, 10.8, volume=500)
RICE = zakaz_product("04820000000024", "Рис 1кг", 344, 7, 0.6, 78, weight=1000)
LOOSE = zakaz_product("novus02860414000000", "Кекс Столичний", 488, 6.5, 28, 52.5, unit="kg", weight=1000)
KEFIR = silpo_product("s1", "Кефір 1%", 41, 3, 1, 4.7, displayRatio="0,9л", barcodes=["3017620422003"])
RYAZHANKA = silpo_product("s2", "Ряжанка", 54, 2.9, 2.5, 4.9, displayRatio="", barcodes=["0250123456789"])

FIELDS = {"found", "cached", "source", "barcode", "slug", "name", "brand", "isLiquid", "unit", "defaultServingG",
          "servingName", "emoji", "imageURL", "per100g", "packageG"}


@pytest.fixture(autouse=True)
def shops(upstreams):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("/products/search/", {"results": [JUICE, RICE, LOOSE]})
    for product in (JUICE, RICE, LOOSE):
        upstreams.on(f"/products/{product['ean']}/", {"product": product})
    upstreams.on("search=", {"items": [silpo_product("s1", "Кефір"), silpo_product("s2", "Ряжанка")]})
    upstreams.on("/products/s1", KEFIR)
    upstreams.on("/products/s2", RYAZHANKA)


@pytest.mark.parametrize("headers, servings", [
    (ADMIN, [500, None, None, None, None]),
    ({**ADMIN, "X-Caloriest-Contract": "1"}, [500, None, None, None, None]),
    ({**ADMIN, "X-Caloriest-Contract": "latest"}, [500, None, None, None, None]),
    (NEW, [None] * 5),
    ({**ADMIN, "X-Caloriest-Contract": "3"}, [None] * 5),
])
def test_search_items(api, headers, servings):
    items = api.get("/v1/search", params={"q": "x"}, headers=headers).json()["items"]

    assert [i["barcode"] for i in items] == ["04820000000017", "04820000000024", None, "03017620422003", None]
    assert [i["packageG"] for i in items] == [500, 1000, None, 900, None]
    assert [i["defaultServingG"] for i in items] == servings


@pytest.mark.parametrize("path, package", [
    ("/v1/barcode/4820000000017", 500),
    ("/v1/product?slug=zakaz:04820000000024", 1000),
    ("/v1/product?slug=zakaz:novus02860414000000", None),
    ("/v1/product?slug=silpo:s1", 900),
])
def test_a_product_has_its_pack_but_no_serving(api, db, path, package):
    old, new = api.get(path).json(), api.get(path, headers=NEW).json()

    assert old["packageG"] == new["packageG"] == package
    assert old["defaultServingG"] == (500 if package == 500 else None)
    assert new["defaultServingG"] is None
    assert set(old) == set(new) == FIELDS
    assert db.products[old["slug"]]["package_g"] == package


def test_a_stored_product_has_them_too(api, upstreams):
    api.get("/v1/barcode/4820000000017")
    upstreams.on("stores-api.zakaz.ua", 503)

    old, new = api.get("/v1/barcode/4820000000017").json(), api.get("/v1/barcode/4820000000017", headers=NEW).json()

    assert (old["cached"], old["packageG"], old["defaultServingG"]) == (True, 500, 500)
    assert (new["cached"], new["packageG"], new["defaultServingG"]) == (True, 500, None)


def test_a_serving_of_gemini_is_a_real_one(api, gemini):
    gemini.answers["снікерс"] = {"found": True, "product_name": "Snickers", "calories": 485, "protein": 8.6, "fat": 22.8,
                                 "carbs": 60.5, "serving_g": 50, "serving_name": "1 батончик"}

    for headers in (ADMIN, NEW):
        body = api.get("/v1/ai", params={"q": "снікерс"}, headers=headers).json()
        assert (body["defaultServingG"], body["servingName"], body["packageG"]) == (50, "1 батончик", None)
        assert set(body) == FIELDS | {"query"}


def test_a_known_product_with_numbers_of_gemini_keeps_the_pack(api, upstreams, gemini):
    upstreams.on("/products/04820188110133/", {"product": zakaz_product("04820188110133", "Мохіто 0,5л", volume=500)})
    gemini.answers["Мохіто"] = {"found": True, "calories": 24, "protein": 0, "fat": 0, "carbs": 6, "serving_g": 250}

    body = api.get("/v1/barcode/4820188110133", headers=NEW).json()

    assert (body["source"], body["packageG"], body["defaultServingG"]) == ("gemini", 500, 250)


def test_no_new_source_for_anyone(api, db):
    """VARUS comes later; whatever is stored, only the known shops are served."""
    db.products["varus:1"] = {"slug": "varus:1", "name": "Печиво", "brand": None, "kcal": 450, "protein": 7, "fat": 15,
                              "carbs": 70, "barcode": "04820000000031", "source": "varus"}

    assert api.get("/v1/barcode/4820000000031").status_code == 404
    assert api.get("/v1/product?slug=varus:1").json()["reason"] == "unknown_slug"
