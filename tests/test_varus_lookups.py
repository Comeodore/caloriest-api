import httpx
import pytest

from app import main
from conftest import off_product, silpo_product, varus_answer, varus_product, zakaz_product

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
    for product in (
        row("2650473", "Батончик Creamo", CODE, 550, 8.2, 37, 33.1, barcodes=[CODE]),
        row("2606984", "Олія", OWN_CODE, 899, 0, 92, 0, barcodes=[OWN_CODE]),
        row("2614157", "Ковбаски Кабаносі", None, 341, 15, 30, 2.7),
    ):
        db.products[product["slug"]] = product


class TestSearch:
    def search(self, api, **params):
        return api.get("/v1/search", params={"q": "x", **params})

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
            "protein100": 8.2, "fat100": 37.0, "carbs100": 33.1, "isLiquid": False, "packageG": 25.0,
            "defaultServingG": None, "source": "varus", "imageURL": "https://varus.ua/img/product/300/300/2650473",
        }
        assert [(i["barcode"], i["packageG"], i["isLiquid"]) for i in body["items"][3:]] == [
            (OWN_CODE, 850, True), (None, None, None)]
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

        assert (response.status_code, len(response.json()["items"]), response.json()["partial"]) == (200, 1, True)

    def test_varus_alone_answers(self, api, upstreams):
        upstreams.on("stores-api.zakaz.ua", 503)
        upstreams.on("search=", 503)
        upstreams.on("varus.ua", varus_answer(BAR))
        alone = self.search(api)
        upstreams.on("varus.ua", 503)

        assert (alone.status_code, len(alone.json()["items"]), alone.json()["partial"]) == (200, 1, True)
        assert self.search(api).status_code == 503

    def test_only_the_first_page_has_varus(self, api, upstreams):
        upstreams.on("/products/search/", {"results": []})

        assert self.search(api, page=1).status_code == 200
        assert upstreams.calls("varus.ua") == []


class TestBarcode:
    def scan(self, api, code=CODE):
        return api.get(f"/v1/barcode/{code}")

    def test_a_product_of_varus(self, api, upstreams, db, gemini):
        upstreams.on("varus.ua", varus_answer(BAR))
        upstreams.on("openfoodfacts", off_product("Creamo", None, 540, 8, 36, 33))

        response = self.scan(api, "4823105816972")

        assert (response.status_code, response.json()) == (200, {
            "found": True, "source": "varus", "barcode": CODE, "slug": "varus:2650473",
            "name": "Батончик Creamo", "brand": "АВК", "isLiquid": False, "packageG": 25.0,
            "defaultServingG": None, "servingName": None,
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

        assert (body["slug"], body["barcode"], body["packageG"], body["isLiquid"]) == ("varus:2606984", OWN_CODE, 850, True)
        assert (upstreams.calls("openfoodfacts"), gemini.calls) == ([], [])

    @pytest.mark.parametrize("code", ["2860414002223", "2206409003418"])
    def test_a_scale_label_is_not_asked(self, api, upstreams, code):
        assert self.scan(api, code).json() == {"found": False, "barcode": f"0{code}"}
        assert upstreams.calls("varus.ua") == []

    @pytest.mark.parametrize("code, name", [(CODE, "Батончик Creamo"), (OWN_CODE, "Олія")])
    def test_a_stored_product_is_served_when_varus_is_down(self, api, upstreams, stored, code, name):
        upstreams.on("varus.ua", 503)

        body = self.scan(api, code).json()

        assert (body["source"], body["name"], body["barcode"]) == ("varus", name, code)

    def test_not_found_is_not_firm_while_varus_is_down(self, api, upstreams, db):
        upstreams.on("varus.ua", 503)

        assert self.scan(api).json() == {"found": False, "barcode": CODE, "partial": True}
        assert db.aliases == {}

    def test_a_name_of_varus_is_asked_of_gemini_once(self, api, upstreams, db, gemini):
        upstreams.on("varus.ua", varus_answer(WINE))
        gemini.answers["Stemmari Вино Moscato"] = WINE_NUMBERS

        first, second = (self.scan(api, WINE_CODE).json() for _ in range(2))

        assert first == second
        assert (first["source"], first["name"], first["packageG"]) == ("gemini", "Вино Moscato", 750)
        assert first["imageURL"].endswith("/v1/image/varus:2540693")
        assert db.products["varus:2540693"]["image_url"] == "https://varus.ua/img/product/1140/1140/2540693"
        assert gemini.calls == ["Stemmari Вино Moscato"]

    def test_a_miss_by_the_digits_is_not_a_miss_by_the_name_of_varus(self, api, upstreams, gemini):
        assert self.scan(api, WINE_CODE).json() == {"found": False, "barcode": WINE_CODE}
        upstreams.on("varus.ua", varus_answer(WINE))
        gemini.answers["Stemmari Вино Moscato"] = WINE_NUMBERS

        assert self.scan(api, WINE_CODE).json()["source"] == "gemini"
        assert gemini.calls == [WINE_CODE, "Stemmari Вино Moscato"]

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
        return api.get("/v1/product", params={"slug": slug})

    @pytest.mark.parametrize("product, slug, code, package", [
        (BAR, "varus:2650473", CODE, 25), (OIL, "varus:2606984", OWN_CODE, 850), (SAUSAGE, "varus:2614157", None, None),
    ])
    def test_every_product_opens_by_its_number(self, api, upstreams, db, product, slug, code, package):
        upstreams.on("varus.ua", varus_answer(product))

        body = self.pick(api, slug).json()

        assert (body["slug"], body["source"], body["barcode"]) == (slug, "varus", code)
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

        assert (body["name"], body["source"]) == (name, "varus")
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
