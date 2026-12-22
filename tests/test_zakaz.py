import asyncio

import pytest

from app import main
from app.image_backfill import ImageResolver
from conftest import zakaz_product


def page_of(request) -> str:
    return request.url.params.get("page", "1")


def test_the_second_page_follows_the_first(api, upstreams):
    """zakaz counts pages from 1, this API from 0."""
    pages = {
        "1": {"results": [zakaz_product("04820000000017", "Молоко", 52, 2.9, 2.5, 4.7)]},
        "2": {"results": [zakaz_product("04820000000024", "Кефір", 41, 3, 1, 4.7)]},
    }
    upstreams.on("stores-api.zakaz.ua", lambda request: pages[page_of(request)])
    upstreams.on("search=", {"items": []})

    first = api.get("/v1/search", params={"q": "молоко"}).json()
    second = api.get("/v1/search", params={"q": "молоко", "page": 1}).json()

    assert [i["slug"] for i in first["items"]] == ["zakaz:04820000000017"]
    assert [i["slug"] for i in second["items"]] == ["zakaz:04820000000024"]
    assert (first["page"], second["page"]) == (0, 1)


def test_the_image_backfill_finds_products_with_energy_only(upstreams, db):
    photo = {"s350x350": "https://img.zakaz.ua/s.jpg", "s1350x1350": "https://img.zakaz.ua/l.jpg"}
    bar = zakaz_product("04820000000017", "Батончик", 450, brand="Ферма", img=photo)
    upstreams.on("stores-api.zakaz.ua", {"product": bar, "results": [bar]})

    async def resolve(*product):
        return await ImageResolver(main.zakaz, main.silpo, db, "https://api.test", 0).resolve(*product)

    by_barcode = asyncio.run(resolve("Батончик", "Ферма", "4820000000017"))
    db.products.clear()
    by_name = asyncio.run(resolve("Батончик", "Ферма", None))

    assert by_barcode == by_name == "https://api.test/v1/image/zakaz:04820000000017"
    assert db.products["zakaz:04820000000017"]["image_url"] == "https://img.zakaz.ua/l.jpg"


@pytest.mark.parametrize("store", ["48225531", "48267601", "48221130"])
def test_a_scan_asks_cosmos_megamarket_and_tavria_too(api, upstreams, store):
    upstreams.on("openfoodfacts", {"status": 0})
    upstreams.on("stores-api.zakaz.ua", 404)
    upstreams.on(f"/stores/{store}/", {"product": zakaz_product("04820000000017", "Молоко", 52, 2.9, 2.5, 4.7)})

    assert api.get("/v1/barcode/4820000000017").json()["name"] == "Молоко"
