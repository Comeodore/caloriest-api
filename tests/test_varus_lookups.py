"""VARUS in search, product and barcode: for the new app (contract 2) only."""
import time

import httpx
import pytest

from app import main
from conftest import ADMIN, off_product, silpo_product, varus_answer, varus_product, zakaz_product

NEW = {**ADMIN, "X-Caloriest-Contract": "2"}
INSTALLED = [ADMIN, {**ADMIN, "X-Caloriest-Contract": "1"}, {**ADMIN, "X-Caloriest-Contract": "latest"}]

CODE, OWN_CODE = "04823105816972", "02060698400009"
BAR = varus_product("2650473", "Батончик АВК Creamo 25 г", 550, 8.2, 37, 33.1, barcode="4823105816972", brand="АВК",
                    weight=25)
OIL = varus_product("2606984", "Олія соняшникова Varto 850 мл", 899, 0, 92, 0, barcode="2060698400009", brand="Varto",
                    volume="850")
SAUSAGE = varus_product("2614157", "Ковбаски Кабаносі вагові", 341, 15, 30, 2.7, barcode="2206409")
WINE = varus_product("2540693", "Вино Stemmari Moscato 0.75 л", None, 0, 0, 10, barcode="854559000062",
                     brand="Stemmari", energyKcal="50-150 ккал/100г", volume="750")
WINE_CODE = "00854559000062"
WINE_NUMBERS = {"found": True, "product_name": "Вино Moscato", "calories": 80, "protein": 0, "fat": 0, "carbs": 10}


def row(sku, name, barcode, kcal, protein, fat, carbs, **extra):
    return {"slug": f"varus:{sku}", "name": name, "brand": None, "kcal": kcal, "protein": protein, "fat": fat,
            "carbs": carbs, "barcode": barcode, "source": "varus", "image_url": f"https://varus.ua/img/{sku}", **extra}


@pytest.fixture(autouse=True)
def nobody_else_knows(upstreams):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on("search=", {"items": []})


@pytest.fixture
def stored(db):
    """Products of VARUS that a new app has already picked."""
    for product in (
        row("2650473", "Батончик Creamo", CODE, 550, 8.2, 37, 33.1, barcodes=[CODE]),
        row("2606984", "Олія", OWN_CODE, 899, 0, 92, 0, barcodes=[OWN_CODE]),
        row("2614157", "Ковбаски Кабаносі", None, 341, 15, 30, 2.7),
    ):
        db.products[product["slug"]] = product


@pytest.mark.parametrize("headers", INSTALLED, ids=["no header", "1", "latest"])
class TestInstalledApp:
    """It cannot read an unknown source, so nothing of VARUS may reach it, whatever VARUS and the database know."""

    @pytest.fixture(autouse=True)
    def varus_knows_everything(self, upstreams, stored):
        upstreams.on("varus.ua", varus_answer(BAR, OIL, SAUSAGE))
        yield
        assert upstreams.calls("varus.ua") == []

    def test_search(self, api, upstreams, headers):
        upstreams.on("/products/search/", {"results": [zakaz_product("04820000000017", "Кефір", 41, 3, 1, 4.7)]})

        response = api.get("/v1/search", params={"q": "батончик"}, headers=headers)

        assert [i["slug"] for i in response.json()["items"]] == ["zakaz:04820000000017"]
        assert "partial" not in response.json()

    def test_search_without_its_own_shops(self, api, upstreams, headers):
        upstreams.on("stores-api.zakaz.ua", 503)
        upstreams.on("search=", 503)

        assert api.get("/v1/search", params={"q": "батончик"}, headers=headers).status_code == 503

    @pytest.mark.parametrize("sku", ["2650473", "2606984", "2614157", "1"])
    def test_product(self, api, headers, sku):
        response = api.get(f"/v1/product?slug=varus:{sku}", headers=headers)

        assert (response.status_code, response.json()) == (
            404, {"found": False, "slug": f"varus:{sku}", "reason": "unknown_slug"})

    @pytest.mark.parametrize("shop", [404, 503])
    @pytest.mark.parametrize("path", [
        f"/v1/product?slug=zakaz:{CODE}", f"/v1/product?slug=off:{CODE}", f"/v1/barcode/{CODE}",
        f"/v1/barcode/{OWN_CODE}",
    ])
    def test_a_stored_product_by_its_barcode(self, api, upstreams, gemini, headers, path, shop):
        upstreams.on("stores-api.zakaz.ua", shop)

        response = api.get(path, headers=headers)

        assert response.status_code == (503 if shop == 503 and OWN_CODE in path else 404)
        assert "varus" not in response.text
        assert "name" not in response.json()

    def test_a_product_of_silpo_without_numbers(self, api, upstreams, headers):
        upstreams.on("/products/s1", silpo_product("s1", "Батончик", barcodes=["4823105816972"]))

        body = api.get("/v1/product?slug=silpo:s1", headers=headers).json()

        assert (body["reason"], body["name"], body["per100g"]["kcal"]) == ("no_macros", "Батончик", None)


