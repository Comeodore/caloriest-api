import asyncio
import copy

import pytest
from google.api_core.exceptions import FailedPrecondition, NotFound, PermissionDenied

from app.config import Settings
from app.emoji_backfill import EmojiBackfiller
from app.firestore_client import FirestoreClient
from app.image_backfill import ImageBackfiller


class Reference:
    def __init__(self, store, path):
        self._store = store
        self.path = path

    @property
    def parent(self):
        return Reference(self._store, self.path.rsplit("/", 1)[0])

    def update(self, fields, option=None):
        self._store.write(self.path, fields, option)


class Snapshot:
    def __init__(self, store, path):
        self.reference = Reference(store, path)
        self.update_time = store.versions[path]
        self._data = copy.deepcopy(store.docs[path])

    def to_dict(self):
        return self._data


class Firestore:
    """Documents by path. Every write moves the version, and a stale one is refused as the server does."""

    def __init__(self):
        self.docs = {}
        self.versions = {}
        self.broken = set()
        self._clock = 0

    def put(self, path, data):
        self._clock += 1
        self.docs[path] = data
        self.versions[path] = self._clock

    def delete(self, path):
        del self.docs[path], self.versions[path]

    def write(self, path, fields, option):
        if path in self.broken:
            raise PermissionDenied(f"no access to {path}")
        if path not in self.docs:
            raise NotFound(f"no document to update: {path}")
        if option is not None and option["last_update_time"] != self.versions[path]:
            raise FailedPrecondition("the stored version does not match the required base version")
        self.put(path, {**self.docs[path], **fields})

    def write_option(self, **option):
        return option

    def collection_group(self, name):
        paths = [path for path in self.docs if path.split("/")[-2] == name]
        store = self

        class Group:
            def stream(self):
                return [Snapshot(store, path) for path in paths]

        return Group()


class Lookups:
    """Stands in for Gemini and for the product table. `during[name]` runs while that lookup is on its way."""

    enabled = True

    def __init__(self):
        self.during = {}

    async def pick_emoji(self, name, brand):
        self.during.get(name, lambda: None)()
        return "🍲"

    async def get_product_by_barcode(self, ean):
        self.during.get(ean, lambda: None)()
        return {"slug": f"zakaz:{ean}", "image_url": "https://img.test/1.jpg"}


EAN = "04820000000017"
PICTURE = f"https://api.test/v1/image/zakaz:{EAN}"


@pytest.fixture
def store():
    return Firestore()


@pytest.fixture
def lookups():
    return Lookups()


def client_for(store):
    client = FirestoreClient()
    client._db = store
    return client


def emoji_job(store, lookups):
    job = EmojiBackfiller(
        client_for(store), lookups, collections=["foods", "ingredients", "dishes", "diary"], delay_seconds=0
    )
    return asyncio.run(job.run())


def image_job(store, lookups):
    job = ImageBackfiller(client_for(store), None, None, lookups, public_base_url="https://api.test", delay_seconds=0)
    return asyncio.run(job.run())


def test_emoji_job_fills_what_is_missing(store, lookups):
    store.put("users/ann/foods/f", {"name": "Борщ", "kcal": 50})
    store.put("users/ann/dishes/d", {"name": "Обід", "ingredients": [{"name": "Буряк", "g": 10}, {"name": "Сіль", "emoji": "🧂"}]})

    summary = emoji_job(store, lookups)

    assert store.docs["users/ann/foods/f"] == {"name": "Борщ", "kcal": 50, "emoji": "🍲"}
    assert store.docs["users/ann/dishes/d"] == {
        "name": "Обід", "emoji": "🍲", "ingredients": [{"name": "Буряк", "g": 10, "emoji": "🍲"}, {"name": "Сіль", "emoji": "🧂"}]
    }
    assert summary["updated"] == {"foods": 1, "ingredients": 0, "dishes": 1, "dish_ingredients": 1, "diary": 0}
    assert (summary["skipped_changed"], summary["errors"]) == (0, 0)


def test_emoji_job_keeps_a_dish_edited_meanwhile(store, lookups):
    path = "users/ann/dishes/d"
    store.put(path, {"name": "Обід", "ingredients": [{"name": "Буряк", "g": 10}]})
    edited = {"name": "Обід", "ingredients": [{"name": "Буряк", "g": 250}, {"name": "Картопля", "g": 100}]}
    lookups.during["Буряк"] = lambda: store.put(path, edited)

    summary = emoji_job(store, lookups)

    assert store.docs[path] == edited
    assert summary["skipped_changed"] == 1
    assert summary["errors"] == 0
    assert not any(summary["updated"].values())


