import asyncio

import pytest

from app import main, sources
from conftest import ADMIN, off_product, silpo_product, zakaz_product

CODE = "04820000000024"
OTHER_CODE = "03017620422003"
KEFIR = silpo_product("s1", "Кефір 1%", 41, 3, 1, 4.7, brand="Премія",
                      barcodes=["0250123456789", "4820000000024", "14820000000021", "3017620422003", "4820000000025", None])


@pytest.fixture
def seen_in_search(api, upstreams):
    """Kefir was among the results of a search; now nobody knows its code."""
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", {"results": []})
    upstreams.on("search=", {"items": [silpo_product("s1", "Кефір 1%")]})
    upstreams.on("/products/s1", KEFIR)
    api.get("/v1/search", params={"q": "кефір"})
    upstreams.on("stores-api.zakaz.ua", 404)


@pytest.mark.parametrize("raw, code", [
    ("4820000000024", CODE), (4820000000024, CODE), ("96385074", "00000096385074"), ("036000291452", "00036000291452"),
    ("4820000000025", None), ("14820000000021", None), ("0250123456789", None), ("2860414002223", None),
    ("0000000000000", None), ("", None), (None, None), ("код", None),
])
def test_only_codes_that_are_the_same_in_every_shop_are_kept(raw, code):
    assert sources.retail_code(raw) == code


def test_a_silpo_product_seen_in_search_can_be_scanned(api, db, gemini, seen_in_search):
    assert db.products["silpo:s1"]["barcodes"] == [CODE, OTHER_CODE]

    for code in (CODE, OTHER_CODE):
        body = api.get(f"/v1/barcode/{code}").json()
        assert (body["slug"], body["source"], body["barcode"], body["cached"]) == ("silpo:s1", "silpo", code, True)
        assert body["per100g"]["kcal"] == 41
    assert gemini.calls == []


def test_a_stored_shop_product_goes_before_open_food_facts(api, upstreams, seen_in_search):
    upstreams.on("openfoodfacts", off_product("Kefir", None, 45, 3, 1.5, 4.7))

    assert api.get(f"/v1/barcode/{CODE}").json()["source"] == "silpo"


def test_zakaz_goes_before_a_stored_product(api, upstreams, seen_in_search):
    upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(CODE, "Кефір", 42, 3, 1, 4.8)})

    assert api.get(f"/v1/barcode/{CODE}").json()["source"] == "zakaz"


def test_a_picked_silpo_product_has_its_code(api, upstreams, db):
    upstreams.on("/products/s1", KEFIR)

    assert api.get("/v1/product?slug=silpo:s1").json()["barcode"] == CODE
    assert db.products["silpo:s1"]["barcodes"] == [CODE, OTHER_CODE]


def test_a_picked_silpo_product_without_numbers_is_looked_up_by_its_code(api, upstreams, gemini):
    upstreams.on("/products/s1", {**KEFIR, "attributeGroups": []})
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(CODE, "Кефір", 42, 3, 1, 4.8)})
    from_zakaz = api.get("/v1/product?slug=silpo:s1").json()

    upstreams.on("openfoodfacts", 503)
    upstreams.on("stores-api.zakaz.ua", 503)
    main.lookup.db.products.clear()
    unknown = api.get("/v1/product?slug=silpo:s1")

    assert from_zakaz["per100g"]["kcal"] == 42
    assert (unknown.status_code, unknown.json()["name"], unknown.json()["partial"]) == (404, "Кефір 1%", True)
    assert gemini.calls == ["Премія Кефір 1%"]


def test_the_same_code_is_the_same_product_in_search(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", {"results": [zakaz_product(CODE, "Напій кисломолочний", 41, 3, 1, 4.7)]})
    upstreams.on("search=", {"items": [silpo_product("s1", "Кефір 1%")]})
    upstreams.on("/products/s1", KEFIR)

    assert [i["slug"] for i in api.get("/v1/search", params={"q": "кефір"}).json()["items"]] == [f"zakaz:{CODE}"]


def test_saving_what_was_seen_does_not_delay_the_answer(upstreams, db, monkeypatch):
    upstreams.on("stores-api.zakaz.ua", {"results": []})
    upstreams.on("search=", {"items": [silpo_product("s1", "Кефір 1%")]})
    upstreams.on("/products/s1", KEFIR)
    events = []

    async def upsert(**row):
        events.append(f"saved {row['slug']}")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        events.append(message["type"])

    monkeypatch.setattr(db, "upsert_product", upsert)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": "/v1/search", "raw_path": b"/v1/search", "root_path": "", "query_string": b"q=kefir",
             "headers": [(b"x-admin-token", ADMIN["X-Admin-Token"].encode())], "client": ("test", 1), "server": ("test", 80)}
    asyncio.run(main.app(scope, receive, send))

    assert events == ["http.response.start", "http.response.body", "saved silpo:s1"]
