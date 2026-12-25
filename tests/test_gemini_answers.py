import asyncio
from datetime import timedelta

import pytest

from app import main
from conftest import silpo_product, zakaz_product

CODE = "04820000000017"
MILK = zakaz_product(CODE, "Молоко", 52, 2.9, 2.5, 4.7, brand="Ферма")


def answer(name, kcal=100, protein=0, fat=0, carbs=25, **extra):
    return {"found": True, "product_name": name, "calories": kcal, "protein": protein, "fat": fat, "carbs": carbs, **extra}


@pytest.fixture
def nobody_else_knows(upstreams):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", {"status": 0})


def ask(api, q, **params):
    return api.get("/v1/ai", params={"q": q, **params})


class TestMemory:
    def test_a_miss_is_remembered_for_a_day(self, api, db, gemini):
        first, second = ask(api, "щось"), ask(api, " Щось ")
        assert first.status_code == second.status_code == 404
        assert first.json() == {"found": False, "query": "щось", "reason": "no_macros"}
        assert len(gemini.calls) == 1

        db.aliases["щось"]["created_at"] -= timedelta(days=main.settings.gemini_neg_cache_days, minutes=1)
        gemini.answers["щось"] = answer("Щось")
        assert ask(api, "щось").json()["found"] is True

    @pytest.mark.parametrize("error, status", [("503 UNAVAILABLE", 502), ("429 RESOURCE_EXHAUSTED", 429)])
    def test_an_error_is_not_remembered(self, api, db, gemini, error, status):
        gemini.answers["борщ"] = RuntimeError(error)

        assert ask(api, "борщ").status_code == status
        assert db.aliases == {}

    def test_refresh_asks_again_and_replaces_the_answer(self, api, gemini):
        gemini.answers["сирники"] = answer("Сирники", 100)
        ask(api, "сирники")
        gemini.answers["сирники"] = answer("Сирники", 220, 16, 10, 16)

        refreshed = ask(api, "сирники", refresh="true").json()
        later = ask(api, "сирники").json()

        assert (refreshed["cached"], refreshed["per100g"]["kcal"]) == (False, 220)
        assert (later["cached"], later["per100g"]["kcal"]) == (True, 220)
        assert len(gemini.calls) == 2

    def test_a_failed_refresh_keeps_the_answer(self, api, gemini):
        gemini.answers["сирники"] = answer("Сирники")
        ask(api, "сирники")
        gemini.answers["сирники"] = RuntimeError("503 UNAVAILABLE")

        assert ask(api, "сирники", refresh="true").status_code == 502
        assert ask(api, "сирники").json()["cached"] is True


    def test_a_stored_answer_that_cannot_be_true_is_asked_again(self, api, db, gemini):
        gemini.answers["сушки"] = answer("Сушки", 380, 11, 2, 77)
        ask(api, "сушки")
        db.products[db.aliases["сушки"]["slug"]].update(kcal=421, protein=11, fat=13, carbs=79)

        assert ask(api, "сушки").json()["per100g"]["kcal"] == 380
        assert ask(api, "сушки").json()["cached"] is True
        assert len(gemini.calls) == 2

    def test_a_stored_drink_is_kept_when_its_name_does_not_tell_the_alcohol(self, api, db, gemini):
        gemini.answers["stella"] = answer("Пиво Stella", 43, 0.3, 0, 3.2, is_liquid=True)
        ask(api, "stella")
        db.products[db.aliases["stella"]["slug"]].update(name="Stella Artois")

        assert ask(api, "stella").json()["cached"] is True
        assert len(gemini.calls) == 1


class TestOneCall:
    def test_equal_questions_in_flight_share_it(self, api, gemini):
        gemini.answers["борщ"] = gemini.answers["Борщ"] = answer("Борщ")
        gemini.delay = 0.05

        async def scenario(client):
            questions = ("борщ", "Борщ", " борщ ")
            return await asyncio.gather(*(client.get("/v1/ai", params={"q": q}) for q in questions))

        answers = api.run(scenario)

        assert [a.json()["per100g"]["kcal"] for a in answers] == [100, 100, 100]
        assert len(gemini.calls) == 1

    def test_an_answer_after_the_limit_is_saved(self, api, gemini, limits):
        limits(ai=0.05)
        gemini.answers["борщ"] = answer("Борщ")
        gemini.delay = 0.15

        async def scenario(client):
            first = await client.get("/v1/ai", params={"q": "борщ"})
            await asyncio.sleep(0.2)
            return first, await client.get("/v1/ai", params={"q": "борщ"})

        first, second = api.run(scenario)

        assert first.status_code == 504
        assert (second.status_code, second.json()["cached"]) == (200, True)
        assert len(gemini.calls) == 1

    def test_a_scan_after_the_limit_finds_the_answer(self, api, nobody_else_knows, gemini, limits):
        limits(barcode=0.05)
        gemini.answers[CODE] = answer("Вафля")
        gemini.delay = 0.15

        async def scenario(client):
            first = await client.get(f"/v1/barcode/{CODE}")
            await asyncio.sleep(0.2)
            return first, await client.get(f"/v1/barcode/{CODE}")

        first, second = api.run(scenario)

        assert (first.status_code, first.json()["partial"]) == (404, True)
        assert (second.status_code, second.json()["name"]) == (200, "Вафля")
        assert len(gemini.calls) == 1

    def test_an_answer_is_saved_when_the_client_has_left(self, api, db, gemini):
        gemini.answers["борщ"] = answer("Борщ")
        gemini.delay = 0.1

        async def scenario(client):
            request = asyncio.create_task(client.get("/v1/ai", params={"q": "борщ"}))
            await asyncio.sleep(0.05)
            request.cancel()
            await asyncio.sleep(0.1)

        api.run(scenario)

        assert db.aliases["борщ"]["found"] is True

    def test_a_failure_does_not_block_the_next_question(self, api, gemini):
        gemini.answers["борщ"] = RuntimeError("boom")

        async def scenario(client):
            await client.get("/v1/ai", params={"q": "борщ"})
            gemini.answers["борщ"] = answer("Борщ")
            return await client.get("/v1/ai", params={"q": "борщ"})

        assert api.run(scenario).status_code == 200


