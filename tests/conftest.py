import asyncio
import json
import os
import time
from datetime import datetime, timezone

os.environ["DATABASE_URL"] = "postgresql://unused.invalid/none"
os.environ["ADMIN_TOKEN"] = "test-admin"
os.environ["GEMINI_API_KEY"] = ""

import httpx
import pytest

from accounts import fake, in_database, template  # noqa: F401
from app import main
from app.db import DatabaseUnavailable
from app.photos import Photos

ADMIN = {"X-Admin-Token": "test-admin"}


class Upstreams:
    """Fakes every retailer. A request nobody described fails the test: tests never reach the network."""

    def __init__(self):
        self._routes = []
        self.requests = []
        self.unexpected = []

    def on(self, fragment: str, answer, delay: float = 0.0):
        """`answer` is a dict (200 JSON), an int (status), an httpx.Response, an exception or a callable."""
        self._routes.insert(0, (fragment, answer, delay))

    def calls(self, fragment: str = "") -> list:
        return [url for url in self.requests if fragment in url]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        for fragment, answer, delay in self._routes:
            if fragment not in url:
                continue
            if delay:
                await asyncio.sleep(delay)
            if callable(answer):
                answer = answer(request)
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, int):
                return httpx.Response(answer, json={})
            if isinstance(answer, dict):
                return httpx.Response(200, json=answer)
            return answer
        self.unexpected.append(url)
        raise httpx.ConnectError("nobody described this request")


class FakeDatabase:
    """The methods of app.db.Database, in memory. `down = True` makes every call fail like an outage."""

    FIELDS = ("name", "brand", "kcal", "protein", "fat", "carbs", "barcode", "is_liquid", "source",
              "default_serving_g", "serving_name", "emoji", "image_url", "barcodes", "package_g")

    def __init__(self):
        self.down = False
        self.products = {}
        self.aliases = {}
        self.shares = {}
        self.recipe_images = {}
        self.emoji_picks = {}
        self.moved = set()

    def _check(self):
        if self.down:
            raise DatabaseUnavailable("database is down")

    async def count(self):
        self._check()
        return {"products": len(self.products), "with_barcode": 0}

    async def get_product(self, slug):
        self._check()
        row = self.products.get(slug)
        return dict(row) if row else None

    async def get_product_by_barcode(self, barcode):
        self._check()
        wanted = barcode.lstrip("0")
        for row in reversed(list(self.products.values())):
            if (row.get("barcode") or "").lstrip("0") == wanted:
                return dict(row)
        return None

    async def get_products_by_barcode(self, barcode, sources):
        self._check()
        wanted = barcode.lstrip("0")
        return [
            dict(row) for row in reversed(list(self.products.values()))
            if ((row.get("barcode") or "").lstrip("0") == wanted or barcode in (row.get("barcodes") or []))
            and row.get("source") in sources
        ]

    async def upsert_product(self, slug, name, brand, kcal, protein, fat, carbs, **extra):
        self._check()
        new = dict(name=name, brand=brand, kcal=kcal, protein=protein, fat=fat, carbs=carbs, **extra)
        row = self.products.pop(slug, None) or {"slug": slug, **dict.fromkeys(self.FIELDS)}
        row.update({k: v for k, v in new.items() if v is not None})
        self.products[slug] = row
        return dict(row)

    async def get_query_alias(self, query_norm):
        self._check()
        row = self.aliases.get(query_norm)
        return dict(row) if row else None

    async def set_query_alias(self, query_norm, slug, found):
        self._check()
        self.aliases[query_norm] = {"slug": slug, "found": found, "created_at": datetime.now(timezone.utc)}

    async def get_emoji_pick(self, question_key):
        self._check()
        row = self.emoji_picks.get(question_key)
        return dict(row) if row else None

    async def set_emoji_pick(self, question_key, emoji, prompt_version):
        self._check()
        self.emoji_picks[question_key] = {"emoji": emoji, "prompt_version": prompt_version}

    async def create_share(self, token, owner_uid, v, payload_json, expires_at):
        self._check()
        self.shares[token] = {
            "token": token, "owner_uid": owner_uid, "v": v, "payload": payload_json, "expires_at": expires_at,
        }

    async def get_share(self, token):
        self._check()
        row = self.shares.get(token)
        return row and {field: row[field] for field in ("token", "v", "payload", "expires_at")}

    async def delete_shares_for_owner(self, owner_uid):
        self._check()
        mine = [t for t, s in self.shares.items() if s["owner_uid"] == owner_uid]
        for token in mine:
            del self.shares[token]
        return len(mine)

    async def create_recipe_image(self, image_id, owner_uid, size_bytes):
        self._check()
        self.recipe_images[image_id] = {"owner_uid": owner_uid, "size_bytes": size_bytes}

    async def recipe_image_exists(self, image_id):
        self._check()
        return image_id in self.recipe_images

    async def count_recipe_images_for_owner(self, owner_uid):
        self._check()
        return sum(1 for i in self.recipe_images.values() if i["owner_uid"] == owner_uid)

    async def delete_recipe_image(self, image_id, owner_uid):
        self._check()
        if self.recipe_images.get(image_id, {}).get("owner_uid") != owner_uid:
            return False
        del self.recipe_images[image_id]
        return True

    async def delete_recipe_images_of_owner(self, owner_uid):
        self._check()
        mine = [i for i, row in self.recipe_images.items() if row["owner_uid"] == owner_uid]
        for image_id in mine:
            del self.recipe_images[image_id]
        return mine

    async def recipe_image_ids(self):
        self._check()
        return set(self.recipe_images)

    async def erase_trial_copy(self, uid):
        self._check()
        return []

    async def has_moved(self, uid):
        self._check()
        return uid in self.moved


