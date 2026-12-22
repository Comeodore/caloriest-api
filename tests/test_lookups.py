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
        "found": True, "product_name": "Борщ", "calories": 50, "protein": 2, "fat": 2, "carbs": 6, "emoji": "🍲",
    }

    first = api.get("/v1/ai", params={"q": "борщ"}).json()
    second = api.get("/v1/ai", params={"q": "Борщ"}).json()

    assert (first["cached"], second["cached"]) == (False, True)
    assert first["per100g"] == second["per100g"]
    assert gemini.calls == ["борщ"]
