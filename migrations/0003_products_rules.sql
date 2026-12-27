-- What a product can be. The limits are those of app/nutrition.py or wider, so the previous image writes nothing that is
-- refused except nonsense, and a refused product is only not remembered: the lookup still answers.
-- Every number has an upper limit because NaN is larger than all of them.
-- NOT NULL stays off name and the numbers: an upsert says "nothing new" with NULL, and Postgres checks the new row before
-- it looks for the old one.

ALTER TABLE products
    ALTER COLUMN source SET NOT NULL,
    ALTER COLUMN fetched_at SET NOT NULL,
    ALTER COLUMN updated_at SET NOT NULL,  -- "newest first" puts NULL before everything
    -- The same shapes as foods.catalog_slug: what the catalogue has, a user can save.
    ADD CONSTRAINT products_slug_check CHECK (
        slug ~ '^((zakaz|silpo|varus|off):[A-Za-z0-9-]{1,64}|gemini-[^][:space:][:cntrl:]/\\?#%]+)$'
        AND char_length(slug) <= 1000),
    ADD CONSTRAINT products_source_check CHECK (source IN ('zakaz', 'silpo', 'varus', 'off', 'gemini', 'unknown')),
    -- GTIN-14, or the own code of a shop: novus02860414000000.
    ADD CONSTRAINT products_barcode_check CHECK (barcode ~ '^[A-Za-z0-9-]{1,64}$'),
    ADD CONSTRAINT products_kcal_check CHECK (kcal BETWEEN 0 AND 1200),
    ADD CONSTRAINT products_macros_check CHECK (
        protein BETWEEN 0 AND 101.5 AND fat BETWEEN 0 AND 101.5 AND carbs BETWEEN 0 AND 101.5),
    ADD CONSTRAINT products_macros_sum_check CHECK (
        coalesce(protein, 0) + coalesce(fat, 0) + coalesce(carbs, 0) <= 101.5),
    ADD CONSTRAINT products_default_serving_g_check CHECK (default_serving_g > 0 AND default_serving_g <= 99999),
    ADD CONSTRAINT products_package_g_check CHECK (package_g > 0 AND package_g <= 99999);