class FakeGemini:
    """Answers by exact query or barcode; anything else is `found: false`. An exception as answer is raised.

    To app/emoji.py it answers by the whole text of a question: `picks[text]` is an emoji or None, which it puts into the
    form, a dict, which it sends as it is, or an exception, which it raises. A question that is not in `picks` gets
    "none". In a test that described any question it also fails that test afterwards (`every_question_was_described`):
    such a test is about the emoji, and a question written another way than it expects must not pass as "none"."""

    undescribed = []  # of every FakeGemini of the test that runs

    def __init__(self):
        self.enabled = True
        self.answers = {}
        self.picks = {}
        self.delay = 0.0
        self.pick_delay = 0.0
        self.calls = []
        self.questions = []

    async def _answer(self, query):
        self.calls.append(query)
        if self.delay:
            await asyncio.sleep(self.delay)
        answer = self.answers.get(query, {"found": False})
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    async def lookup(self, query):
        return await self._answer(query)

    async def lookup_barcode(self, ean):
        return await self._answer(ean)

    async def emoji_answer(self, question):
        self.questions.append(question)
        if self.pick_delay:
            await asyncio.sleep(self.pick_delay)
        if self.picks and question not in self.picks:
            self.undescribed.append(question)
        answer = self.picks.get(question)
        if isinstance(answer, Exception):
            raise answer
        return as_json(answer if isinstance(answer, dict) else {"what": "something", "emoji": answer})


class Api:
    """Calls the app in process. Requests carry the admin token unless `headers` says otherwise."""

    def run(self, scenario):
        """Runs `scenario(client)`, for requests that overlap or follow each other in one running service."""

        async def call():
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api.test", headers=ADMIN) as client:
                return await scenario(client)

        return asyncio.run(call())

    def request(self, method, path, headers=None, **kwargs):
        async def call():
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
                return await client.request(method, path, headers=ADMIN if headers is None else headers, **kwargs)

        return asyncio.run(call())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)


@pytest.fixture
def upstreams(monkeypatch):
    fake = Upstreams()
    fake.on("varus.ua", varus_answer())  # only the new contract asks it, so most tests do not mention it
    for source in (main.zakaz, main.silpo, main.varus, main.off, main.images):
        real = source._client
        monkeypatch.setattr(
            source,
            "_client",
            httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url=real.base_url, headers=real.headers),
        )
    yield fake
    # Requests run side by side and some answers are not waited for, so a failure inside one could go unseen.
    assert fake.unexpected == [], "requests nobody described"


@pytest.fixture
def db(monkeypatch):
    fake = FakeDatabase()
    for owner in (main, main.lookup, main.picker):
        monkeypatch.setattr(owner, "db", fake)
    return fake


@pytest.fixture(autouse=True)
def every_question_was_described():
    FakeGemini.undescribed.clear()
    yield
    assert FakeGemini.undescribed == [], "questions about an emoji that no test described"


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    for owner in (main, main.lookup, main.picker):
        monkeypatch.setattr(owner, "gemini", fake)
    return fake


@pytest.fixture
def api(upstreams, db, gemini):
    return Api()


