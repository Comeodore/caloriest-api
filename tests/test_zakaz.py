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
