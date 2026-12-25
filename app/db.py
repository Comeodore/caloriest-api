import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional, Union

import asyncpg

from app.sessions import Session, authenticate
from app.sources import gtin14

logger = logging.getLogger(__name__)

# Out of reach, starting, stopping, or out of connections. Any other error of Postgres is ours.
_OUTAGE = (
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.OperatorInterventionError,
    asyncpg.InsufficientResourcesError,
    asyncpg.LockNotAvailableError,
)


Owner = Union[str, uuid.UUID]  # the Firebase uid of an old build, or the id of an account


def _owner_column(owner: Owner) -> str:
    return "user_id" if isinstance(owner, uuid.UUID) else "owner_uid"


class DatabaseUnavailable(Exception):
    """The database did not answer, or not in time."""


class Database:
    def __init__(self, dsn: str, timeout: float):
        self._dsn = dsn
        self._timeout = timeout
        self._pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
        logger.info("✅ DB connected")

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[asyncpg.Connection]:
        """A connection for one short piece of work, which has the time limit as a whole."""
        try:
            async with asyncio.timeout(self._timeout):
                conn = await self._pool.acquire()
                try:
                    yield conn
                except asyncio.CancelledError:
                    conn.terminate()  # to take it back, the pool would wait for a server that may never answer
                    raise
                finally:
                    await self._pool.release(conn, timeout=self._timeout)
        except _OUTAGE as e:
            raise DatabaseUnavailable(str(e) or type(e).__name__) from e

    async def get_product(self, slug: str) -> Optional[dict]:
        async with self._connection() as conn:
            row = await conn.fetchrow("SELECT * FROM products WHERE slug = $1", slug)
            return dict(row) if row else None

    async def get_product_by_barcode(self, barcode: str) -> Optional[dict]:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM products
                WHERE barcode = $1
                ORDER BY updated_at DESC LIMIT 1
                """,
                gtin14(barcode),
            )
            return dict(row) if row else None

    async def get_products_by_barcode(self, barcode: str, sources: list[str]) -> list[dict]:
        """Every stored product of these sources with this GTIN-14 among its barcodes, the newest first."""
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM products
                WHERE (barcode = $1 OR $1 = ANY(barcodes)) AND source = ANY($2::text[])
                ORDER BY updated_at DESC
                """,
                gtin14(barcode), sources,
            )
            return [dict(row) for row in rows]

    async def upsert_product(
        self,
        slug: str,
        name: Optional[str],
        brand: Optional[str],
        kcal: Optional[float],
        protein: Optional[float],
        fat: Optional[float],
        carbs: Optional[float],
        barcode: Optional[str] = None,
        is_liquid: Optional[bool] = None,
        source: Optional[str] = None,
        default_serving_g: Optional[float] = None,
        serving_name: Optional[str] = None,
        emoji: Optional[str] = None,
        image_url: Optional[str] = None,
        barcodes: Optional[list[str]] = None,
        package_g: Optional[float] = None,
    ) -> dict:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO products (slug, name, brand, kcal, protein, fat, carbs, barcode, is_liquid, source, default_serving_g, serving_name, emoji, image_url, barcodes, package_g, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, COALESCE($10, 'unknown'), $11, $12, $13, $14, $15, $16, now())
                ON CONFLICT (slug) DO UPDATE SET
                    name      = COALESCE(EXCLUDED.name, products.name),
                    brand     = COALESCE(EXCLUDED.brand, products.brand),
                    kcal      = COALESCE(EXCLUDED.kcal, products.kcal),
                    protein   = COALESCE(EXCLUDED.protein, products.protein),
                    fat       = COALESCE(EXCLUDED.fat, products.fat),
                    carbs     = COALESCE(EXCLUDED.carbs, products.carbs),
                    barcode   = COALESCE(EXCLUDED.barcode, products.barcode),
                    is_liquid = COALESCE(EXCLUDED.is_liquid, products.is_liquid),
                    source    = COALESCE(EXCLUDED.source, products.source),
                    default_serving_g = COALESCE(EXCLUDED.default_serving_g, products.default_serving_g),
                    serving_name      = COALESCE(EXCLUDED.serving_name, products.serving_name),
                    emoji             = COALESCE(EXCLUDED.emoji, products.emoji),
                    image_url         = COALESCE(EXCLUDED.image_url, products.image_url),
                    barcodes          = COALESCE(EXCLUDED.barcodes, products.barcodes),
                    package_g         = COALESCE(EXCLUDED.package_g, products.package_g),
                    updated_at = now()
                RETURNING *
                """,
                slug, name, brand, kcal, protein, fat, carbs, gtin14(barcode) or None, is_liquid, source, default_serving_g, serving_name, emoji, image_url, barcodes, package_g,
            )
            return dict(row)

    async def get_query_alias(self, query_norm: str) -> Optional[dict]:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT slug, found, created_at FROM gemini_queries WHERE query_norm = $1",
                query_norm,
            )
            return dict(row) if row else None

    async def set_query_alias(self, query_norm: str, slug: Optional[str], found: bool) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                INSERT INTO gemini_queries (query_norm, slug, found, created_at)
                VALUES ($1, $2, $3, now())
                ON CONFLICT (query_norm) DO UPDATE SET
                    slug = EXCLUDED.slug,
                    found = EXCLUDED.found,
                    created_at = now()
                """,
                query_norm, slug, found,
            )

    async def delete_old_misses(self, days: int) -> int:
        """The questions without an answer that would be asked again anyway."""
        async with self._connection() as conn:
            result = await conn.execute(
                "DELETE FROM gemini_queries WHERE NOT found AND created_at < now() - make_interval(days => $1)", days
            )
            return int(result.split()[-1])

    async def delete_unreachable_answers(self) -> int:
        """The answers of Gemini that nothing leads to any more. Such a row is read only through its remembered question,
        or shown for a product of a user that names it; a question asked again stores its new answer under another slug."""
        async with self._connection() as conn:
            result = await conn.execute(
                """
                DELETE FROM products p WHERE p.source = 'gemini'
                    AND NOT EXISTS (SELECT FROM gemini_queries q WHERE q.slug = p.slug)
                    AND NOT EXISTS (SELECT FROM foods f WHERE f.catalog_slug = p.slug)
                """
            )
            return int(result.split()[-1])

    async def get_emoji_pick(self, question_key: str) -> Optional[dict]:
        """What app/emoji.py was answered to this question, and by which prompt. An emoji of NULL is an answer: none."""
        async with self._connection() as conn:
            row = await conn.fetchrow("SELECT emoji, prompt_version FROM emoji_picks WHERE question_key = $1", question_key)
            return dict(row) if row else None

    async def set_emoji_pick(self, question_key: str, emoji: Optional[str], prompt_version: int) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                INSERT INTO emoji_picks (question_key, emoji, prompt_version, picked_at)
                VALUES ($1, $2, $3, now())
                ON CONFLICT (question_key) DO UPDATE SET
                    emoji = EXCLUDED.emoji,
                    prompt_version = EXCLUDED.prompt_version,
                    picked_at = now()
                """,
                question_key, emoji, prompt_version,
            )

    async def count(self) -> dict:
        async with self._connection() as conn:
            total = await conn.fetchval("SELECT count(*) FROM products")
            with_bc = await conn.fetchval("SELECT count(*) FROM products WHERE barcode IS NOT NULL")
            return {"products": total, "with_barcode": with_bc}

    async def create_share(self, token: str, owner: Owner, v: int, payload_json: str, expires_at) -> None:
        async with self._connection() as conn:
            await conn.execute(
                f"""
                INSERT INTO recipe_shares (token, {_owner_column(owner)}, v, payload, expires_at)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                """,
                token, owner, v, payload_json, expires_at,
            )

    async def get_share(self, token: str) -> Optional[dict]:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT token, v, payload, expires_at FROM recipe_shares WHERE token = $1",
                token,
            )
            return dict(row) if row else None

    async def delete_shares_for_owner(self, owner: Owner) -> int:
        async with self._connection() as conn:
            result = await conn.execute(f"DELETE FROM recipe_shares WHERE {_owner_column(owner)} = $1", owner)
            return int(result.split()[-1]) if result else 0

    async def delete_expired_shares(self) -> int:
        async with self._connection() as conn:
            result = await conn.execute("DELETE FROM recipe_shares WHERE expires_at < now()")
            return int(result.split()[-1]) if result else 0

    async def create_recipe_image(self, image_id: str, owner_uid: str, size_bytes: int) -> None:
        async with self._connection() as conn:
            await conn.execute(
                "INSERT INTO recipe_images (id, owner_uid, size_bytes) VALUES ($1, $2, $3)",
                image_id, owner_uid, size_bytes,
            )

    async def recipe_image_exists(self, image_id: str) -> bool:
        async with self._connection() as conn:
            return await conn.fetchval("SELECT true FROM recipe_images WHERE id = $1", image_id) or False

    async def count_recipe_images_for_owner(self, owner: Owner) -> int:
        async with self._connection() as conn:
            return await conn.fetchval(f"SELECT count(*) FROM recipe_images WHERE {_owner_column(owner)} = $1", owner)

    async def delete_recipe_image(self, image_id: str, owner_uid: str) -> bool:
        async with self._connection() as conn:
            result = await conn.execute(
                "DELETE FROM recipe_images WHERE id = $1 AND owner_uid = $2",
                image_id, owner_uid,
            )
            return bool(result) and int(result.split()[-1]) > 0

    async def delete_recipe_images_of_owner(self, owner: Owner) -> list[str]:
        """The ids of the photos whose rows are gone. All of them or, when one is still shown somewhere, none."""
        async with self._connection() as conn:
            rows = await conn.fetch(f"DELETE FROM recipe_images WHERE {_owner_column(owner)} = $1 RETURNING id", owner)
            return [row["id"] for row in rows]

    async def recipe_image_ids(self) -> set[str]:
        async with self._connection() as conn:
            return {row["id"] for row in await conn.fetch("SELECT id FROM recipe_images")}

    async def session(self, token: str) -> Session:
        """Who is behind a token of ours, for the routes that are not part of the sync."""
        async with self._connection() as conn:
            return await authenticate(conn, token)

    async def has_moved(self, uid: str) -> bool:
        """The data of this user is in Postgres since the import, and only the new app may change it. A trial copy moves nobody."""
        async with self._connection() as conn:
            return await conn.fetchval("SELECT EXISTS (SELECT FROM imported_accounts WHERE firebase_uid = $1 AND NOT trial)", uid)

    async def erase_trial_copy(self, uid: str) -> list[str]:
        """The ids of its photos, whose rows are gone with it."""
        async with self._connection() as conn:
            rows = await conn.fetch(
                "SELECT erase_account(user_id) AS id FROM imported_accounts WHERE firebase_uid = $1 AND trial", uid
            )
            return [row["id"] for row in rows]
