import pytest

from app import sources
from conftest import off_product, zakaz_product

SCANNED = "2860414002223"
CAKE = zakaz_product("novus02860414000000", "Кекс Столичний", 488, 6.5, 28, 52.5, unit="kg")


@pytest.mark.parametrize("scanned, code", [
    ("02860414002223", "novus02860414000000"),
    ("02856495007660", "novus02856495000000"),
    ("02860414002224", None),
    ("02760414002223", None),
    ("00000028604145", None),
    ("04820000000017", None),
    ("novus02860414000000", None),
])
def test_the_novus_code_of_a_scale_label(scanned, code):
    assert sources.weighed_code(scanned) == code


@pytest.mark.parametrize("code, internal", [
    ("02860414002223", True), ("02012345678901", True), ("02912345678901", True), ("00000020001234", True),
    ("00250123456789", True), ("novus02860414000000", True),
    ("04820000000017", False), ("03017620422003", False), ("00000040111216", False), ("00041220576999", False),
])
def test_codes_that_mean_something_in_one_shop_only(code, internal):
    assert sources.is_internal(code) is internal


def test_a_weighed_product_is_found_by_its_scale_label(api, upstreams, db, gemini):
    upstreams.on("/stores/482010105/products/novus02860414000000/", {"product": CAKE})

    body = api.get(f"/v1/barcode/{SCANNED}").json()

    assert (body["name"], body["per100g"]["kcal"]) == ("Кекс Столичний", 488)
    assert (body["barcode"], body["slug"]) == ("02860414002223", "zakaz:novus02860414000000")
    assert db.products["zakaz:novus02860414000000"]["barcode"] == "novus02860414000000"
    assert (len(upstreams.requests), gemini.calls) == (1, [])


def test_another_weight_of_a_stored_product_is_served_when_the_shop_is_down(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", {"product": CAKE})
    api.get(f"/v1/barcode/{SCANNED}")
    upstreams.on("stores-api.zakaz.ua", 503)

    body = api.get("/v1/barcode/2860414007662").json()

    assert (body["cached"], body["barcode"], body["name"]) == (True, "02860414007662", "Кекс Столичний")


def test_a_weighed_product_opens_by_its_slug(api, upstreams):
    upstreams.on("/stores/482010105/products/novus02860414000000/", {"product": CAKE})

    assert api.get("/v1/product?slug=zakaz:novus02860414000000").json()["name"] == "Кекс Столичний"


@pytest.mark.parametrize("scanned", [SCANNED, "2012345678900", "2860414002224"])
def test_nobody_outside_the_shop_is_asked_about_its_own_code(api, upstreams, db, gemini, scanned):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", off_product("Something else", None, 100, 0, 0, 25))

    response = api.get(f"/v1/barcode/{scanned}")

    assert (response.status_code, response.json()) == (404, {"found": False, "barcode": f"0{scanned}"})
    assert (upstreams.calls("openfoodfacts"), gemini.calls, db.aliases) == ([], [], {})
