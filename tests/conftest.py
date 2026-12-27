import asyncio
import os
import uuid
from datetime import datetime, timezone

os.environ["DATABASE_URL"] = "postgresql://unused.invalid/none"
os.environ["ADMIN_TOKEN"] = "test-admin"
os.environ["GEMINI_API_KEY"] = ""

import httpx
import pytest

from accounts import database, fake, in_database, service_pool, template  # noqa: F401
from app import main
from app.db import Database, DatabaseUnavailable
from app.photos import Photos
from app.sessions import Refused, Session, new_token

ADMIN = {"X-Admin-Token": "test-admin"}
APP = {"X-Caloriest-Contract": "3"}
# Of an app that is too old: no contract, and a token that is not of a session.
OLD_BUILD = {"Authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.e30.c2ln"}


class Upstreams:
    """Fakes every retailer. A request nobody described fails the test: tests never reach the network."""

    def __init__(self):
        self._routes = []
        self.requests = []
        self.unexpected = []

    def on(self, fragment: str, answer, delay: float = 0.0):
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
    FIELDS = ("name", "brand", "kcal", "protein", "fat", "carbs", "barcode", "is_liquid", "source",
              "default_serving_g", "serving_name", "image_url", "barcodes", "package_g")

    def __init__(self):
        self.down = False
        self.products = {}
        self.aliases = {}
        self.sessions = {}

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

    async def recipe_image_exists(self, image_id):
        self._check()
        return False

    async def session(self, token):
        self._check()
        if token not in self.sessions:
            raise Refused(401, "invalid_token")
        return self.sessions[token]


class FakeGemini:
    """A query that is not in `answers` is `found: false`."""

    def __init__(self):
        self.enabled = True
        self.answers = {}
        self.delay = 0.0
        self.calls = []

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


class Api:
    """Requests carry the admin token unless `headers` says otherwise."""

    def run(self, scenario):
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


@pytest.fixture
def upstreams(monkeypatch):
    fake = Upstreams()
    fake.on("varus.ua", varus_answer())  # most tests are about the other shops and do not describe it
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
    for owner in (main, main.lookup):
        monkeypatch.setattr(owner, "db", fake)
    return fake


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    for owner in (main, main.lookup):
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


class Phone:
    def __init__(self, client, fake, person):
        self.client, self.fake, self.person = client, fake, person
        self.headers = dict(APP)

    def sheet(self, person=None):
        return dict(zip(("identityToken", "code", "nonce"), self.fake.sheet(person or self.person)))

    async def ask(self, method, path, status, **more):
        answer = await self.client.request(method, path, headers={**self.headers, **more.pop("headers", {})}, **more)
        assert answer.status_code == status, (method, path, answer.status_code, answer.text[:300])
        return answer.json() if answer.content else None

    async def sign_in(self, **more):
        answer = await self.ask("POST", "/v1/session", 200, json={**self.sheet(), "localUser": None, **more})
        self.user, self.token = answer["userId"], answer["token"]
        self.headers["Authorization"] = f"Bearer {self.token}"
        self.epoch = (await self.ask("GET", "/v1/data", 200))["epoch"]
        return answer

    async def change(self, status=200, base=0, **parts):
        body = {"id": str(uuid.uuid4()), "epoch": self.epoch, "baseRevision": base, **parts}
        return await self.ask("POST", "/v1/changes", status, json=body)


@pytest.fixture
def running(in_database, fake, photo_folder, upstreams, gemini, monkeypatch):
    def run(scenario):
        async def go(pool):
            url = database(await pool.fetchval("SELECT current_database()"))
            db = Database(f"{url}?role=caloriest_api", 5)
            await db.connect()
            for owner in (main, main.lookup):
                monkeypatch.setattr(owner, "db", db)
            monkeypatch.setattr(main.server, "pool", await service_pool(url, min_size=1, max_size=4))
            monkeypatch.setattr(main.server, "apple", fake.service())
            transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
                await scenario(lambda person="anna": Phone(client, fake, person), pool)
            await main.server.pool.close()
            await db.close()
        in_database(go)

    return run


@pytest.fixture
def limits(monkeypatch):
    def shorten(**seconds):
        for name, value in seconds.items():
            monkeypatch.setattr(main.settings, f"{name}_timeout_seconds", value)
            if name == "source":
                for client in (main.zakaz, main.silpo, main.varus, main.off):
                    monkeypatch.setattr(client, "_timeout", value)

    return shorten


@pytest.fixture
def signed_in(db):
    def headers(name):
        user = uuid.uuid5(uuid.NAMESPACE_DNS, name)
        token = new_token(user, "a" * 43)
        if name != "bad":
            db.sessions[token] = Session(user, 0)
        return {**APP, "Authorization": f"Bearer {token}"}

    return headers


def zakaz_product(ean, title, kcal=None, protein=None, fat=None, carbs=None, brand=None, **extra):
    """As stores-api.zakaz.ua describes a product: its numbers come as text."""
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