def test_emoji_job_skips_a_food_edited_or_deleted_meanwhile(store, lookups, caplog):
    store.put("users/ann/foods/edited", {"name": "Борщ"})
    store.put("users/ann/foods/deleted", {"name": "Рис"})
    store.put("users/ann/foods/same", {"name": "Сир"})
    lookups.during["Борщ"] = lambda: store.put("users/ann/foods/edited", {"name": "Борщ", "emoji": "🥣"})
    lookups.during["Рис"] = lambda: store.delete("users/ann/foods/deleted")

    summary = emoji_job(store, lookups)

    assert store.docs == {
        "users/ann/foods/edited": {"name": "Борщ", "emoji": "🥣"},
        "users/ann/foods/same": {"name": "Сир", "emoji": "🍲"},
    }
    assert summary["updated"]["foods"] == 1
    assert (summary["skipped_changed"], summary["errors"]) == (2, 0)
    assert [r for r in caplog.records if r.levelname != "INFO"] == []


def test_emoji_job_is_off_without_collections(lookups, monkeypatch):
    """deploy.sh starts a new container beside the running one with this setting."""
    monkeypatch.setenv("BACKFILL_COLLECTIONS", "")
    collections = Settings(database_url="unused").backfill_collections.split(",")
    no_reads = object()

    summary = asyncio.run(EmojiBackfiller(client_for(no_reads), lookups, collections=collections).run())

    assert (summary["status"], summary["scanned"], summary["gemini_calls"]) == ("completed", 0, 0)


def test_image_job_fills_what_is_missing(store, lookups):
    store.put("users/ann/foods/f", {"name": "Сік", "barcode": EAN})
    store.put("users/ann/diary/e", {"name": "Сік", "foodId": "foods/f"})
    store.put("users/ann/dishes/d", {"name": "Обід", "ingredients": [{"name": "Сік", "barcode": EAN, "g": 10}]})

    summary = image_job(store, lookups)

    assert store.docs["users/ann/foods/f"]["imageURL"] == PICTURE
    assert store.docs["users/ann/diary/e"]["imageURL"] == PICTURE
    assert store.docs["users/ann/dishes/d"]["ingredients"] == [{"name": "Сік", "barcode": EAN, "g": 10, "imageURL": PICTURE}]
    assert summary["updated"] == {"foods": 1, "ingredients": 0, "diary": 1, "dish_ingredients": 1}
    assert (summary["skipped_changed"], summary["errors"]) == (0, 0)


def test_image_job_keeps_a_dish_edited_meanwhile(store, lookups):
    path = "users/ann/dishes/d"
    store.put(path, {"name": "Обід", "ingredients": [{"name": "Сік", "barcode": EAN, "g": 10}]})
    edited = {"name": "Обід", "ingredients": [{"name": "Вода", "g": 200}]}
    lookups.during[EAN] = lambda: store.put(path, edited)

    summary = image_job(store, lookups)

    assert store.docs[path] == edited
    assert summary["skipped_changed"] == 1
    assert summary["errors"] == 0
    assert not any(summary["updated"].values())


def test_image_job_skips_documents_deleted_meanwhile(store, lookups):
    store.put("users/ann/foods/f", {"name": "Сік", "barcode": EAN})
    store.put("users/ann/ingredients/i", {"name": "Сік", "barcode": EAN})
    lookups.during[EAN] = lambda: store.delete("users/ann/foods/f")

    summary = image_job(store, lookups)

    assert store.docs == {"users/ann/ingredients/i": {"name": "Сік", "barcode": EAN, "imageURL": PICTURE}}
    assert (summary["skipped_changed"], summary["errors"]) == (1, 0)


@pytest.mark.parametrize("job", [emoji_job, image_job])
def test_a_failed_write_is_an_error_not_an_update(store, lookups, caplog, job):
    path = "users/ann/dishes/d"
    store.put(path, {"name": "Обід", "ingredients": [{"name": "Сік", "barcode": EAN}]})
    store.broken.add(path)

    summary = job(store, lookups)

    assert not any(summary["updated"].values())
    assert (summary["skipped_changed"], summary["errors"]) == (0, 1)
    assert "users/ann" not in caplog.text
