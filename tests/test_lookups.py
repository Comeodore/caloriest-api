import asyncio
import gc
import logging
import time

import pytest

from conftest import off_product, silpo_product, zakaz_product

MILK = zakaz_product("04820000000017", "Молоко 2,5% 900 г", 52, 2.9, 2.5, 4.7, brand="Ферма")


def test_search_merges_both_shops(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", {"results": [MILK]})
    upstreams.on("/products/s1", silpo_product("s1", "Кефір", 41, 3, 1, 4.7))
    upstreams.on("search=", {"items": [silpo_product("s1", "Кефір")]})

    body = api.get("/v1/search", params={"q": "молоко"}).json()

    assert [i["slug"] for i in body["items"]] == ["zakaz:04820000000017", "silpo:s1"]
    assert body["items"][0]["name"] == "Молоко 2,5%"
    assert body["items"][0]["kcal100"] == 52


def test_barcode_found_in_a_shop_is_stored(api, upstreams, db, gemini):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("/products/04820000000017/", {"product": MILK})

    response = api.get("/v1/barcode/4820000000017")

    assert response.status_code == 200
    assert response.json()["source"] == "zakaz"
    assert response.json()["per100g"] == {"kcal": 52.0, "protein": 2.9, "fat": 2.5, "carbs": 4.7}
    assert db.products["zakaz:04820000000017"]["barcode"] == "04820000000017"
    assert gemini.calls == []


def test_barcode_falls_back_to_open_food_facts(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", off_product("Nutella", "Ferrero", 539, 6.3, 30.9, 57.5))

    body = api.get("/v1/barcode/3017620422003").json()

    assert (body["source"], body["name"], body["barcode"]) == ("off", "Nutella", "03017620422003")


def test_barcode_asks_gemini_last(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", {"status": 0})
    gemini.answers["04820000000024"] = {
        "found": True, "product_name": "Вафля", "calories": 500, "protein": 5, "fat": 25, "carbs": 63.75,
    }

    body = api.get("/v1/barcode/4820000000024").json()

    assert (body["source"], body["name"]) == ("gemini", "Вафля")
    assert gemini.calls == ["04820000000024"]


def test_unknown_barcode_is_not_found(api, upstreams):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", {"status": 0})

    response = api.get("/v1/barcode/4820000000031")

    assert response.status_code == 404
    assert response.json()["found"] is False


def test_lookups_need_a_token(api):
    for path in ("/v1/search?q=x", "/v1/product?slug=zakaz:1", "/v1/barcode/1", "/v1/ai?q=x"):
        assert api.get(path, headers={}).status_code == 401


def test_ai_answer_is_stored_and_reused(api, gemini):
    gemini.answers["борщ"] = {
        "found": True, "product_name": "Борщ", "calories": 50, "protein": 2, "fat": 2, "carbs": 6,
    }

    first = api.get("/v1/ai", params={"q": "борщ"}).json()
    second = api.get("/v1/ai", params={"q": "Борщ"}).json()

    assert (first["cached"], second["cached"]) == (False, True)
    assert first["per100g"] == second["per100g"]
    assert gemini.calls == ["борщ"]


# 5 * 4 + 4 * 9 + 31 * 4 = 180 kcal. The emoji beside the numbers is what an older prompt asked for: nobody reads it now.
DUMPLINGS = {"found": True, "product_name": "Вареники з картоплею", "brand": "Смакота", "calories": 180, "protein": 5,
             "fat": 4, "carbs": 31, "emoji": "🍕"}
ABOUT_DUMPLINGS = "Product: Вареники з картоплею\nBrand: Смакота"


def test_what_gemini_found_has_the_emoji_that_the_picker_chooses(api, db, gemini):
    gemini.answers["вареники смакота"] = DUMPLINGS
    gemini.picks[ABOUT_DUMPLINGS] = "🥟"

    first, second = (api.get("/v1/ai", params={"q": "вареники смакота"}).json() for _ in range(2))

    assert (first["found"], first["emoji"], second["emoji"]) == (True, "🥟", "🥟")
    assert (first["name"], first["brand"], db.products[first["slug"]]["emoji"]) == ("Вареники з картоплею", "Смакота", "🥟")
    assert (gemini.calls, gemini.questions) == (["вареники смакота"], [ABOUT_DUMPLINGS])  # both asked once


@pytest.mark.parametrize("pick", [None, "🐚", RuntimeError("500 INTERNAL"), RuntimeError("429 RESOURCE_EXHAUSTED"), {"what": "dumplings"}],
                         ids=["none fits", "not of the list", "an error", "no quota", "out of form"])
def test_what_gemini_found_is_answered_without_an_emoji_when_the_picker_has_none(api, db, gemini, pick):
    gemini.answers["вареники смакота"] = DUMPLINGS
    gemini.picks[ABOUT_DUMPLINGS] = pick

    response = api.get("/v1/ai", params={"q": "вареники смакота"})

    body = response.json()
    assert (response.status_code, body["found"], body["emoji"]) == (200, True, None)
    assert body["per100g"] == {"kcal": 180, "protein": 5, "fat": 4, "carbs": 31}
    assert (body["name"], body["brand"], db.products[body["slug"]]["emoji"]) == ("Вареники з картоплею", "Смакота", None)
    assert gemini.questions == [ABOUT_DUMPLINGS]
    # Only "none fits" is an answer, and kept. Of a failure nothing is kept, so the question is asked again.
    assert [kept["emoji"] for kept in db.emoji_picks.values()] == ([None] if pick is None else [])


def test_a_slow_picker_holds_a_lookup_back_no_longer_than_its_limit(api, upstreams, gemini, limits):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", {"status": 0})
    limits(emoji=0.05)
    waffle = {"found": True, "product_name": "Вафля", "calories": 500, "protein": 5, "fat": 25, "carbs": 63.75}
    gemini.answers.update({"вареники смакота": DUMPLINGS, "04820000000024": waffle})
    gemini.picks.update({ABOUT_DUMPLINGS: "🥟", "Product: Вафля": "🧇"})
    gemini.pick_delay = 5

    started = time.monotonic()
    by_name = api.get("/v1/ai", params={"q": "вареники смакота"}).json()
    by_code = api.get("/v1/barcode/4820000000024").json()
    took = time.monotonic() - started

    assert (by_name["found"], by_name["emoji"], by_name["per100g"]["kcal"]) == (True, None, 180)
    assert (by_code["found"], by_code["emoji"], by_code["per100g"]["kcal"]) == (True, None, 500)
    assert took < 2  # two lookups, each far below the five seconds of the picker


def test_an_answer_of_the_picker_that_comes_after_the_limit_is_still_kept(api, db, gemini, limits):
    limits(emoji=0.05)
    gemini.answers["вареники смакота"] = DUMPLINGS
    gemini.picks[ABOUT_DUMPLINGS] = "🥟"
    gemini.pick_delay = 0.3

    async def scenario(client):
        body = (await client.get("/v1/ai", params={"q": "вареники смакота"})).json()
        kept_by_then = dict(db.emoji_picks)
        async with asyncio.timeout(10):
            while not db.emoji_picks:
                await asyncio.sleep(0.01)
        return body, kept_by_then

    body, kept_by_then = api.run(scenario)

    assert (body["found"], body["emoji"], kept_by_then) == (True, None, {})  # the lookup did not wait for it
    assert [kept["emoji"] for kept in db.emoji_picks.values()] == ["🥟"]
    assert gemini.questions == [ABOUT_DUMPLINGS]


@pytest.mark.parametrize("pick_delay", [0, 0.3], ids=["in time", "after the limit"])
def test_a_failure_of_the_picker_is_one_line_of_the_log_that_names_nothing(api, db, gemini, limits, caplog, pick_delay):
    limits(emoji=0.05)
    gemini.answers["вареники смакота"] = DUMPLINGS
    gemini.picks[ABOUT_DUMPLINGS] = RuntimeError("500 INTERNAL: no answer about Вареники з картоплею of Смакота")
    gemini.pick_delay = pick_delay

    async def scenario(client):
        body = (await client.get("/v1/ai", params={"q": "вареники смакота"})).json()
        await asyncio.sleep(2 * pick_delay)
        gc.collect()  # a failure that nobody read would be reported now
        return body

    body = api.run(scenario)

    assert (body["found"], body["emoji"], db.emoji_picks) == (True, None, {})
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert warnings == ["⚠️ emoji error: RuntimeError"]


def test_a_scan_that_ends_at_gemini_has_the_emoji_of_the_picker(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("openfoodfacts", {"status": 0})
    gemini.answers["04820000000024"] = {
        "found": True, "product_name": "Вафля", "calories": 500, "protein": 5, "fat": 25, "carbs": 63.75, "emoji": "🍕",
    }
    gemini.picks["Product: Вафля"] = "🧇"

    body = api.get("/v1/barcode/4820000000024").json()

    assert (body["source"], body["name"], body["emoji"], gemini.questions) == ("gemini", "Вафля", "🧇", ["Product: Вафля"])
