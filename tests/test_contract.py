"""Which apps are served, and what a lookup says about the pack and the serving."""
import uuid

import pytest

from accounts import finish_restore
from conftest import APP, silpo_product, zakaz_product
from test_answers import food, recipe
from test_new_app import JPEG, WEIGHT

JUICE = zakaz_product("04820000000017", "Сік 0,5л", 45, 0.5, 0, 10.8, volume=500)
RICE = zakaz_product("04820000000024", "Рис 1кг", 344, 7, 0.6, 78, weight=1000)
LOOSE = zakaz_product("novus02860414000000", "Кекс Столичний", 488, 6.5, 28, 52.5, unit="kg", weight=1000)
KEFIR = silpo_product("s1", "Кефір 1%", 41, 3, 1, 4.7, displayRatio="0,9л", barcodes=["3017620422003"])
RYAZHANKA = silpo_product("s2", "Ряжанка", 54, 2.9, 2.5, 4.9, displayRatio="", barcodes=["0250123456789"])

FIELDS = {"found", "source", "barcode", "slug", "name", "brand", "isLiquid", "defaultServingG", "servingName",
          "imageURL", "per100g", "packageG"}


@pytest.mark.parametrize("contract", [{}, {"X-Caloriest-Contract": "1"}, {"X-Caloriest-Contract": "2"}, {"X-Caloriest-Contract": "latest"}],
                         ids=lambda header: header.get("X-Caloriest-Contract", "none"))
def test_an_older_app_is_told_to_update_and_nothing_it_sends_is_applied(running, upstreams, gemini, contract):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        photo = (await anna.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]
        product = food()
        soup = recipe(product["id"])
        await anna.change(inserts={"foods": [product], "recipes": [soup]})
        invite = (await anna.ask("POST", "/v1/recipe-invite", 200, json={"recipeIds": [soup["id"]]}))["token"]
        copy = await anna.ask("GET", "/v1/data", 200)
        change = {"id": str(uuid.uuid4()), "epoch": anna.epoch, "baseRevision": copy["revision"], "inserts": WEIGHT}

        async def kept():
            rows = [await pool.fetch(f"SELECT * FROM {table} ORDER BY 1") for table in ("users", "sessions", "recipe_images", "recipe_invites")]
            return rows, await anna.ask("GET", "/v1/data", 200, headers=APP)

        before = await kept()
        anna.headers = {**contract, "Authorization": f"Bearer {anna.token}"}
        for method, path, body in (
            ("POST", "/v1/session", {"json": {**anna.sheet(), "localUser": None}}),
            ("POST", "/v1/session", {"json": {**anna.sheet("boris"), "localUser": None}}),
            ("POST", "/v1/session/confirm", {"json": anna.sheet()}),
            ("GET", "/v1/data", {}),
            ("POST", "/v1/changes", {"json": change}),
            ("POST", "/v1/data", {"json": {"epoch": anna.epoch, "lineage": {anna.epoch: 9}, "data": copy["data"]}}),
            ("POST", "/v1/recipe-invite", {"json": {"recipeIds": [soup["id"]]}}),
            ("GET", f"/v1/recipe-invite/{invite}", {}),
            ("POST", f"/v1/recipe-invite/{invite}/accept", {}),
            ("POST", "/v1/recipe-image", {"content": JPEG}),
            ("DELETE", f"/v1/recipe-image/{photo}", {}),
            ("GET", "/v1/search?q=x", {}),
            ("GET", "/v1/product?slug=zakaz:1", {}),
            ("GET", "/v1/barcode/4820000000017", {}),
            ("GET", "/v1/ai?q=x", {}),
            ("DELETE", "/v1/session", {}),
            ("DELETE", "/v1/account", {}),
        ):
            assert await anna.ask(method, path, 426, **body) == {"code": "app_too_old", "oldest": 3}
        assert await kept() == before
        assert (upstreams.requests, gemini.calls) == ([], [])
    running(scenario)