class TestInstalledAppAfterTheNewOne:
    """The new app has looked the product up, and only VARUS knew its name."""

    @pytest.fixture(autouse=True)
    def varus_knows_the_name(self, upstreams):
        upstreams.on("varus.ua", varus_answer(WINE))

    def test_an_answer_of_gemini_has_nothing_of_varus(self, api, db, gemini):
        gemini.answers["Stemmari Вино Moscato"] = gemini.answers[WINE_CODE] = WINE_NUMBERS
        gemini.answers["вино stemmari moscato"] = {**WINE_NUMBERS, "product_name": "Вино Stemmari Moscato 0.75 л",
                                                   "brand": "Stemmari"}
        new = api.get(f"/v1/barcode/{WINE_CODE}", headers=NEW).json()

        scanned = api.get(f"/v1/barcode/{WINE_CODE}")
        asked = api.get("/v1/ai", params={"q": "вино stemmari moscato"})

        assert (new["source"], new["imageURL"]) == (
            "gemini", f"{main.settings.public_base_url}/v1/image/varus:2540693")
        for response in (scanned, asked):
            assert response.status_code == 200
            assert (response.json()["source"], response.json()["imageURL"]) == ("gemini", None)
            assert "varus" not in response.text
        assert asked.json()["slug"] == new["slug"]
        assert not [r for r in db.products.values() if r["source"] == "gemini" and r["image_url"]]

    def test_a_miss_by_the_name_of_varus_is_not_a_miss_by_the_digits(self, api, gemini):
        assert api.get(f"/v1/barcode/{WINE_CODE}", headers=NEW).json()["reason"] == "no_macros"
        gemini.answers[WINE_CODE] = WINE_NUMBERS

        installed = api.get(f"/v1/barcode/{WINE_CODE}")
        new_again = api.get(f"/v1/barcode/{WINE_CODE}", headers=NEW)

        assert installed.json()["source"] == "gemini"
        assert new_again.json()["reason"] == "no_macros"
        assert gemini.calls == ["Stemmari Вино Moscato", WINE_CODE]

    def test_the_known_part_stays_with_the_new_app(self, api, db):
        api.get(f"/v1/barcode/{WINE_CODE}", headers=NEW)

        response = api.get(f"/v1/barcode/{WINE_CODE}")

        assert db.products["varus:2540693"]["name"] == "Вино Stemmari Moscato 0.75 л"
        assert (response.status_code, response.json()) == (404, {"found": False, "barcode": WINE_CODE})


