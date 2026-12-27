import httpx
import pytest

from app import images, main

STORED = "https://images.silpo.ua/products/800x800/kefir.png"


@pytest.fixture(autouse=True)
def empty_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(main.images, "_dir", tmp_path)
    monkeypatch.setattr(main.images, "_negative", {})


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(images.time, "time", lambda: now[0])

    def advance(seconds):
        now[0] += seconds

    return advance


def stored_photo(db, url=STORED):
    db.products["silpo:s1"] = {"slug": "silpo:s1", "image_url": url}


def photo(content=b"photo"):
    return httpx.Response(200, content=content, headers={"content-type": "image/png"})


def test_a_silpo_photo_is_asked_in_a_size_the_shop_serves(api, upstreams, db):
    stored_photo(db)
    upstreams.on("images.silpo.ua", lambda request: photo() if "/600x600/" in str(request.url) else httpx.Response(503))

    response = api.get("/v1/image/silpo:s1")

    assert (response.status_code, response.content) == (200, b"photo")
    assert db.products["silpo:s1"]["image_url"] == STORED


@pytest.mark.parametrize("answer", [503, 429, httpx.ConnectTimeout("slow")])
def test_a_passing_failure_is_forgotten_in_ten_minutes(api, upstreams, db, clock, answer):
    stored_photo(db)
    upstreams.on("images.silpo.ua", answer)
    assert api.get("/v1/image/silpo:s1").status_code == 404
    assert api.get("/v1/image/silpo:s1").status_code == 404
    assert len(upstreams.calls("images.silpo.ua")) == 1

    clock(11 * 60)
    upstreams.on("images.silpo.ua", photo())

    assert api.get("/v1/image/silpo:s1").status_code == 200
