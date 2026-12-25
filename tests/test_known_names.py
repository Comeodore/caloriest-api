"""A source knows the product by name, but not its numbers."""
import httpx
import pytest

from app import main
from conftest import off_product, silpo_product, zakaz_product

CODE = "04820188110133"
PHOTO = {"s350x350": "https://img.zakaz.ua/s.jpg", "s1350x1350": "https://img.zakaz.ua/l.jpg"}
MOJITO = zakaz_product(CODE, "Limofresh Мохіто 0,5л", brand="Limofresh", img=PHOTO)
NUMBERS = {"found": True, "product_name": "Mojito drink", "brand": "Other", "calories": 24, "protein": 0, "fat": 0,
           "carbs": 6, "is_liquid": True}


@pytest.fixture(autouse=True)
def nobody_else_knows(upstreams):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", 404)


def test_gemini_is_asked_by_name_and_the_product_stays_the_shops(api, upstreams, db, gemini):
    upstreams.on("/stores/48246401/", {"product": MOJITO})
    gemini.answers["Limofresh Мохіто"] = NUMBERS
    gemini.picks["Product: Мохіто\nBrand: Limofresh"] = "🥤"

    body = api.get(f"/v1/barcode/{CODE}").json()

    assert (gemini.calls, gemini.questions) == (["Limofresh Мохіто"], [])  # it has the shop's picture: no emoji is asked for
    assert (body["source"], body["name"], body["brand"]) == ("gemini", "Мохіто", "Limofresh")
    assert body["per100g"] == {"kcal": 24, "protein": 0, "fat": 0, "carbs": 6}
    assert (body["barcode"], body["isLiquid"], body["emoji"]) == (CODE, True, None)
    row = db.products[body["slug"]]
    assert (row["name"], row["image_url"]) == ("Limofresh Мохіто 0,5л", "https://img.zakaz.ua/l.jpg")


