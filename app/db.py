import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import asyncpg

from app.sessions import Session, authenticate
from app.sources import gtin14

logger = logging.getLogger(__name__)

# Any other error of Postgres is a mistake of ours and must not look like an outage.
_OUTAGE = (
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.OperatorInterventionError,
    asyncpg.InsufficientResourcesError,
    asyncpg.LockNotAvailableError,
)


class DatabaseUnavailable(Exception):
    pass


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
        """The time limit is for the whole block, the wait for a connection included."""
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

    async def get_products_by_barcode(self, barcode: str, sources: list[str]) -> list[dict]:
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
        image_url: Optional[str] = None,
        barcodes: Optional[list[str]] = None,
        package_g: Optional[float] = None,
    ) -> dict:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO products (slug, name, brand, kcal, protein, fat, carbs, barcode, is_liquid, source, default_serving_g, serving_name, image_url, barcodes, package_g, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, COALESCE($10, 'unknown'), $11, $12, $13, $14, $15, now())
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
                    image_url         = COALESCE(EXCLUDED.image_url, products.image_url),
                    barcodes          = COALESCE(EXCLUDED.barcodes, products.barcodes),
                    package_g         = COALESCE(EXCLUDED.package_g, products.package_g),
                    updated_at = now()
                RETURNING *
                """,
                slug, name, brand, kcal, protein, fat, carbs, gtin14(barcode) or None, is_liquid, source, default_serving_g, serving_name, image_url, barcodes, package_g,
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
        async with self._connection() as conn:
            result = await conn.execute(
                "DELETE FROM gemini_queries WHERE NOT found AND created_at < now() - make_interval(days => $1)", days
            )
            return int(result.split()[-1])

    async def delete_unreachable_answers(self) -> int:
        """A row of Gemini is read only through its remembered question or for a product of a user that names its slug. Any
        other reader has to be added here, or it loses its rows."""
        async with self._connection() as conn:
            result = await conn.execute(
                """
                DELETE FROM products p WHERE p.source = 'gemini'
                    AND NOT EXISTS (SELECT FROM gemini_queries q WHERE q.slug = p.slug)
                    AND NOT EXISTS (SELECT FROM foods f WHERE f.catalog_slug = p.slug)
                """
            )
            return int(result.split()[-1])

    async def count(self) -> dict:
        async with self._connection() as conn:
            total = await conn.fetchval("SELECT count(*) FROM products")
            with_bc = await conn.fetchval("SELECT count(*) FROM products WHERE barcode IS NOT NULL")
            return {"products": total, "with_barcode": with_bc}

    async def recipe_image_exists(self, image_id: str) -> bool:
        async with self._connection() as conn:
            return await conn.fetchval("SELECT true FROM recipe_images WHERE id = $1", image_id) or False

    async def count_recipe_images_for_owner(self, user_id: uuid.UUID) -> int:
        async with self._connection() as conn:
            return await conn.fetchval("SELECT count(*) FROM recipe_images WHERE user_id = $1", user_id)

    async def recipe_image_ids(self) -> set[str]:
        async with self._connection() as conn:
            return {row["id"] for row in await conn.fetch("SELECT id FROM recipe_images")}

    async def session(self, token: str) -> Session:
        async with self._connection() as conn:
            return await authenticate(conn, token)
