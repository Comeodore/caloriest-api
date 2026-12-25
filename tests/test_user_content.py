"""Shared recipes and recipe photos over HTTP, on a real Postgres with the rights of the service."""
import uuid

from app import main

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SHARE = {"v": 1, "d": [{"n": "Борщ", "ing": [], "raw": 100, "t": {}, "p": {}}]}
MB = 1024 * 1024
NOBODY = {"Authorization": ""}


async def people(phone, *names):
    signed = [phone(name) for name in names]
    for one in signed:
        await one.sign_in()
    return signed


async def upload(person):
    return (await person.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]


def files_in(folder):
    return [path.name for path in folder.glob("**/*.jpg*")]


def test_shared_recipe_round_trip(running):
    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        token = (await ann.ask("POST", "/v1/recipe-share", 200, json=SHARE))["token"]

        assert (await ann.client.get(f"/v1/recipe-share/{token}")).json() == SHARE
        assert await bob.ask("DELETE", "/v1/recipe-share", 200) == {"deleted": 0}
        assert await ann.ask("DELETE", "/v1/recipe-share", 200) == {"deleted": 1}
        assert (await ann.client.get(f"/v1/recipe-share/{token}")).status_code == 404
    running(scenario)


def test_sharing_needs_an_account(running):
    async def scenario(phone, pool):
        ann, = await people(phone, "ann")
        await ann.ask("DELETE", "/v1/session", 200)
        for headers in (NOBODY, {}):
            await ann.ask("POST", "/v1/recipe-share", 401, json=SHARE, headers=headers)
        assert await pool.fetchval("SELECT count(*) FROM recipe_shares") == 0
    running(scenario)


def test_photo_round_trip(running, photo_folder):
    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        photo = await upload(ann)

        assert (await ann.client.get(f"/v1/recipe-image/{photo}")).content == JPEG
        assert await bob.ask("DELETE", f"/v1/recipe-image/{photo}", 200) == {"deleted": False}
        assert await ann.ask("DELETE", f"/v1/recipe-image/{photo}", 200) == {"deleted": True}
        assert files_in(photo_folder) == []
    running(scenario)


def test_only_jpeg_photos(running, photo_folder):
    async def scenario(phone, pool):
        ann, = await people(phone, "ann")
        assert await ann.ask("POST", "/v1/recipe-image", 415, content=b"GIF89a") == {"error": "jpeg_only"}
        assert files_in(photo_folder) == []
    running(scenario)


def test_a_photo_at_the_limit_is_stored(running):
    async def scenario(phone, pool):
        ann, = await people(phone, "ann")
        photo = b"\xff\xd8\xff" + b"x" * (5 * MB - 3)

        await ann.ask("POST", "/v1/recipe-image", 200, content=photo)
        await ann.ask("POST", "/v1/recipe-image", 413, content=photo + b"x")
        assert await ann.ask("POST", "/v1/recipe-image", 413, content=b"") == {"error": "invalid_size"}
    running(scenario)


def test_a_copied_photo_outlives_the_original(running, photo_folder):
    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        photo = await upload(bob)
        copied = await ann.ask("POST", f"/v1/recipe-image/{photo}/copy", 200)
        copy = copied["id"]

        assert copied == {"id": copy, "url": f"{main.settings.public_base_url}/v1/recipe-image/{copy}"}
        assert tuple(await pool.fetchrow("SELECT user_id, size_bytes FROM recipe_images WHERE id = $1", copy)) == (uuid.UUID(ann.user), len(JPEG))
        assert await bob.ask("DELETE", "/v1/recipe-image", 200) == {"deleted": 1}
        assert (await ann.client.get(f"/v1/recipe-image/{photo}")).status_code == 404
        assert (await ann.client.get(f"/v1/recipe-image/{copy}")).content == JPEG
        assert files_in(photo_folder) == [f"{copy}.jpg"]
    running(scenario)


def test_copying_a_photo_that_is_gone(running, photo_folder):
    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        photo = await upload(bob)
        (photo_folder / f"{photo}.jpg").unlink()
        for gone in (photo, "a" * 22, "short"):
            assert await ann.ask("POST", f"/v1/recipe-image/{gone}/copy", 404) == {"found": False}
        assert [row["id"] for row in await pool.fetch("SELECT id FROM recipe_images")] == [photo]
    running(scenario)


def test_copying_needs_an_account(running):
    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        photo = await upload(bob)
        await ann.ask("DELETE", "/v1/session", 200)
        for headers in (NOBODY, {"Authorization": "", "X-Admin-Token": "test-admin"}, {}):
            await ann.ask("POST", f"/v1/recipe-image/{photo}/copy", 401, headers=headers)
        assert await pool.fetchval("SELECT count(*) FROM recipe_images") == 1
    running(scenario)


def test_a_copy_counts_like_an_upload(running, monkeypatch):
    monkeypatch.setattr(main.settings, "recipe_image_max_per_user", 2)

    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        photo = await upload(bob)
        for status in (200, 200, 429):
            await ann.ask("POST", f"/v1/recipe-image/{photo}/copy", status)
        for refused in (await ann.ask("POST", f"/v1/recipe-image/{photo}/copy", 429), await ann.ask("POST", "/v1/recipe-image", 429, content=JPEG)):
            assert refused == {"error": "image_quota_exceeded"}
    running(scenario)


def test_the_log_names_nobody(running, caplog):
    """A share token is the only key to a recipe, and logs leave the server."""
    async def scenario(phone, pool):
        ann, = await people(phone, "ann")
        token = (await ann.ask("POST", "/v1/recipe-share", 200, json=SHARE))["token"]
        await ann.ask("DELETE", "/v1/recipe-share", 200)
        first, second = await upload(ann), await upload(ann)
        copy = (await ann.ask("POST", f"/v1/recipe-image/{second}/copy", 200))["id"]
        await ann.ask("DELETE", f"/v1/recipe-image/{first}", 200)
        await ann.ask("DELETE", "/v1/recipe-image", 200)

        ours = [record.getMessage() for record in caplog.records if record.name.startswith("app.")]
        assert [secret for secret in (ann.user, ann.token, token, first, second, copy) if secret in "\n".join(ours)] == []
        for line in ("recipe-share created dishes=1", "recipe-shares purged count=1", f"recipe-image uploaded bytes={len(JPEG)}",
                     f"recipe-image copied bytes={len(JPEG)}", "recipe-images purged count=2"):
            assert any(line in message for message in ours), line
    caplog.set_level("INFO")
    running(scenario)
