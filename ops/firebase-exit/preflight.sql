-- Read-only questions for the live database, before 0002 to 0004. Nothing here writes, and no value of a user is shown.
--   docker exec -i <postgres container> sh -c 'psql -X -U "$POSTGRES_USER" -d <database>' < preflight.sql
-- Go on when "rows" is 0 on every line of the second table. What to do otherwise stands beside each rule at the end.
\set ON_ERROR_STOP on
\pset footer off
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '30s';

\echo == 1. the server, and who the service is. Run this as the role of DATABASE_URL, or look for its line.
SELECT current_setting('server_version') AS version, datcollate AS collation, pg_size_pretty(pg_database_size(oid)) AS size
FROM pg_database WHERE datname = current_database();
SELECT current_user AS i_am, rolsuper AS superuser, oid = 10 AS server_was_made_with_it FROM pg_roles WHERE rolname = current_user;
SELECT rolname AS role, rolsuper AS superuser, rolcreaterole AS creates_roles, rolbypassrls AS bypasses_rls,
       (SELECT string_agg(g.rolname, ' ' ORDER BY g.rolname) FROM pg_auth_members x JOIN pg_roles g ON g.oid = x.roleid
        WHERE x.member = r.oid) AS member_of,
       (SELECT count(*) FROM pg_stat_activity a WHERE a.usename = rolname AND a.datname = current_database()) AS connections
FROM pg_roles r WHERE rolcanlogin ORDER BY 1;
SELECT relname AS table, pg_get_userbyid(relowner) AS owner FROM pg_class
WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm', 'S', 'f') ORDER BY 1;
\echo Things the baseline does not have. Every line stops the adoption (app.migrate adopt).
SELECT 'row security' AS what, relname AS name FROM pg_class WHERE relnamespace = 'public'::regnamespace AND (relrowsecurity OR relforcerowsecurity)
UNION ALL SELECT 'unlogged table', relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND relpersistence = 'u'
UNION ALL SELECT 'rule', c.relname || '.' || r.rulename FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
    WHERE c.relnamespace = 'public'::regnamespace AND r.rulename <> '_RETURN'
UNION ALL SELECT 'collation', c.relname || '.' || a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_collation l ON l.oid = a.attcollation
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped AND l.collname <> 'default'
UNION ALL SELECT 'type', typname FROM pg_type WHERE typnamespace = 'public'::regnamespace AND typtype IN ('e', 'd', 'r')
UNION ALL SELECT 'schema', nspname FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') AND nspname NOT LIKE 'pg\_%'
UNION ALL SELECT 'extension', extname FROM pg_extension WHERE extname <> 'plpgsql'
UNION ALL SELECT 'other table, view or function', relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm', 'f')
    AND relname NOT IN ('products', 'gemini_queries', 'recipe_shares', 'recipe_images', 'schema_migrations')
UNION ALL SELECT 'other table, view or function', proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace
ORDER BY 1, 2;

