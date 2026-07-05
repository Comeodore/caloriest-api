import logging
from typing import Optional

import asyncpg

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    slug        text PRIMARY KEY,
    name        text,
    brand       text,
    kcal        double precision,
    protein     double precision,
    fat         double precision,
    carbs       double precision,
    barcode     text,
    source      text DEFAULT 'unknown',
    fetched_at  timestamptz DEFAULT now(),
    updated_at  timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_products_barcode ON products (barcode) WHERE barcode IS NOT NULL;

CREATE TABLE IF NOT EXISTS gemini_queries (
    query_norm  text PRIMARY KEY,
    slug        text,
    found       boolean NOT NULL DEFAULT true,
    created_at  timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS recipe_shares (
    token       text PRIMARY KEY,
    owner_uid   text NOT NULL,
    v           int NOT NULL,
    payload     jsonb NOT NULL,
    created_at  timestamptz DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recipe_shares_owner ON recipe_shares (owner_uid);
CREATE INDEX IF NOT EXISTS idx_recipe_shares_expires ON recipe_shares (expires_at);
"""


class Database:
    def __init__(self, dsn: str):
        self._dsn = dsn
        self._pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
        async with self._pool.acquire() as conn:
            await conn.execute(SCHEMA)
            await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS is_liquid boolean")
            await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS unit text")
            await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS default_serving_g double precision")
            await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS serving_name text")
            await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS emoji text")
        logger.info("✅ DB connected + schema ready")

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def get_product(self, slug: str) -> Optional[dict]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM products WHERE slug = $1", slug)
            return dict(row) if row else None

    async def get_by_barcode(self, barcode: str) -> Optional[dict]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM products WHERE barcode = $1", barcode)
            return dict(row) if row else None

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
        unit: Optional[str] = None,
        source: Optional[str] = None,
        default_serving_g: Optional[float] = None,
        serving_name: Optional[str] = None,
        emoji: Optional[str] = None,
    ) -> dict:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO products (slug, name, brand, kcal, protein, fat, carbs, barcode, is_liquid, unit, source, default_serving_g, serving_name, emoji, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, COALESCE($11, 'unknown'), $12, $13, $14, now())
                ON CONFLICT (slug) DO UPDATE SET
                    name      = COALESCE(EXCLUDED.name, products.name),
                    brand     = COALESCE(EXCLUDED.brand, products.brand),
                    kcal      = COALESCE(EXCLUDED.kcal, products.kcal),
                    protein   = COALESCE(EXCLUDED.protein, products.protein),
                    fat       = COALESCE(EXCLUDED.fat, products.fat),
                    carbs     = COALESCE(EXCLUDED.carbs, products.carbs),
                    barcode   = COALESCE(EXCLUDED.barcode, products.barcode),
                    is_liquid = COALESCE(EXCLUDED.is_liquid, products.is_liquid),
                    unit      = COALESCE(EXCLUDED.unit, products.unit),
                    source    = COALESCE(EXCLUDED.source, products.source),
                    default_serving_g = COALESCE(EXCLUDED.default_serving_g, products.default_serving_g),
                    serving_name      = COALESCE(EXCLUDED.serving_name, products.serving_name),
                    emoji             = COALESCE(EXCLUDED.emoji, products.emoji),
                    updated_at = now()
                RETURNING *
                """,
                slug, name, brand, kcal, protein, fat, carbs, barcode, is_liquid, unit, source, default_serving_g, serving_name, emoji,
            )
            return dict(row)

    async def upsert_products_bulk(self, rows: list) -> None:
        if not rows:
            return
        async with self._pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO products (slug, name, brand, kcal, protein, fat, carbs, barcode, is_liquid, unit, source, default_serving_g, serving_name, emoji, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, COALESCE($11, 'unknown'), $12, $13, $14, now())
                ON CONFLICT (slug) DO UPDATE SET
                    name      = COALESCE(EXCLUDED.name, products.name),
                    brand     = COALESCE(EXCLUDED.brand, products.brand),
                    kcal      = COALESCE(EXCLUDED.kcal, products.kcal),
                    protein   = COALESCE(EXCLUDED.protein, products.protein),
                    fat       = COALESCE(EXCLUDED.fat, products.fat),
                    carbs     = COALESCE(EXCLUDED.carbs, products.carbs),
                    barcode   = COALESCE(EXCLUDED.barcode, products.barcode),
                    is_liquid = COALESCE(EXCLUDED.is_liquid, products.is_liquid),
                    unit      = COALESCE(EXCLUDED.unit, products.unit),
                    source    = COALESCE(EXCLUDED.source, products.source),
                    default_serving_g = COALESCE(EXCLUDED.default_serving_g, products.default_serving_g),
                    serving_name      = COALESCE(EXCLUDED.serving_name, products.serving_name),
                    emoji             = COALESCE(EXCLUDED.emoji, products.emoji),
                    updated_at = now()
                """,
                [
                    (
                        r["slug"], r.get("name"), r.get("brand"), r.get("kcal"), r.get("protein"),
                        r.get("fat"), r.get("carbs"), r.get("barcode"), r.get("is_liquid"), r.get("unit"),
                        r.get("source"), r.get("default_serving_g"), r.get("serving_name"), r.get("emoji"),
                    )
                    for r in rows
                ],
            )

    async def get_query_alias(self, query_norm: str) -> Optional[dict]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT slug, found, created_at FROM gemini_queries WHERE query_norm = $1",
                query_norm,
            )
            return dict(row) if row else None

    async def set_query_alias(self, query_norm: str, slug: Optional[str], found: bool) -> None:
        async with self._pool.acquire() as conn:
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

    async def count(self) -> dict:
        async with self._pool.acquire() as conn:
            total = await conn.fetchval("SELECT count(*) FROM products")
            with_bc = await conn.fetchval("SELECT count(*) FROM products WHERE barcode IS NOT NULL")
            return {"products": total, "with_barcode": with_bc}

    async def create_share(self, token: str, owner_uid: str, v: int, payload_json: str, expires_at) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO recipe_shares (token, owner_uid, v, payload, expires_at)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                """,
                token, owner_uid, v, payload_json, expires_at,
            )

    async def get_share(self, token: str) -> Optional[dict]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT token, owner_uid, v, payload, expires_at FROM recipe_shares WHERE token = $1",
                token,
            )
            return dict(row) if row else None

    async def delete_shares_for_owner(self, owner_uid: str) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute("DELETE FROM recipe_shares WHERE owner_uid = $1", owner_uid)
            return int(result.split()[-1]) if result else 0

    async def delete_expired_shares(self) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute("DELETE FROM recipe_shares WHERE expires_at < now()")
            return int(result.split()[-1]) if result else 0
