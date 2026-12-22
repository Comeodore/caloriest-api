"""A source that does not answer is not a source that knows nothing."""
import asyncio
import time

import httpx
import pytest

from app import main
from app.gemini import GeminiClient
from conftest import off_product, silpo_product, zakaz_product

MILK = zakaz_product("04820000000017", "Молоко", 52, 2.9, 2.5, 4.7, brand="Ферма")
MILK_ROW = {"slug": "zakaz:04820000000017", "name": "Молоко", "brand": "Ферма", "kcal": 52, "protein": 2.9, "fat": 2.5,
            "carbs": 4.7, "barcode": "04820000000017", "source": "zakaz"}
NUTELLA = off_product("Nutella", "Ferrero", 539, 6.3, 30.9, 57.5)
WAFER = {"found": True, "product_name": "Вафля", "calories": 500, "protein": 5, "fat": 25, "carbs": 63.75}



def web_page(request):
    return httpx.Response(200, text="<html>come back later</html>")


def odd_json(request):
    return httpx.Response(200, json=["odd"])


FAILURES = [500, 503, 403, 429, httpx.ConnectTimeout("slow"), httpx.ConnectError("refused"), web_page, odd_json]


@pytest.fixture
def timed():
    """Runs a call and returns its result with the seconds it took."""

    def run(call):
        started = time.monotonic()
        result = call()
        return result, time.monotonic() - started

    return run


REQUESTS = {
    "zakaz search": lambda: main.zakaz.search("молоко"),
    "zakaz barcode": lambda: main.zakaz.barcode("04820000000017"),
    "silpo search": lambda: main.silpo.search("молоко"),
    "silpo detail": lambda: main.silpo.detail("s1"),
    "off barcode": lambda: main.off.barcode("04820000000017"),
}


@pytest.mark.parametrize("request_name", REQUESTS)
@pytest.mark.parametrize("failure", FAILURES, ids=str)
def test_a_client_says_when_its_source_is_down(upstreams, request_name, failure):
    from app.sources import SourceUnavailable

    upstreams.on("", failure)
    with pytest.raises(SourceUnavailable):
        asyncio.run(REQUESTS[request_name]())


@pytest.mark.parametrize("request_name", REQUESTS)
def test_a_client_gives_up_after_its_time_limit(upstreams, limits, timed, request_name):
    from app.sources import SourceUnavailable

    limits(source=0.05)
    upstreams.on("", {}, delay=2)

    def call():
        with pytest.raises(SourceUnavailable):
            asyncio.run(REQUESTS[request_name]())

    assert timed(call)[1] < 1


@pytest.mark.parametrize("request_name", REQUESTS)
def test_a_client_takes_404_for_not_found(upstreams, request_name):
    upstreams.on("", 404)
    assert not asyncio.run(REQUESTS[request_name]())