class TestSearch:
    def search(self, api, **params):
        return api.get("/v1/search", params={"q": "x", **params}, headers=NEW)

    def test_varus_comes_after_the_others(self, api, upstreams, db):
        upstreams.on("/products/search/", {"results": [zakaz_product("04820000000017", "Кефір", 41, 3, 1, 4.7)]})
        upstreams.on("search=", {"items": [silpo_product("s1", "Ряжанка")]})
        upstreams.on("/products/s1", silpo_product("s1", "Ряжанка", 54, 2.9, 2.5, 4.9))
        upstreams.on("varus.ua", varus_answer(BAR, OIL, SAUSAGE))

        body = self.search(api).json()

        assert [i["slug"] for i in body["items"]] == [
            "zakaz:04820000000017", "silpo:s1", "varus:2650473", "varus:2606984", "varus:2614157"]
        assert body["items"][2] == {
            "slug": "varus:2650473", "barcode": CODE, "name": "Батончик Creamo", "brand": "АВК", "kcal100": 550.0,
            "protein100": 8.2, "fat100": 37.0, "carbs100": 33.1, "isLiquid": False, "unit": "g", "packageG": 25.0,
            "defaultServingG": None, "source": "varus", "imageURL": "https://varus.ua/img/product/300/300/2650473",
        }
        assert [(i["barcode"], i["packageG"], i["unit"]) for i in body["items"][3:]] == [
            (OWN_CODE, 850, "ml"), (None, None, None)]
        assert "partial" not in body
        assert not [slug for slug in db.products if slug.startswith("varus:")]

    def test_the_same_barcode_or_name_is_the_same_product(self, api, upstreams):
        same_name = varus_product("1", "Кефір 1% 900 г", 40, 3, 1, 4, brand="Ферма")
        upstreams.on("varus.ua", varus_answer(BAR, same_name, OIL))
        upstreams.on("/products/search/", {"results": [
            zakaz_product(CODE, "Creamo", 550, 8.2, 37, 33.1),
            zakaz_product("04820000000017", "Кефір 1%", 41, 3, 1, 4.7, "Ферма"),
        ]})

        assert [i["slug"] for i in self.search(api).json()["items"]] == [
            f"zakaz:{CODE}", "zakaz:04820000000017", "varus:2606984"]

    def test_the_own_code_of_another_shop_is_another_product(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(OIL))
        upstreams.on("/products/search/", {"results": [zakaz_product(OWN_CODE, "Салат Цезар", 180, 9, 14, 5)]})

        assert [i["slug"] for i in self.search(api).json()["items"]] == [f"zakaz:{OWN_CODE}", "varus:2606984"]

    @pytest.mark.parametrize("failure", [503, 404, httpx.ConnectTimeout("slow"), httpx.Response(200, text="<html>")])
    def test_varus_is_down(self, api, upstreams, failure):
        upstreams.on("varus.ua", failure)
        upstreams.on("/products/search/", {"results": [zakaz_product("04820000000017", "Кефір", 41, 3, 1, 4.7)]})

        response = self.search(api)

        assert (response.status_code, response.json()["count"], response.json()["partial"]) == (200, 1, True)

    def test_varus_alone_answers(self, api, upstreams):
        upstreams.on("stores-api.zakaz.ua", 503)
        upstreams.on("search=", 503)
        upstreams.on("varus.ua", varus_answer(BAR))
        alone = self.search(api)
        upstreams.on("varus.ua", 503)

        assert (alone.status_code, alone.json()["count"], alone.json()["partial"]) == (200, 1, True)
        assert self.search(api).status_code == 503

    def test_varus_is_not_waited_for_past_the_limit(self, api, upstreams, limits):
        limits(source=5, search=0.2)
        upstreams.on("varus.ua", varus_answer(BAR), delay=2)
        upstreams.on("/products/search/", {"results": []})
        started = time.monotonic()

        assert self.search(api).json()["partial"] is True
        assert time.monotonic() - started < 1

    def test_only_the_first_page_has_varus(self, api, upstreams):
        upstreams.on("/products/search/", {"results": []})

        assert self.search(api, page=1).status_code == 200
        assert upstreams.calls("varus.ua") == []