class TestSaving:
    def test_an_answer_without_a_name_takes_the_question(self, api, gemini):
        gemini.answers["foo"] = answer(None, 100)
        gemini.answers["bar"] = answer("", 200, carbs=50)

        foo, bar = ask(api, "foo").json(), ask(api, "bar").json()

        assert (foo["name"], bar["name"]) == ("foo", "bar")
        assert foo["slug"] != bar["slug"]
        assert ask(api, "foo").json()["per100g"]["kcal"] == 100

    def test_a_barcode_without_a_name_is_refused(self, api, nobody_else_knows, db, gemini):
        gemini.answers[CODE] = answer(None)

        assert api.get(f"/v1/barcode/{CODE}").status_code == 404
        assert db.products == {}

    def test_an_old_answer_without_a_name_is_asked_again(self, api, db, gemini):
        db.products["gemini-unknown"] = {**dict.fromkeys(db.FIELDS), "slug": "gemini-unknown", "source": "gemini",
                                         "kcal": 200, "protein": 0, "fat": 0, "carbs": 50}
        asyncio.run(db.set_query_alias("foo", "gemini-unknown", True))
        gemini.answers["foo"] = answer("Foo", 100)

        assert ask(api, "foo").json()["per100g"]["kcal"] == 100

    def test_an_omitted_macro_is_read_the_same_by_name_and_by_scan(self, api, nobody_else_knows, gemini):
        gemini.answers["олія"] = gemini.answers[CODE] = answer("Олія", 899, None, 99.9, 0)

        by_name, by_scan = ask(api, "олія").json(), api.get(f"/v1/barcode/{CODE}").json()

        assert by_name["per100g"] == by_scan["per100g"] == {"kcal": 899, "protein": 0, "fat": 99.9, "carbs": 0}

    def test_an_incomplete_answer_is_no_answer(self, api, nobody_else_knows, db, gemini):
        gemini.answers["печиво"] = gemini.answers[CODE] = answer("Печиво", 450, 7, None, None)

        assert ask(api, "печиво").status_code == 404
        assert api.get(f"/v1/barcode/{CODE}").status_code == 404
        assert db.products == {}


class Hanging:
    """A database that neither answers nor refuses."""

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            await asyncio.sleep(30)

        return call


@pytest.fixture(params=["down", "hanging"])
def no_database(request, db, limits, monkeypatch):
    if request.param == "down":
        db.down = True
    else:
        limits(database=0.05, emoji=0.05)
        for owner in (main.lookup, main.picker):
            monkeypatch.setattr(owner, "db", Hanging())


class TestWithoutTheDatabase:
    def test_what_a_source_found_is_returned(self, api, upstreams, gemini, no_database):
        upstreams.on("openfoodfacts", {"status": 0})
        upstreams.on("stores-api.zakaz.ua", {"product": MILK, "results": [MILK]})
        upstreams.on("search=", {"items": []})
        upstreams.on("/products/s1", silpo_product("s1", "Кефір", 41, 3, 1, 4.7))
        gemini.answers["борщ"] = answer("Борщ")

        for path in (f"/v1/barcode/{CODE}", f"/v1/product?slug=zakaz:{CODE}", "/v1/product?slug=silpo:s1", "/v1/ai?q=борщ",
                     "/v1/search?q=молоко"):
            assert api.get(path).status_code == 200, path

    def test_what_gemini_found_for_a_scan_is_returned(self, api, nobody_else_knows, gemini, no_database):
        gemini.answers[CODE] = answer("Вафля")

        body = api.get(f"/v1/barcode/{CODE}").json()

        assert (body["name"], body["slug"], body["barcode"]) == ("Вафля", "gemini-вафля", CODE)

    def test_a_miss_stays_a_miss(self, api, nobody_else_knows, upstreams, no_database):
        upstreams.on("/products/s1", 503)

        assert api.get(f"/v1/barcode/{CODE}").status_code == 404
        assert api.get("/v1/ai?q=щось").status_code == 404
        assert api.get("/v1/product?slug=silpo:s1").status_code == 503