class TestSearch:
    def test_no_mark_when_every_source_answered(self, api, upstreams):
        upstreams.on("stores-api.zakaz.ua", {"results": []})
        upstreams.on("search=", {"items": []})

        response = api.get("/v1/search", params={"q": "молоко"})

        assert (response.status_code, response.json()) == (200, {"query": "молоко", "page": 0, "count": 0, "items": []})

    @pytest.mark.parametrize("failure", [500, httpx.ReadTimeout("slow")])
    def test_one_source_down(self, api, upstreams, failure):
        upstreams.on("stores-api.zakaz.ua", {"results": [MILK]})
        upstreams.on("search=", failure)
        zakaz_only = api.get("/v1/search", params={"q": "молоко"})

        upstreams.on("stores-api.zakaz.ua", failure)
        upstreams.on("search=", {"items": [silpo_product("s1", "Кефір")]})
        upstreams.on("/products/s1", silpo_product("s1", "Кефір", 41, 3, 1, 4.7))
        silpo_only = api.get("/v1/search", params={"q": "молоко"})

        assert [i["slug"] for i in zakaz_only.json()["items"]] == ["zakaz:04820000000017"]
        assert [i["slug"] for i in silpo_only.json()["items"]] == ["silpo:s1"]
        assert zakaz_only.json()["partial"] is silpo_only.json()["partial"] is True

    def test_every_source_down(self, api, upstreams):
        upstreams.on("", 503)

        response = api.get("/v1/search", params={"q": "молоко"})

        assert (response.status_code, response.json()) == (503, {"error": "sources_unavailable"})

    def test_a_later_page_needs_zakaz(self, api, upstreams):
        upstreams.on("stores-api.zakaz.ua", 503)

        assert api.get("/v1/search", params={"q": "молоко", "page": 1}).status_code == 503

    def test_silpo_without_any_detail_has_not_answered(self, api, upstreams):
        upstreams.on("stores-api.zakaz.ua", 503)
        upstreams.on("search=", {"items": [silpo_product("s1", "Кефір")]})
        upstreams.on("/products/s1", 503)

        assert api.get("/v1/search", params={"q": "кефір"}).status_code == 503

    def test_a_hanging_source_is_not_waited_for(self, api, upstreams, limits, timed):
        limits(source=0.1)
        upstreams.on("stores-api.zakaz.ua", {"results": [MILK]})
        upstreams.on("search=", {"items": []}, delay=2)

        response, took = timed(lambda: api.get("/v1/search", params={"q": "молоко"}))

        assert [i["slug"] for i in response.json()["items"]] == ["zakaz:04820000000017"]
        assert response.json()["partial"] is True
        assert took < 1

    def test_the_details_that_came_in_time_are_kept(self, api, upstreams, limits, timed):
        limits(source=5, search=0.3)
        upstreams.on("stores-api.zakaz.ua", {"results": [MILK]})
        upstreams.on("search=", {"items": [silpo_product(pid, pid) for pid in ("s1", "s2", "s3")]})
        upstreams.on("/products/s1", silpo_product("s1", "Кефір", 41, 3, 1, 4.7), delay=2)
        upstreams.on("/products/s2", silpo_product("s2", "Ряжанка", 54, 2.9, 2.5, 4.9))
        upstreams.on("/products/s3", 500)

        response, took = timed(lambda: api.get("/v1/search", params={"q": "молоко"}))

        assert [i["slug"] for i in response.json()["items"]] == ["zakaz:04820000000017", "silpo:s2"]
        assert response.json()["partial"] is True
        assert took < 1


class TestBarcode:
    def test_the_first_store_in_order_wins(self, api, upstreams):
        upstreams.on("openfoodfacts", {"status": 0})
        upstreams.on("stores-api.zakaz.ua", 404)
        upstreams.on("/stores/482010105/", {"product": zakaz_product("04820000000017", "Перший", 52, 2.9, 2.5, 4.7)}, delay=0.1)
        upstreams.on("/stores/48246401/", {"product": zakaz_product("04820000000017", "Другий", 52, 2.9, 2.5, 4.7)})
        upstreams.on("/stores/48215611/", 500)

        assert api.get("/v1/barcode/4820000000017").json()["name"] == "Перший"

    def test_later_stores_and_open_food_facts_are_not_waited_for(self, api, upstreams, timed):
        upstreams.on("openfoodfacts", NUTELLA, delay=2)
        upstreams.on("stores-api.zakaz.ua", 404, delay=2)
        upstreams.on("/stores/482010105/", {"product": MILK})

        response, took = timed(lambda: api.get("/v1/barcode/4820000000017"))

        assert response.json()["source"] == "zakaz"
        assert took < 1

    def test_stores_and_open_food_facts_are_asked_together(self, api, upstreams, timed):
        upstreams.on("stores-api.zakaz.ua", 404, delay=0.3)
        upstreams.on("openfoodfacts", NUTELLA, delay=0.3)

        response, took = timed(lambda: api.get("/v1/barcode/3017620422003"))

        assert response.json()["source"] == "off"
        assert took < 0.6

    def test_everything_down(self, api, upstreams, db, gemini):
        gemini.enabled = False
        upstreams.on("", 503)

        response = api.get("/v1/barcode/4820000000017")

        assert (response.status_code, response.json()) == (503, {"error": "sources_unavailable"})
        assert db.aliases == {}

    def test_everything_down_and_gemini_too(self, api, upstreams, db, gemini):
        gemini.answers["04820000000017"] = RuntimeError("503 UNAVAILABLE")
        upstreams.on("", 503)

        assert api.get("/v1/barcode/4820000000017").status_code == 503
        assert db.aliases == {}

    @pytest.mark.parametrize("down", ["/stores/48246401/", "openfoodfacts"])
    def test_not_found_is_not_firm_while_a_source_is_down(self, api, upstreams, db, gemini, down):
        upstreams.on("stores-api.zakaz.ua", 404)
        upstreams.on("openfoodfacts", {"status": 0})
        upstreams.on(down, 503)

        response = api.get("/v1/barcode/4820000000017")

        assert (response.status_code, response.json()) == (
            404, {"found": False, "barcode": "04820000000017", "partial": True})
        assert db.aliases == {}

    def test_a_firm_not_found_is_remembered(self, api, upstreams, db, gemini):
        upstreams.on("stores-api.zakaz.ua", 404)
        upstreams.on("openfoodfacts", {"status": 0})

        api.get("/v1/barcode/4820000000017")
        response = api.get("/v1/barcode/4820000000017")

        assert (response.status_code, response.json()) == (404, {"found": False, "barcode": "04820000000017"})
        assert gemini.calls == ["04820000000017"]

    def test_gemini_answers_when_the_others_are_down(self, api, upstreams, gemini):
        gemini.answers["04820000000017"] = WAFER
        upstreams.on("", 503)

        assert api.get("/v1/barcode/4820000000017").json()["name"] == "Вафля"

    def test_the_whole_lookup_has_a_time_limit(self, api, upstreams, db, gemini, limits, timed):
        limits(barcode=0.2)
        upstreams.on("stores-api.zakaz.ua", 404)
        upstreams.on("openfoodfacts", {"status": 0})
        gemini.delay = 2

        response, took = timed(lambda: api.get("/v1/barcode/4820000000017"))

        assert (response.status_code, response.json()["partial"]) == (404, True)
        assert db.aliases == {}
        assert took < 1


