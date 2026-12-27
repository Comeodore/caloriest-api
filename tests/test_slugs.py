import pytest

ODD = ["../../../../stores", "04820000000017/..", "0482 0000000017", "048200000000?x=1", "04820000000017#a", "код", "",
       "0" * 65]


@pytest.mark.parametrize("prefix", ["zakaz", "off", "silpo"])
@pytest.mark.parametrize("rest", ODD)
def test_an_odd_slug_is_unknown_and_never_sent_on(api, upstreams, prefix, rest):
    response = api.get("/v1/product", params={"slug": f"{prefix}:{rest}"})

    assert (response.status_code, response.json()["reason"]) == (404, "unknown_slug")
    assert upstreams.requests == []


@pytest.mark.parametrize("code", ["048200000000%3Fx=1", "04820000000017%23a", "%2e%2e%5cstores", "%D0%BA%D0%BE%D0%B4", "0" * 65])
def test_an_odd_barcode_is_unknown_and_never_sent_on(api, upstreams, gemini, code):
    response = api.get(f"/v1/barcode/{code}")

    assert (response.status_code, response.json()["found"]) == (404, False)
    assert (upstreams.requests, gemini.calls) == ([], [])


def test_the_ids_of_the_shops_are_accepted(api, upstreams):
    upstreams.on("", 404)

    api.get("/v1/product", params={"slug": "silpo:1ed43e73-051b-6842-a111-a5ad042eb496"})
    api.get("/v1/product", params={"slug": "zakaz:novus02860414000000"})

    assert upstreams.calls("/products/1ed43e73-051b-6842-a111-a5ad042eb496")
    assert upstreams.calls("/products/novus02860414000000/")