class TestBarcode:
    def scan(self, api, code=CODE):
        return api.get(f"/v1/barcode/{code}", headers=NEW)

    def test_a_product_of_varus(self, api, upstreams, db, gemini):
        upstreams.on("varus.ua", varus_answer(BAR))
        upstreams.on("openfoodfacts", off_product("Creamo", None, 540, 8, 36, 33))

        response = self.scan(api, "4823105816972")

        assert (response.status_code, response.json()) == (200, {
            "found": True, "cached": False, "source": "varus", "barcode": CODE, "slug": "varus:2650473",
            "name": "Батончик Creamo", "brand": "АВК", "isLiquid": False, "unit": "g", "packageG": 25.0,
            "defaultServingG": None, "servingName": None, "emoji": None,
            "imageURL": f"{main.settings.public_base_url}/v1/image/varus:2650473",
            "per100g": {"kcal": 550.0, "protein": 8.2, "fat": 37.0, "carbs": 33.1},
        })
        saved = db.products["varus:2650473"]
        assert (saved["barcode"], saved["barcodes"], saved["source"]) == (CODE, [CODE], "varus")
        assert gemini.calls == []

    def test_zakaz_goes_first(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(BAR))
        upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(CODE, "Creamo", 545, 8, 37, 33)}, delay=0.1)

        assert self.scan(api).json()["source"] == "zakaz"

    def test_varus_is_not_waited_for_when_zakaz_has_the_product(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(BAR), delay=2)
        upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(CODE, "Creamo", 545, 8, 37, 33)})
        started = time.monotonic()

        assert self.scan(api).json()["source"] == "zakaz"
        assert time.monotonic() - started < 1

    def test_both_are_asked_together(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(BAR), delay=0.3)
        upstreams.on("stores-api.zakaz.ua", 404, delay=0.3)
        started = time.monotonic()

        assert self.scan(api).json()["source"] == "varus"
        assert time.monotonic() - started < 0.6

    def test_varus_goes_before_a_stored_product(self, api, upstreams, db):
        db.products["silpo:s1"] = {**row("s1", "Creamo", CODE, 540, 8, 36, 33), "slug": "silpo:s1", "source": "silpo"}
        upstreams.on("varus.ua", varus_answer(BAR))
        live = self.scan(api).json()["slug"]
        upstreams.on("varus.ua", varus_answer())
        db.products.pop("varus:2650473")

        assert (live, self.scan(api).json()["slug"]) == ("varus:2650473", "silpo:s1")

    def test_its_own_brand_is_scanned_by_its_own_code(self, api, upstreams, gemini):
        upstreams.on("varus.ua", varus_answer(OIL))

        body = self.scan(api, "2060698400009").json()

        assert (body["slug"], body["barcode"], body["packageG"], body["unit"]) == ("varus:2606984", OWN_CODE, 850, "ml")
        assert (upstreams.calls("openfoodfacts"), gemini.calls) == ([], [])

    @pytest.mark.parametrize("code", ["2860414002223", "2206409003418"])
    def test_a_scale_label_is_not_asked(self, api, upstreams, code):
        assert self.scan(api, code).json() == {"found": False, "barcode": f"0{code}"}
        assert upstreams.calls("varus.ua") == []

    @pytest.mark.parametrize("code, name", [(CODE, "Батончик Creamo"), (OWN_CODE, "Олія")])
    def test_a_stored_product_is_served_when_varus_is_down(self, api, upstreams, stored, code, name):
        upstreams.on("varus.ua", 503)

        body = self.scan(api, code).json()

        assert (body["cached"], body["source"], body["name"], body["barcode"]) == (True, "varus", name, code)

    def test_not_found_is_not_firm_while_varus_is_down(self, api, upstreams, db):
        upstreams.on("varus.ua", 503)

        assert self.scan(api).json() == {"found": False, "barcode": CODE, "partial": True}
        assert db.aliases == {}

    def test_everything_is_down(self, api, upstreams, gemini):
        gemini.enabled = False
        upstreams.on("", 503)

        assert self.scan(api).status_code == 503

    def test_a_name_of_varus_is_asked_of_gemini_once(self, api, upstreams, db, gemini):
        upstreams.on("varus.ua", varus_answer(WINE))
        gemini.answers["Stemmari Вино Moscato"] = WINE_NUMBERS

        first, second = (self.scan(api, WINE_CODE).json() for _ in range(2))

        assert first == second
        assert (first["source"], first["name"], first["packageG"]) == ("gemini", "Вино Moscato", 750)
        assert first["imageURL"].endswith("/v1/image/varus:2540693")
        assert db.products["varus:2540693"]["image_url"] == "https://varus.ua/img/product/1140/1140/2540693"
        assert gemini.calls == ["Stemmari Вино Moscato"]

    def test_the_name_of_zakaz_goes_first(self, api, upstreams, gemini):
        upstreams.on("varus.ua", varus_answer(WINE))
        upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(WINE_CODE, "Moscato d'Asti")})

        assert self.scan(api, WINE_CODE).json()["name"] == "Moscato d'Asti"
        assert gemini.calls == ["Moscato d'Asti"]

    def test_the_known_part_is_returned(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(WINE))

        response = self.scan(api, WINE_CODE)

        assert (response.status_code, response.json()) == (404, {
            "found": False, "reason": "no_macros", "barcode": WINE_CODE, "name": "Вино Moscato", "brand": "Stemmari",
            "imageURL": f"{main.settings.public_base_url}/v1/image/varus:2540693",
            "per100g": {"kcal": None, "protein": 0, "fat": 0, "carbs": 10},
        })