@pytest.mark.parametrize("contract", ["3", "4"])
def test_an_app_that_still_has_emoji(running, contract):
    async def scenario(phone, pool):
        older, reader = phone(), phone("boris")
        for person in (older, reader):
            person.headers |= {"X-Caloriest-Contract": contract}
            await person.sign_in()
        bread = {**food("Bread"), "emoji": "🍞"}
        toast = {**recipe(bread["id"]), "emoji": "🥪"}
        shown = {"foods": [{**bread, "emoji": None}], "recipes": [{**toast, "emoji": None}]}

        async def has(expected, **more):
            data = (await older.ask("GET", "/v1/data", 200, **more))["data"]
            assert {table: data[table] for table in expected} == expected

        await older.change(inserts={"foods": [bread], "recipes": [toast]})
        await has(shown)
        await older.change(base=1, updates={"foods": [{"id": bread["id"], "emoji": "🥖"}],
                                            "recipes": [{"id": toast["id"], "emoji": "🍕", "name": "Toast"}]})
        shown["recipes"][0]["name"] = "Toast"
        await has(shown)
        food_now, recipe_now = ({name: value for name, value in rows[0].items() if name != "emoji"} for rows in shown.values())
        await has({"foods": [food_now], "recipes": [recipe_now]}, headers=APP)

        invite = (await older.ask("POST", "/v1/recipe-invite", 200, json={"recipeIds": [toast["id"]]}))["token"]
        offer, = (await reader.ask("GET", f"/v1/recipe-invite/{invite}", 200))["recipes"]
        await reader.ask("POST", f"/v1/recipe-invite/{invite}/accept", 200)
        received = (await reader.ask("GET", "/v1/data", 200))["data"]
        for recipes, foods in (([offer["recipe"]], offer["foods"]), (received["recipes"], received["foods"])):
            assert [(row["name"], row["emoji"]) for row in (*recipes, *foods)] == [("Toast", None), ("Bread", None)]

        copy = await older.ask("GET", "/v1/data", 200)
        async with pool.acquire() as conn:
            await finish_restore(conn)
        old = older.epoch
        await older.sign_in()
        mine = {**copy["data"], "foods": [{**bread, "name": "Rye"}], "recipes": [{**toast, "name": "Rye toast"}]}
        given = await older.ask("POST", "/v1/data", 200, json={"epoch": older.epoch, "lineage": {old: 9}, "data": mine})
        assert [(row["name"], row["emoji"]) for table in ("foods", "recipes") for row in given["data"][table]] == [
            ("Rye", None), ("Rye toast", None)]
    running(scenario)


def test_an_app_that_has_no_emoji_may_not_send_one(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        bread = food("Bread")
        await anna.change(inserts={"foods": [bread]})
        for table, parts in (("foods", {"inserts": {"foods": [{**food(), "emoji": None}]}}),
                             ("recipes", {"inserts": {"recipes": [{**recipe(bread["id"]), "emoji": None}]}}),
                             ("foods", {"updates": {"foods": [{"id": bread["id"], "emoji": "🍞"}]}})):
            assert await anna.change(422, base=1, **parts) == {"code": "refused", "reason": f"{table}_fields"}
        assert (await anna.ask("GET", "/v1/data", 200))["data"]["foods"] == [bread]
    running(scenario)


class TestSizes:
    @pytest.fixture(autouse=True)
    def shops(self, upstreams):
        upstreams.on("openfoodfacts", {"status": 0})
        upstreams.on("stores-api.zakaz.ua", 404)
        upstreams.on("/products/search/", {"results": [JUICE, RICE, LOOSE]})
        for product in (JUICE, RICE, LOOSE):
            upstreams.on(f"/products/{product['ean']}/", {"product": product})
        upstreams.on("search=", {"items": [silpo_product("s1", "Кефір"), silpo_product("s2", "Ряжанка")]})
        upstreams.on("/products/s1", KEFIR)
        upstreams.on("/products/s2", RYAZHANKA)

    def test_a_search_has_the_packs_but_no_servings(self, api):
        items = api.get("/v1/search", params={"q": "x"}).json()["items"]

        assert [i["barcode"] for i in items] == ["04820000000017", "04820000000024", None, "03017620422003", None]
        assert [i["packageG"] for i in items] == [500, 1000, None, 900, None]
        assert [i["defaultServingG"] for i in items] == [None] * 5

    @pytest.mark.parametrize("path, package", [
        ("/v1/barcode/4820000000017", 500),
        ("/v1/product?slug=zakaz:04820000000024", 1000),
        ("/v1/product?slug=zakaz:novus02860414000000", None),
        ("/v1/product?slug=silpo:s1", 900),
    ])
    def test_a_product_has_its_pack_but_no_serving(self, api, db, path, package):
        body = api.get(path).json()

        assert (body["packageG"], body["defaultServingG"], set(body)) == (package, None, FIELDS)
        assert db.products[body["slug"]]["package_g"] == package

    def test_a_stored_product_has_them_too(self, api, upstreams, db):
        api.get("/v1/barcode/4820000000017")
        db.products["zakaz:04820000000017"]["default_serving_g"] = 500
        upstreams.on("stores-api.zakaz.ua", 503)

        body = api.get("/v1/barcode/4820000000017").json()

        assert (body["packageG"], body["defaultServingG"]) == (500, None)

    def test_a_serving_of_gemini_is_a_real_one(self, api, gemini):
        gemini.answers["снікерс"] = {"found": True, "product_name": "Snickers", "calories": 485, "protein": 8.6, "fat": 22.8,
                                     "carbs": 60.5, "serving_g": 50, "serving_name": "1 батончик"}

        body = api.get("/v1/ai", params={"q": "снікерс"}).json()

        assert (body["defaultServingG"], body["servingName"], body["packageG"]) == (50, "1 батончик", None)
        assert set(body) == FIELDS

    def test_a_known_product_with_numbers_of_gemini_keeps_the_pack(self, api, upstreams, gemini):
        upstreams.on("/products/04820188110133/", {"product": zakaz_product("04820188110133", "Мохіто 0,5л", volume=500)})
        gemini.answers["Мохіто"] = {"found": True, "calories": 24, "protein": 0, "fat": 0, "carbs": 6, "serving_g": 250}

        body = api.get("/v1/barcode/4820188110133").json()

        assert (body["source"], body["packageG"], body["defaultServingG"]) == ("gemini", 500, 250)
