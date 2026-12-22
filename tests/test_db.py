"""app.db against a real Postgres (test.sh starts one)."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from app.db import Database

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")


def with_database(scenario):
    """Runs `scenario(db)` on an empty schema."""

    async def run():
        conn = await asyncpg.connect(DSN)
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await conn.close()
        db = Database(DSN, timeout=5)
        await db.connect()
        try:
            return await scenario(db)
        finally:
            await db.close()

    return asyncio.run(run())


def test_the_schema_can_be_applied_twice():
    async def scenario(db):
        again = Database(DSN, timeout=5)
        await again.connect()
        await again.close()
        return await db.count()

    assert with_database(scenario) == {"products": 0, "with_barcode": 0}


def test_an_upsert_keeps_what_the_new_record_lacks():
    async def scenario(db):
        await db.upsert_product("zakaz:1", "Сир", "Ферма", 117, 18, 5, 0, barcode="00000000000001", source="zakaz")
        return await db.upsert_product("zakaz:1", "Сир новий", None, 153, None, 9, 0)

    row = with_database(scenario)
    assert (row["name"], row["brand"], row["kcal"], row["protein"], row["fat"]) == ("Сир новий", "Ферма", 153, 18, 9)


def test_a_barcode_is_found_with_and_without_padding():
    async def scenario(db):
        await db.upsert_product("off:1", "Nutella", None, 539, 6, 31, 57, barcode="03017620422003")
        return [await db.get_product_by_barcode(code) for code in ("3017620422003", "03017620422003", "42")]

    short, padded, other = with_database(scenario)
    assert short["slug"] == padded["slug"] == "off:1"
    assert other is None


def test_expired_shares_are_purged():
    async def scenario(db):
        now = datetime.now(timezone.utc)
        await db.create_share("old", "ann", 1, '{"v":1,"d":[]}', now - timedelta(days=1))
        await db.create_share("new", "ann", 1, '{"v":1,"d":[]}', now + timedelta(days=1))
        purged = await db.delete_expired_shares()
        return purged, await db.get_share("old"), await db.get_share("new")

    purged, old, new = with_database(scenario)
    assert (purged, old, new["owner_uid"]) == (1, None, "ann")


def test_products_of_the_wanted_sources_are_found_by_barcode_newest_first():
    async def scenario(db):
        await db.upsert_product("zakaz:1", "Стара", None, 52, 3, 2, 5, barcode="4820000000017", source="zakaz")
        await db.upsert_product("silpo:1", "Нова", None, 52, 3, 2, 5, barcode="04820000000017", source="silpo")
        await db.upsert_product("gemini-1", "Інша", None, 52, 3, 2, 5, barcode="04820000000017", source="gemini")
        await db.upsert_product("zakaz:2", "Без коду", None, 52, 3, 2, 5, source="zakaz")
        return [
            [row["slug"] for row in await db.get_products_by_barcode(code, ["zakaz", "silpo"])]
            for code in ("04820000000017", "4820000000017", "42")
        ]

    assert with_database(scenario) == [["silpo:1", "zakaz:1"], ["silpo:1", "zakaz:1"], []]


def test_a_product_is_found_by_any_of_its_barcodes():
    async def scenario(db):
        codes = ["04820000000024", "03017620422003"]
        await db.upsert_product("silpo:1", "Кефір", None, 41, 3, 1, 5, barcode=codes[0], barcodes=codes, source="silpo")
        kept = await db.upsert_product("silpo:1", "Кефір", None, 42, 3, 1, 5, source="silpo")
        found = [await db.get_products_by_barcode(code, ["silpo"]) for code in (*codes, "04820000000017")]
        return kept["barcodes"] == codes, [[row["slug"] for row in rows] for rows in found]

    assert with_database(scenario) == (True, [["silpo:1"], ["silpo:1"], []])


def test_the_pack_size_is_kept():
    async def scenario(db):
        await db.upsert_product("zakaz:1", "Сік", None, 45, 0, 0, 11, source="zakaz", package_g=500)
        return await db.upsert_product("zakaz:1", "Сік", None, 45, 0, 0, 11, source="zakaz")

    assert with_database(scenario)["package_g"] == 500


def test_photos_of_a_user_are_listed_and_deleted():
    async def scenario(db):
        for image_id, owner in (("a1", "ann"), ("a2", "ann"), ("b1", "bob")):
            await db.create_recipe_image(image_id, owner, 5)
        mine = await db.recipe_images_of_owner("ann")
        await db.create_recipe_image("a3", "ann", 5)
        await db.delete_recipe_images(mine)
        await db.delete_recipe_images([])
        return sorted(mine), await db.recipe_images_of_owner("ann"), await db.recipe_images_of_owner("bob")

    assert with_database(scenario) == (["a1", "a2"], ["a3"], ["b1"])
