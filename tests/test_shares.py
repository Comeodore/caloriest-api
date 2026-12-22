"""What a share or a photo may hold. Nothing that an installed app can send is refused."""
import json

import pytest

from app import main

PER_100G = {"k": 250.5, "p": 10, "f": 12.25, "c": 30}
INGREDIENT = {"n": "Буряк", "b": "Ферма", "g": 250, "p": PER_100G, "l": False, "e": "🥕", "s": "zakaz"}
DISH = {"n": "Борщ", "ds": "Варити годину", "e": "🍲", "img": "https://h/v1/recipe-image/a", "ing": [INGREDIENT],
        "raw": 250, "ck": 200.5, "t": PER_100G, "p": PER_100G, "l": True}
MB = 1024 * 1024


def without(record, *keys):
    return {key: value for key, value in record.items() if key not in keys}


@pytest.fixture
def share(api, signed_in):
    def send(*dishes, **request):
        body = request or {"json": {"v": 1, "d": list(dishes)}}
        return api.post("/v1/recipe-share", headers=signed_in("ann"), **body)

    return send


def dish_with(**changes):
    return {**DISH, **changes}


def ingredient_with(**changes):
    return {**DISH, "ing": [INGREDIENT, {**INGREDIENT, **changes}]}


# The largest recipe the app lets a user make: 40 ingredients of 5 kg, every text at its limit.
LONGEST = dish_with(
    n="Щ" * 60, ds="Щ\n" * 1000, ing=[{**INGREDIENT, "n": "Щ" * 60, "b": "Щ" * 200, "g": 5000}] * 40,
    raw=200_000, ck=20_000, t={"k": 1_800_000.123456789, "p": 200_000, "f": 200_000, "c": 200_000},
)


@pytest.mark.parametrize("dish", [
    DISH,
    without(DISH, "ds", "e", "img", "ck", "l"),
    dish_with(ds=None, e=None, img=None, ck=None, l=None),
    dish_with(ing=[without(INGREDIENT, "b", "l", "e", "s")]),
    ingredient_with(b=None, l=None, e=None, s=None),
    ingredient_with(g=0.5, p={"k": 0, "p": 0.0, "f": 0, "c": 0}),
    dish_with(n="quote \" slash \\ \\u0000 emoji 👩‍👩‍👧"),
    dish_with(later="a field of a newer app", nested={"a": [1, None, True]}),
    LONGEST,
    # 10 kg of oil added after 5 g were weighed: the old weight stays, and the app divides by it
    dish_with(ing=[{**INGREDIENT, "g": 5000, "p": {"k": 900, "p": 0, "f": 100, "c": 0}}] * 2, raw=10_000, ck=5,
              t={"k": 90_000, "p": 0, "f": 10_000, "c": 0}, p={"k": 1_800_000, "p": 0, "f": 200_000, "c": 0}),
], ids=str)
def test_what_an_app_sends_is_stored_as_it_came(api, share, dish):
    published = share(dish)

    assert published.status_code == 200
    assert api.get(f"/v1/recipe-share/{published.json()['token']}", headers={}).json() == {"v": 1, "d": [dish]}


def test_the_largest_share_of_an_app_fits(share):
    assert share(*[LONGEST] * 15).status_code == 200


@pytest.mark.parametrize("limit, wrong", [
    (100_000, lambda x: ingredient_with(p={**PER_100G, "k": x})),
    (10_000, lambda x: ingredient_with(p={**PER_100G, "p": x})),
    (10_000, lambda x: ingredient_with(p={**PER_100G, "f": x})),
    (10_000, lambda x: ingredient_with(p={**PER_100G, "c": x})),
    (100_000, lambda x: ingredient_with(g=x)),
    (1_000_000_000, lambda x: dish_with(p={**PER_100G, "k": x})),
    (1_000_000_000, lambda x: dish_with(p={**PER_100G, "c": x})),
    (10_000_000, lambda x: dish_with(raw=x)),
    (10_000_000, lambda x: dish_with(ck=x)),
    (10_000_000, lambda x: dish_with(t={**PER_100G, "k": x})),
    (10_000_000, lambda x: dish_with(t={**PER_100G, "p": x})),
])
def test_a_number_has_a_limit_and_a_type(share, limit, wrong):
    assert share(wrong(limit)).status_code == 200
    for value in (limit + 1, -limit - 1, "5", True, [5], {"a": 5}):
        refused = share(wrong(value))
        assert refused.status_code == 400
        assert refused.json() == {"error": "invalid_payload"}


