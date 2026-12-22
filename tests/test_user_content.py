import pytest

from app import main

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SHARE = {"v": 1, "d": [{"n": "Борщ", "ing": [], "raw": 100, "t": {}, "p": {}}]}


@pytest.fixture(autouse=True)
def photo_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(main.recipe_images, "_dir", tmp_path)
    return tmp_path


def test_shared_recipe_round_trip(api, signed_in):
    token = api.post("/v1/recipe-share", json=SHARE, headers=signed_in("ann")).json()["token"]

    assert api.get(f"/v1/recipe-share/{token}", headers={}).json() == SHARE
    assert api.delete("/v1/recipe-share", headers=signed_in("bob")).json() == {"deleted": 0}
    assert api.delete("/v1/recipe-share", headers=signed_in("ann")).json() == {"deleted": 1}
    assert api.get(f"/v1/recipe-share/{token}", headers={}).status_code == 404


def test_sharing_needs_an_account(api, signed_in):
    assert api.post("/v1/recipe-share", json=SHARE, headers={}).status_code == 401
    assert api.post("/v1/recipe-share", json=SHARE, headers=signed_in("bad")).status_code == 401


def test_photo_round_trip(api, signed_in, photo_folder):
    uploaded = api.post("/v1/recipe-image", content=JPEG, headers=signed_in("ann"))
    photo = uploaded.json()["id"]

    assert uploaded.status_code == 200
    assert api.get(f"/v1/recipe-image/{photo}", headers={}).content == JPEG
    assert api.delete(f"/v1/recipe-image/{photo}", headers=signed_in("bob")).json() == {"deleted": False}
    assert api.delete(f"/v1/recipe-image/{photo}", headers=signed_in("ann")).json() == {"deleted": True}
    assert list(photo_folder.iterdir()) == []


def test_only_jpeg_photos(api, signed_in):
    assert api.post("/v1/recipe-image", content=b"GIF89a", headers=signed_in("ann")).status_code == 415