class TestProduct:
    def pick(self, api, slug):
        return api.get("/v1/product", params={"slug": slug}, headers=NEW)

    @pytest.mark.parametrize("product, slug, code, package", [
        (BAR, "varus:2650473", CODE, 25), (OIL, "varus:2606984", OWN_CODE, 850), (SAUSAGE, "varus:2614157", None, None),
    ])
    def test_every_product_opens_by_its_number(self, api, upstreams, db, product, slug, code, package):
        upstreams.on("varus.ua", varus_answer(product))

        body = self.pick(api, slug).json()

        assert (body["slug"], body["source"], body["barcode"], body["cached"]) == (slug, "varus", code, False)
        assert (body["packageG"], body["defaultServingG"]) == (package, None)
        assert db.products[slug]["barcode"] == code
        assert len(upstreams.requests) == 1

    def test_a_product_of_zakaz_may_come_from_varus(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(BAR))

        assert self.pick(api, f"zakaz:{CODE}").json()["slug"] == "varus:2650473"

    @pytest.mark.parametrize("sku, name", [("2650473", "Батончик Creamo"), ("2614157", "Ковбаски Кабаносі")])
    def test_a_stored_product_is_served_when_varus_is_down(self, api, upstreams, stored, sku, name):
        upstreams.on("varus.ua", 503)

        body = self.pick(api, f"varus:{sku}").json()

        assert (body["cached"], body["name"], body["source"]) == (True, name, "varus")
        assert self.pick(api, "varus:1").status_code == 503

    def test_a_product_that_is_gone(self, api):
        response = self.pick(api, "varus:1")

        assert (response.status_code, response.json()) == (
            404, {"found": False, "slug": "varus:1", "reason": "not_found"})

    def test_without_numbers_the_others_are_asked_by_its_barcode(self, api, upstreams):
        upstreams.on("varus.ua", varus_answer(WINE))
        upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(WINE_CODE, "Вино Moscato", 80, 0, 0, 10)})

        assert self.pick(api, "varus:2540693").json()["slug"] == f"zakaz:{WINE_CODE}"
        assert len(upstreams.calls("varus.ua")) == 1

    def test_without_numbers_and_barcode_gemini_is_asked_by_name(self, api, upstreams, gemini):
        upstreams.on("varus.ua", varus_answer({**SAUSAGE, "energyKcal": "250 г"}))
        gemini.answers["Ковбаски Кабаносі вагові"] = {
            "found": True, "calories": 341, "protein": 15, "fat": 30, "carbs": 2.7}

        body = self.pick(api, "varus:2614157").json()

        assert (body["source"], body["per100g"]["kcal"]) == ("gemini", 341)
        assert body["imageURL"].endswith("/v1/image/varus:2614157")

    @pytest.mark.parametrize("sku", ["", "../stores", "26 14", "номер", "1?x=1", "0" * 65])
    def test_an_odd_slug_is_unknown_and_never_sent_on(self, api, upstreams, sku):
        assert self.pick(api, f"varus:{sku}").json()["reason"] == "unknown_slug"
        assert upstreams.requests == []


def test_the_photo_goes_through_this_service(api, upstreams, tmp_path, monkeypatch):
    monkeypatch.setattr(main.images, "_dir", tmp_path)
    upstreams.on("varus.ua", varus_answer(BAR))
    upstreams.on("/img/product/1140/1140/2650473", lambda request: httpx.Response(200, content=b"creamo"))

    url = api.get("/v1/product?slug=varus:2650473", headers=NEW).json()["imageURL"]

    assert api.get(url.removeprefix(main.settings.public_base_url)).content == b"creamo"