\echo == 2. rows that a new rule would refuse
WITH broken (rule, rows) AS (
    SELECT 'products.source is null', count(*) FROM products WHERE source IS NULL
    UNION ALL SELECT 'products.fetched_at is null', count(*) FROM products WHERE fetched_at IS NULL
    UNION ALL SELECT 'products.updated_at is null', count(*) FROM products WHERE updated_at IS NULL
    UNION ALL SELECT 'products_slug_check', count(*) FROM products WHERE NOT (
        slug ~ '^((zakaz|silpo|varus|off):[A-Za-z0-9-]{1,64}|gemini-[^][:space:][:cntrl:]/\\?#%]+)$' AND char_length(slug) <= 1000)
    UNION ALL SELECT 'products_source_check', count(*) FROM products
        WHERE source NOT IN ('zakaz', 'silpo', 'varus', 'off', 'gemini', 'unknown')
    UNION ALL SELECT 'products_barcode_check', count(*) FROM products WHERE barcode !~ '^[A-Za-z0-9-]{1,64}$'
    UNION ALL SELECT 'products_kcal_check', count(*) FROM products WHERE kcal NOT BETWEEN 0 AND 1200
    UNION ALL SELECT 'products_macros_check', count(*) FROM products
        WHERE protein NOT BETWEEN 0 AND 101.5 OR fat NOT BETWEEN 0 AND 101.5 OR carbs NOT BETWEEN 0 AND 101.5
    UNION ALL SELECT 'products_macros_sum_check', count(*) FROM products
        WHERE coalesce(protein, 0) + coalesce(fat, 0) + coalesce(carbs, 0) > 101.5
    UNION ALL SELECT 'products_default_serving_g_check', count(*) FROM products
        WHERE NOT (default_serving_g > 0 AND default_serving_g <= 99999)
    UNION ALL SELECT 'products_package_g_check', count(*) FROM products WHERE NOT (package_g > 0 AND package_g <= 99999)
    UNION ALL SELECT 'gemini_queries.created_at is null', count(*) FROM gemini_queries WHERE created_at IS NULL
    UNION ALL SELECT 'gemini_queries_query_norm_check', count(*) FROM gemini_queries WHERE char_length(query_norm) NOT BETWEEN 1 AND 500
    UNION ALL SELECT 'recipe_shares.created_at is null', count(*) FROM recipe_shares WHERE created_at IS NULL
    UNION ALL SELECT 'recipe_shares_payload_check', count(*) FROM recipe_shares WHERE octet_length(payload::text) > 2 * 1024 * 1024
    UNION ALL SELECT 'recipe_images.created_at is null', count(*) FROM recipe_images WHERE created_at IS NULL
    UNION ALL SELECT 'recipe_images_id_check', count(*) FROM recipe_images WHERE id !~ '^[A-Za-z0-9_-]{1,64}$'
) SELECT * FROM broken ORDER BY rows DESC, rule;

\echo == 3. what 0002 rewrites
SELECT count(*) FILTER (WHERE barcode ~ '^[0-9]{1,13}$') AS barcodes_to_pad,
       count(*) FILTER (WHERE barcode !~ '^[0-9]+$') AS shop_codes,
       count(*) FILTER (WHERE barcode ~ '^[0-9]{15,}$') AS longer_than_a_barcode,
       count(*) FILTER (WHERE unit IS NOT NULL AND is_liquid IS NULL) AS liquid_only_in_unit,
       count(*) FILTER (WHERE is_liquid <> (lower(btrim(unit)) IN ('мл', 'ml', 'л', 'l'))) AS unit_contradicts
FROM products;
-- Another unit than мл ml л l г g гр кг kg is dropped by 0002; look at it first.
SELECT unit, is_liquid, count(*) FROM products GROUP BY 1, 2 ORDER BY 3 DESC;

\echo == 4. size, age and use
SELECT relname AS table, n_live_tup AS rows, pg_size_pretty(pg_total_relation_size(relid)) AS size, seq_scan, idx_scan
FROM pg_stat_user_tables ORDER BY 1;
SELECT indexrelname AS index, idx_scan AS scans, pg_size_pretty(pg_relation_size(indexrelid)) AS size FROM pg_stat_user_indexes ORDER BY 1;
SELECT count(*) AS questions, count(*) FILTER (WHERE NOT found) AS misses,
       count(*) FILTER (WHERE NOT found AND created_at < now() - interval '1 day') AS misses_of_no_use,
       count(*) FILTER (WHERE found AND NOT EXISTS (SELECT FROM products p WHERE p.slug = q.slug)) AS answers_without_a_product
FROM gemini_queries q;
SELECT count(*) AS shares, max(octet_length(payload::text)) AS largest_bytes, count(DISTINCT owner_uid) AS owners FROM recipe_shares;
SELECT count(*) AS photos, count(DISTINCT owner_uid) AS owners, pg_size_pretty(sum(size_bytes)) AS size FROM recipe_images;
ROLLBACK;

-- When a rule has rows:
--   numbers     The service already treats such a product as one without numbers, so write that down:
--               UPDATE products SET kcal = NULL, protein = NULL, fat = NULL, carbs = NULL WHERE <the condition above>;
--   serving or package   UPDATE products SET default_serving_g = NULL (or package_g) WHERE <the condition above>;
--   source      Look at the rows: SELECT source, count(*) FROM products GROUP BY 1. 'tk' is the shop dropped in July 2026.
--   slug        Look at the rows. A slug may be the address of a photo in somebody's diary: do not delete it, widen the
--               rule before the file is applied, and foods_catalog_slug_check with it.
--   created_at  UPDATE ... SET created_at = now() WHERE created_at IS NULL;
--   questions   DELETE FROM gemini_queries WHERE char_length(query_norm) > 500;   it is only a memory