@pytest.fixture
def photo_folder(tmp_path, monkeypatch):
    photos = Photos(tmp_path)
    photos.prepare()
    monkeypatch.setattr(main, "photos", photos)
    monkeypatch.setattr(main.server, "photos", photos)
    return tmp_path


@pytest.fixture
def limits(monkeypatch):
    """Shortens the time limits: `limits(source=0.1, search=0.3)`, in seconds."""

    def shorten(**seconds):
        for name, value in seconds.items():
            monkeypatch.setattr(main.settings, f"{name}_timeout_seconds", value)
            if name == "source":
                for client in (main.zakaz, main.silpo, main.varus, main.off):
                    monkeypatch.setattr(client, "_timeout", value)

    return shorten


@pytest.fixture
def signed_in(monkeypatch):
    """Accepts `Bearer <uid>` as that user, without Firebase: `signed_in("ann", seconds_ago=60)`."""
    from firebase_admin import auth as fb_auth

    def verify(token, *args, **kwargs):
        if token == "bad":
            raise ValueError("invalid token")
        uid, _, seconds_ago = token.partition(";")
        return {"uid": uid, "auth_time": int(time.time() - float(seconds_ago or 0))}

    monkeypatch.setattr("app.auth._ensure_app", lambda project_id: None)
    monkeypatch.setattr(fb_auth, "verify_id_token", verify)
    return lambda uid, seconds_ago=0: {"Authorization": f"Bearer {uid};{seconds_ago}" if seconds_ago else f"Bearer {uid}"}


def zakaz_product(ean, title, kcal=None, protein=None, fat=None, carbs=None, brand=None, **extra):
    """One product as stores-api.zakaz.ua describes it; numbers come as text there."""
    text = lambda v: None if v is None else str(v)  # noqa: E731
    return {
        "ean": ean,
        "title": title,
        "producer": {"trademark": brand},
        "unit": "pcs",
        "weight": 0,
        "volume": 0,
        "nutrition_facts": {
            "ingredient_energy": text(kcal),
            "ingredient_protein": text(protein),
            "ingredient_fat": text(fat),
            "ingredient_carbohydrates": text(carbs),
        },
        "img": {},
        **extra,
    }


def silpo_product(pid, title, kcal=None, protein=None, fat=None, carbs=None, brand=None, **extra):
    """One product detail as sf-ecom-api.silpo.ua describes it."""
    values = {"calorie": None if kcal is None else f"{kcal}/{round(kcal * 4.184)}",
              "proteins": protein, "fats": fat, "carbohydrates": carbs}
    attributes = [
        {"attribute": {"key": key}, "value": {"title": str(value)}} for key, value in values.items() if value is not None
    ]
    return {
        "id": pid,
        "title": title,
        "brandTitle": brand,
        "icon": f"{pid}.png",
        "displayRatio": "100г",
        "attributeGroups": [{"key": "nutrient", "attributes": attributes}],
        **extra,
    }


def varus_product(sku, name, kcal=None, protein=None, fat=None, carbs=None, barcode="", brand=None, **extra):
    """One product as varus.ua describes it."""
    text = lambda v, unit: None if v is None else f"{v} {unit}/100г"  # noqa: E731
    source = {
        "sku": sku,
        "name": name,
        "barCode": barcode,
        "brand_data": {"name": brand},
        "energyKcal": text(kcal, "ккал"),
        "protein": text(protein, "г"),
        "fat": text(fat, "г"),
        "carb": text(carbs, "г"),
        "weight": 0,
        "volume": "0",
        "fv_image_timestamp": 1797806314,
        **extra,
    }
    return {key: value for key, value in source.items() if value is not None}


def varus_answer(*products, **extra):
    """An answer of the search of varus.ua."""
    return {
        "timed_out": False,
        "_shards": {"total": 3, "successful": 3, "skipped": 0, "failed": 0},
        "hits": {"total": {"value": len(products)}, "hits": [{"_source": product} for product in products]},
        **extra,
    }


def off_product(name=None, brand=None, kcal=None, protein=None, fat=None, carbs=None, **nutriments):
    facts = {"energy-kcal_100g": kcal, "proteins_100g": protein, "fat_100g": fat, "carbohydrates_100g": carbs}
    return {
        "status": 1,
        "product": {
            "product_name": name,
            "brands": brand,
            "nutrition_data_per": "100g",
            "nutriments": {**{k: v for k, v in facts.items() if v is not None}, **nutriments},
        },
    }


def as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)
