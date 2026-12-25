"""app.db against a real Postgres (test.sh starts one)."""
import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from app import migrate
from app.db import Database

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")


def with_database(scenario):
    """Runs `scenario(db)` on empty tables made by the migrations."""

    async def run():
        conn = await asyncpg.connect(DSN)
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await conn.close()
        await migrate.run("up", DSN)
        db = Database(DSN, timeout=5)
        await db.connect()
        try:
            return await scenario(db)
        finally:
            await db.close()

    return asyncio.run(run())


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
        now, ann = datetime.now(timezone.utc), uuid.uuid4()
        async with db._connection() as conn:
            await conn.execute("INSERT INTO users (id) VALUES ($1)", ann)
        await db.create_share("old", ann, 1, '{"v":1,"d":[]}', now - timedelta(days=1))
        await db.create_share("new", ann, 1, '{"v":1,"d":[]}', now + timedelta(days=1))
        purged = await db.delete_expired_shares()
        return purged, await db.get_share("old"), await db.get_share("new")

    purged, old, new = with_database(scenario)
    assert (purged, old, set(new), new["token"]) == (1, None, {"token", "v", "payload", "expires_at"}, "new")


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


def test_old_questions_without_an_answer_are_deleted():
    async def scenario(db):
        for key, slug, found in (("old miss", None, False), ("old answer", "gemini-a", True)):
            await db.set_query_alias(key, slug, found)
        async with db._connection() as conn:
            await conn.execute("UPDATE gemini_queries SET created_at = now() - interval '2 days'")
        await db.set_query_alias("new miss", None, False)
        deleted = await db.delete_old_misses(1)
        return deleted, [bool(await db.get_query_alias(key)) for key in ("old miss", "old answer", "new miss")]

    assert with_database(scenario) == (1, [False, True, True])


def test_answers_of_gemini_that_nothing_leads_to_are_deleted():
    async def scenario(db):
        user = "00000000-0000-4000-8000-000000000001"
        for slug, source in (("gemini-asked", "gemini"), ("gemini-saved", "gemini"), ("gemini-old", "gemini"), ("zakaz:1", "zakaz")):
            await db.upsert_product(slug, "Сирок", None, 52, 3, 2, 5, source=source)
        await db.set_query_alias("сирок", "gemini-asked", True)
        async with db._connection() as conn:
            await conn.execute("INSERT INTO users (id) VALUES ($1)", user)
            await conn.execute(
                "INSERT INTO foods (user_id, id, in_library, name, kcal_per_100, created_at, catalog_slug) "
                "VALUES ($1, $1, false, 'Сирок', 52, now(), 'gemini-saved')", user)
        deleted = await db.delete_unreachable_answers()
        return deleted, [bool(await db.get_product(slug)) for slug in ("gemini-asked", "gemini-saved", "gemini-old", "zakaz:1")]

    assert with_database(scenario) == (1, [True, True, False, True])


def test_photos_of_a_user_are_deleted_and_named():
    async def scenario(db):
        ann, bob = uuid.uuid4(), uuid.uuid4()
        async with db._connection() as conn:
            await conn.execute("INSERT INTO users (id) VALUES ($1), ($2)", ann, bob)
            for image_id, owner in (("a1", ann), ("a2", ann), ("b1", bob)):
                await conn.execute("INSERT INTO recipe_images (id, user_id, size_bytes) VALUES ($1, $2, 5)", image_id, owner)
        counted = await db.count_recipe_images_for_owner(ann), await db.count_recipe_images_for_owner(bob)
        return counted, sorted(await db.delete_recipe_images_of_owner(ann)), await db.delete_recipe_images_of_owner(ann), await db.recipe_image_ids()

    assert with_database(scenario) == ((2, 1), ["a1", "a2"], [], {"b1"})