def nested(levels):
    return "[" * levels + "]" * levels


@pytest.mark.parametrize("body", [
    '{"v":1,"d":[{"raw":NaN}]}', '{"v":1,"d":[{"raw":-Infinity}]}', '{"v":1,"d":[{"raw":1e999}]}',
    '{"v":1,"d":[{"note":NaN}]}', '{"v":1,"d":[{"note":[1e999]}]}',
    '{"v":1,"d":[{"note":%s}]}' % nested(50), '{"v":1,"d":%s}' % nested(100_000),
    '{"v":1,"d":[{"raw":%s}]}' % ("9" * 5000),
    '{"v":1,"d":[]}', '{"v":1,"d":{}}', '{"v":1,"d":[1]}', '{"v":1,"d":[[]]}', '{"v":1,"d":[null]}', '{"v":1}',
    '{"v":1,"d":[{"t":5}]}', '{"v":1,"d":[{"p":[]}]}', '{"v":1,"d":[{"ing":{}}]}', '{"v":1,"d":[{"ing":[7]}]}',
    r'{"v":1,"d":[{"n":"a\u0000b"}]}', r'{"v":1,"d":[{"a\u0000b":1}]}', r'{"v":1,"d":[{"n":"\ud800"}]}',
    '{"v":1,"d":[{}]', "", "[]", "null", b"\xff\xfe\x00", json.dumps({"v": 1, "d": [DISH] * 16}),
], ids=lambda body: str(body)[:40])
def test_what_no_app_can_open_is_refused(db, share, body):
    refused = share(content=body)

    assert refused.status_code == 400
    assert refused.json() == {"error": "invalid_payload"}
    assert db.shares == {}


def test_a_version_we_do_not_know(share):
    refused = share(json={"v": 2, "d": [DISH]})
    assert (refused.status_code, refused.json()) == (400, {"error": "unsupported_version"})


class Upload:
    """A request body that counts how much of it was read."""

    def __init__(self, size, chunk=b"\xff\xd8\xff" + b"x" * 65533):
        self.chunks = [chunk] * (size // len(chunk) + 1)
        self.read = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += len(chunk)
            yield chunk


@pytest.mark.parametrize("path, limit, error", [
    ("/v1/recipe-share", MB, "payload_too_large"),
    ("/v1/recipe-image", 5 * MB, "invalid_size"),
])
class TestSize:
    def test_too_much_is_refused_while_it_comes(self, api, db, signed_in, path, limit, error):
        body = Upload(limit * 4)
        refused = api.post(path, headers=signed_in("ann"), content=body)

        assert refused.status_code == 413
        assert refused.json() == {"error": error}
        assert limit < body.read <= limit + 65536

    def test_a_declared_size_is_refused_before_it_comes(self, api, db, signed_in, path, limit, error):
        body = Upload(limit * 4)
        refused = api.post(path, headers={**signed_in("ann"), "Content-Length": str(limit + 1)}, content=body)

        assert refused.status_code == 413
        assert refused.json() == {"error": error}
        assert body.read == 0

    def test_nothing_is_read_without_a_valid_token(self, api, signed_in, path, limit, error):
        for headers in ({}, signed_in("bad")):
            body = Upload(limit * 4)
            assert api.post(path, headers=headers, content=body).status_code == 401
            assert body.read == 0


def test_a_photo_at_the_limit_is_stored(api, signed_in, tmp_path, monkeypatch):
    monkeypatch.setattr(main.recipe_images, "_dir", tmp_path)
    photo = b"\xff\xd8\xff" + b"x" * (5 * MB - 3)

    assert api.post("/v1/recipe-image", headers=signed_in("ann"), content=photo).status_code == 200
    assert api.post("/v1/recipe-image", headers=signed_in("ann"), content=photo + b"x").status_code == 413
    assert api.post("/v1/recipe-image", headers=signed_in("ann"), content=b"").json() == {"error": "invalid_size"}
