from app import main
from conftest import APP, OLD_BUILD

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
MB = 1024 * 1024
LIMIT = 5 * MB


async def people(phone, *names):
    signed = [phone(name) for name in names]
    for one in signed:
        await one.sign_in()
    return signed


async def upload(person):
    return (await person.ask("POST", "/v1/recipe-image", 200, content=JPEG))["id"]


def files_in(folder):
    return [path.name for path in folder.glob("**/*.jpg*")]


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
        photo = b"\xff\xd8\xff" + b"x" * (LIMIT - 3)

        await ann.ask("POST", "/v1/recipe-image", 200, content=photo)
        await ann.ask("POST", "/v1/recipe-image", 413, content=photo + b"x")
        assert await ann.ask("POST", "/v1/recipe-image", 413, content=b"") == {"error": "invalid_size"}
    running(scenario)


def test_the_number_of_photos_is_limited_for_each_person(running, monkeypatch):
    monkeypatch.setattr(main.settings, "recipe_image_max_per_user", 2)

    async def scenario(phone, pool):
        ann, bob = await people(phone, "ann", "bob")
        for _ in range(2):
            await upload(ann)
        assert await ann.ask("POST", "/v1/recipe-image", 429, content=JPEG) == {"error": "image_quota_exceeded"}
        await upload(bob)
    running(scenario)


class Upload:
    def __init__(self, size, chunk=b"\xff\xd8\xff" + b"x" * 65533):
        self.chunks = [chunk] * (size // len(chunk) + 1)
        self.read = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += len(chunk)
            yield chunk


class TestSize:
    def test_too_much_is_refused_while_it_comes(self, api, signed_in):
        body = Upload(LIMIT * 4)
        refused = api.post("/v1/recipe-image", headers=signed_in("ann"), content=body)

        assert (refused.status_code, refused.json()) == (413, {"error": "invalid_size"})
        assert LIMIT < body.read <= LIMIT + 65536

    def test_a_declared_size_is_refused_before_it_comes(self, api, signed_in):
        body = Upload(LIMIT * 4)
        refused = api.post("/v1/recipe-image", headers={**signed_in("ann"), "Content-Length": str(LIMIT + 1)}, content=body)

        assert (refused.status_code, refused.json()) == (413, {"error": "invalid_size"})
        assert body.read == 0

    def test_nothing_is_read_without_a_valid_token(self, api, signed_in):
        for headers, status in ((APP, 401), (signed_in("bad"), 401), (OLD_BUILD, 426)):
            body = Upload(LIMIT * 4)
            assert api.post("/v1/recipe-image", headers=headers, content=body).status_code == status
            assert body.read == 0


def test_the_log_names_nobody(running, caplog):
    """Logs leave the server."""
    async def scenario(phone, pool):
        ann, = await people(phone, "ann")
        kept, deleted = await upload(ann), await upload(ann)
        await ann.ask("DELETE", f"/v1/recipe-image/{deleted}", 200)

        ours = [record.getMessage() for record in caplog.records if record.name.startswith("app.")]
        assert [secret for secret in (ann.user, ann.token, kept, deleted) if secret in "\n".join(ours)] == []
        assert any(f"recipe-image uploaded bytes={len(JPEG)}" in message for message in ours)
    caplog.set_level("INFO")
    running(scenario)
