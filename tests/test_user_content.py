import pytest

from app import main
from app.db import DatabaseUnavailable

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


@pytest.fixture
def photo(api, signed_in):
    """A photo that bob uploaded."""
    return api.post("/v1/recipe-image", content=JPEG, headers=signed_in("bob")).json()["id"]


def test_a_copied_photo_outlives_the_original(api, db, signed_in, photo_folder, photo):
    copied = api.post(f"/v1/recipe-image/{photo}/copy", headers=signed_in("ann"))
    copy = copied.json()["id"]

    assert copied.status_code == 200
    assert copied.json() == {"id": copy, "url": f"{main.settings.public_base_url}/v1/recipe-image/{copy}"}
    assert db.recipe_images[copy] == {"owner_uid": "ann", "size_bytes": len(JPEG)}
    assert api.delete("/v1/recipe-image", headers=signed_in("bob")).json() == {"deleted": 1}
    assert api.get(f"/v1/recipe-image/{photo}", headers={}).status_code == 404
    assert api.get(f"/v1/recipe-image/{copy}", headers={}).content == JPEG
    assert [path.name for path in photo_folder.iterdir()] == [f"{copy}.jpg"]


def test_copying_a_photo_that_is_gone(api, db, signed_in, photo_folder, photo):
    (photo_folder / f"{photo}.jpg").unlink()
    for gone in (photo, "a" * 22, "short"):
        answer = api.post(f"/v1/recipe-image/{gone}/copy", headers=signed_in("ann"))
        assert (answer.status_code, answer.json()) == (404, {"found": False})
    assert list(db.recipe_images) == [photo]


def test_copying_needs_an_account(api, photo, signed_in):
    for headers in (None, {}, signed_in("bad")):
        assert api.post(f"/v1/recipe-image/{photo}/copy", headers=headers).status_code == 401


def test_a_copy_counts_like_an_upload(api, signed_in, monkeypatch, photo):
    monkeypatch.setattr(main.settings, "recipe_image_max_per_user", 2)
    copy = lambda: api.post(f"/v1/recipe-image/{photo}/copy", headers=signed_in("ann"))  # noqa: E731

    assert [copy().status_code for _ in range(3)] == [200, 200, 429]
    for refused in (copy(), api.post("/v1/recipe-image", content=JPEG, headers=signed_in("ann"))):
        assert (refused.status_code, refused.json()) == (429, {"error": "image_quota_exceeded"})


def test_a_photo_that_is_not_recorded_leaves_no_file(api, db, signed_in, monkeypatch, photo_folder, photo):
    async def fail(*args):
        raise DatabaseUnavailable("went away")

    monkeypatch.setattr(db, "create_recipe_image", fail)
    assert api.post(f"/v1/recipe-image/{photo}/copy", headers=signed_in("ann")).status_code == 503
    assert api.post("/v1/recipe-image", content=JPEG, headers=signed_in("ann")).status_code == 503
    assert [path.name for path in photo_folder.iterdir()] == [f"{photo}.jpg"]


def test_the_log_names_nobody(api, signed_in, caplog):
    """A share token is the only key to a recipe, and logs leave the server."""
    caplog.set_level("INFO")
    ann = signed_in("uid-of-ann")
    token = api.post("/v1/recipe-share", json=SHARE, headers=ann).json()["token"]
    api.delete("/v1/recipe-share", headers=ann)
    first, second = (api.post("/v1/recipe-image", content=JPEG, headers=ann).json()["id"] for _ in range(2))
    copy = api.post(f"/v1/recipe-image/{second}/copy", headers=ann).json()["id"]
    api.delete(f"/v1/recipe-image/{first}", headers=ann)
    api.delete("/v1/recipe-image", headers=ann)

    ours = [record.getMessage() for record in caplog.records if record.name.startswith("app.")]
    assert [secret for secret in ("uid-of-ann", token, first, second, copy) if secret in "\n".join(ours)] == []
    for line in ("recipe-share created dishes=1", "recipe-shares purged count=1", f"recipe-image uploaded bytes={len(JPEG)}",
                 f"recipe-image copied bytes={len(JPEG)}", "recipe-image deleted", "recipe-images purged count=2"):
        assert any(line in message for message in ours), line