class TestStoredProduct:
    """The shop does not answer, but its product is in the database."""

    @pytest.fixture(autouse=True)
    def zakaz_is_down(self, upstreams):
        upstreams.on("openfoodfacts", {"status": 0})
        upstreams.on("stores-api.zakaz.ua", 503)

    def test_it_is_served_by_barcode_and_by_slug(self, api, db, gemini):
        db.products[MILK_ROW["slug"]] = dict(MILK_ROW)

        for path in ("/v1/barcode/4820000000017", "/v1/product?slug=zakaz:04820000000017"):
            response = api.get(path)
            assert (response.status_code, response.json()["cached"]) == (200, True)
            assert response.json()["slug"] == "zakaz:04820000000017"
            assert response.json()["per100g"] == {"kcal": 52, "protein": 2.9, "fat": 2.5, "carbs": 4.7}
        assert gemini.calls == []

    def test_a_silpo_product_is_served_by_slug(self, api, upstreams, db):
        upstreams.on("sf-ecom-api.silpo.ua", 503)
        db.products["silpo:s1"] = {**MILK_ROW, "slug": "silpo:s1", "barcode": None, "source": "silpo"}

        stored = api.get("/v1/product?slug=silpo:s1")
        unknown = api.get("/v1/product?slug=silpo:s2")

        assert (stored.status_code, stored.json()["cached"], stored.json()["slug"]) == (200, True, "silpo:s1")
        assert (unknown.status_code, unknown.json()) == (503, {"error": "sources_unavailable"})

    @pytest.mark.parametrize("change", [{"carbs": None}, {"source": "gemini"}, {"kcal": 20, "fat": 40}])
    def test_other_rows_are_not(self, api, db, change):
        db.products[MILK_ROW["slug"]] = {**MILK_ROW, **change}

        assert api.get("/v1/product?slug=zakaz:04820000000017").json() == {
            "found": False, "slug": "zakaz:04820000000017", "reason": "not_found", "partial": True}


def test_a_product_is_unavailable_when_no_source_answers(api, upstreams):
    upstreams.on("", 503)

    response = api.get("/v1/product?slug=zakaz:04820000000017")

    assert (response.status_code, response.json()) == (503, {"error": "sources_unavailable"})


@pytest.mark.parametrize("slug", ["zakaz:04820000000017", "silpo:s1"])
def test_a_product_has_a_time_limit(api, upstreams, limits, timed, slug):
    limits(product=0.2, source=5)
    upstreams.on("", {}, delay=2)
    upstreams.on("/products/s1", silpo_product("s1", "Кефір", barcodes=["4820000000017"]))

    response, took = timed(lambda: api.get(f"/v1/product?slug={slug}"))

    assert response.status_code == (503 if slug.startswith("zakaz") else 404)
    assert took < 1


def test_ai_has_a_time_limit(api, gemini, limits, timed):
    limits(ai=0.1)
    gemini.delay = 2

    response, took = timed(lambda: api.get("/v1/ai", params={"q": "борщ"}))

    assert (response.status_code, response.json()) == (504, {"error": "timeout"})
    assert took < 1


def test_the_gemini_client_has_a_request_timeout():
    client = GeminiClient("key", "model", timeout=30)

    assert client._client._api_client._http_options.timeout == 30_000