def test_the_second_scan_does_not_ask_gemini_again(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", {"product": MOJITO})
    gemini.answers["Limofresh Мохіто"] = NUMBERS

    first, second = (api.get(f"/v1/barcode/{CODE}").json() for _ in range(2))

    assert first["per100g"] == second["per100g"]
    assert len(gemini.calls) == 1


def test_the_photo_of_such_a_product_loads(api, upstreams, gemini, tmp_path, monkeypatch):
    monkeypatch.setattr(main.images, "_dir", tmp_path)
    upstreams.on("stores-api.zakaz.ua", {"product": MOJITO})
    upstreams.on("img.zakaz.ua", lambda request: httpx.Response(200, content=b"mojito"))
    gemini.answers["Limofresh Мохіто"] = NUMBERS

    url = api.get(f"/v1/barcode/{CODE}").json()["imageURL"]

    assert url.isascii()
    assert api.get(url.removeprefix(main.settings.public_base_url)).content == b"mojito"


def test_photos_of_cyrillic_slugs_do_not_mix(tmp_path, monkeypatch):
    monkeypatch.setattr(main.images, "_dir", tmp_path)
    (tmp_path / "silpo_1ed4-3e73.png").write_bytes(b"silpo")

    assert main.images._key("gemini-мохіто") != main.images._key("gemini-лимони")
    assert main.images.cached_path("silpo:1ed4-3e73").read_bytes() == b"silpo"


def test_a_code_as_title_is_not_a_name(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", {"product": zakaz_product(CODE, CODE)})

    response = api.get(f"/v1/barcode/{CODE}")

    assert (response.status_code, response.json()) == (404, {"found": False, "barcode": CODE})
    assert gemini.calls == [CODE]


def test_a_store_with_the_numbers_goes_first(api, upstreams, gemini):
    upstreams.on("/stores/482010105/", {"product": MOJITO})
    upstreams.on("/stores/48215611/", {"product": zakaz_product(CODE, "Limofresh Мохіто 0,5л", 25, 0, 0, 6.2)})

    assert api.get(f"/v1/barcode/{CODE}").json()["per100g"]["kcal"] == 25
    assert gemini.calls == []


def test_open_food_facts_with_all_numbers_goes_before_gemini(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", {"product": MOJITO})
    upstreams.on("openfoodfacts", off_product("Mojito", "Limofresh", 25, 0, 0, 6.2))

    assert api.get(f"/v1/barcode/{CODE}").json()["source"] == "off"
    assert gemini.calls == []


@pytest.mark.parametrize("record", [
    off_product("Мохіто", "Limofresh", 24),
    off_product("Мохіто", "Limofresh"),
    off_product("Мохіто", "Limofresh", 240, 0, 0, 6),
])
def test_an_incomplete_open_food_facts_record_does_not_end_the_search(api, upstreams, gemini, record):
    upstreams.on("openfoodfacts", record)
    gemini.answers["Limofresh Мохіто"] = NUMBERS

    body = api.get(f"/v1/barcode/{CODE}").json()

    assert (body["found"], body["source"], body["per100g"]["carbs"]) == (True, "gemini", 6)


def test_without_numbers_the_known_fields_are_returned(api, upstreams, db):
    upstreams.on("stores-api.zakaz.ua", {"product": {**MOJITO, "nutrition_facts": {"ingredient_energy": "24"}}})

    response = api.get(f"/v1/barcode/{CODE}")

    known = {
        "found": False,
        "reason": "no_macros",
        "barcode": CODE,
        "name": "Мохіто",
        "brand": "Limofresh",
        "imageURL": f"{main.settings.public_base_url}/v1/image/zakaz:{CODE}",
        "per100g": {"kcal": 24, "protein": None, "fat": None, "carbs": None},
    }
    assert (response.status_code, response.json()) == (404, known)
    assert db.products[f"zakaz:{CODE}"]["image_url"] == "https://img.zakaz.ua/l.jpg"

    by_slug = api.get(f"/v1/product?slug=zakaz:{CODE}")
    assert (by_slug.status_code, by_slug.json()) == (404, {**known, "slug": f"zakaz:{CODE}"})


@pytest.mark.parametrize("source, answer", [
    ("stores-api.zakaz.ua", {"product": zakaz_product(CODE, "Песто", 263, 5, 43, 9)}),
    ("openfoodfacts", off_product("Песто", None, 263, 5, 43, 9)),
])
def test_numbers_that_do_not_add_up_are_not_passed_on(api, upstreams, source, answer):
    upstreams.on(source, answer)

    body = api.get(f"/v1/barcode/{CODE}").json()

    assert (body["reason"], body["name"]) == ("no_macros", "Песто")
    assert body["per100g"] == {"kcal": None, "protein": None, "fat": None, "carbs": None}


def test_a_known_name_is_not_firmly_without_numbers_while_a_source_is_down(api, upstreams, db):
    upstreams.on("/stores/482010105/", {"product": MOJITO})
    upstreams.on("openfoodfacts", 503)

    body = api.get(f"/v1/barcode/{CODE}").json()

    assert (body["reason"], body["partial"]) == ("no_macros", True)
    assert db.aliases == {}


def test_a_picked_product_without_numbers_goes_the_same_way(api, upstreams, gemini):
    upstreams.on("stores-api.zakaz.ua", {"product": MOJITO})
    upstreams.on("/products/s1", silpo_product("s1", "Limofresh Лимон", brand="Limofresh"))
    upstreams.on("/products/s2", silpo_product("s2", "Невідоме"))
    upstreams.on("/products/s3", 404)
    gemini.answers["Limofresh Мохіто"] = gemini.answers["Limofresh Лимон"] = NUMBERS

    from_zakaz = api.get(f"/v1/product?slug=zakaz:{CODE}").json()
    from_silpo = api.get("/v1/product?slug=silpo:s1").json()
    unknown = api.get("/v1/product?slug=silpo:s2")
    gone = api.get("/v1/product?slug=silpo:s3")

    assert (from_zakaz["name"], from_zakaz["source"]) == ("Мохіто", "gemini")
    assert (from_silpo["name"], from_silpo["source"]) == ("Лимон", "gemini")
    assert (unknown.status_code, unknown.json()["reason"], unknown.json()["name"]) == (404, "no_macros", "Невідоме")
    assert (gone.status_code, gone.json()) == (404, {"found": False, "slug": "silpo:s3", "reason": "not_found"})


def test_an_incomplete_label_does_not_mix_with_the_stored_numbers(api, upstreams, db):
    whole = silpo_product("s1", "Печиво", 200, 3, 2, 40)
    upstreams.on("/products/s1", whole)
    api.get("/v1/product?slug=silpo:s1")
    upstreams.on("/products/s1", silpo_product("s1", "Печиво", 120))

    now = api.get("/v1/product?slug=silpo:s1")

    assert (now.status_code, now.json()["per100g"]["kcal"]) == (404, 120)
    row = db.products["silpo:s1"]
    assert (row["kcal"], row["protein"], row["fat"], row["carbs"]) == (200, 3, 2, 40)
