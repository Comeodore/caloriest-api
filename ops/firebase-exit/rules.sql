-- What the database refuses, what it must not refuse, and what is left of an erased user. Run after an import:
--     psql ... -f rules.sql
-- One line for each case; the file ends with an error when one is not ok. Everything is rolled back.
\set ON_ERROR_STOP on
\set QUIET on
\pset footer off
SET client_min_messages = warning;
BEGIN;
CREATE TEMP TABLE checks (n serial, about text, expected text, actual text) ON COMMIT DROP;
CREATE FUNCTION pg_temp.answer(command text) RETURNS text LANGUAGE plpgsql AS $$
DECLARE name text;
BEGIN
    EXECUTE command;
    SET CONSTRAINTS ALL IMMEDIATE;
    RAISE EXCEPTION USING ERRCODE = 'P0099';
EXCEPTION
    WHEN SQLSTATE 'P0099' THEN RETURN 'accepted';
    WHEN integrity_constraint_violation THEN GET STACKED DIAGNOSTICS name = CONSTRAINT_NAME; RETURN name;
END $$;

SELECT u.id AS u1, o.id AS u2, e.id AS entry, e.food_id AS food, r.id AS recipe, x.id AS recipe_entry,
       (SELECT id FROM foods f WHERE f.user_id = o.id AND NOT EXISTS (SELECT FROM foods g WHERE (g.user_id, g.id) = (u.id, f.id)) ORDER BY id LIMIT 1) AS other_food,
       (SELECT day FROM weights w WHERE w.user_id = u.id ORDER BY day LIMIT 1) AS weighed
FROM users u JOIN users o ON o.id <> u.id
JOIN LATERAL (SELECT * FROM diary_entries d WHERE d.user_id = u.id AND food_id IS NOT NULL ORDER BY id LIMIT 1) e ON true
JOIN LATERAL (SELECT * FROM diary_entries d WHERE d.user_id = u.id AND recipe_id IS NOT NULL ORDER BY id LIMIT 1) x ON true
JOIN LATERAL (SELECT * FROM recipes r WHERE r.user_id = u.id ORDER BY id LIMIT 1) r ON true ORDER BY u.id LIMIT 1 \gset

-- An UPDATE of the chosen row of the first user
CREATE TEMP TABLE chosen (name text, id uuid) ON COMMIT DROP;
INSERT INTO chosen VALUES ('user', :'u1'), ('diary_entries', :'entry'), ('foods', :'food'), ('recipes', :'recipe');
CREATE FUNCTION pg_temp.set(target text, change text) RETURNS text LANGUAGE sql AS $$
    SELECT format('UPDATE %I SET %s WHERE user_id = %L', target, change, (SELECT id FROM chosen WHERE name = 'user'))
        || coalesce((SELECT format(' AND id = %L', id) FROM chosen WHERE name = target), '')
$$;

INSERT INTO checks (about, expected, actual) SELECT 'refuses: ' || about, expected, pg_temp.answer(command) FROM (VALUES
    -- relations
    ('an entry of another user''s product', 'diary_entries_food_fkey', pg_temp.set('diary_entries', format('food_id = %L', :'other_food'))),
    ('a recipe row of another user''s product', 'recipe_ingredients_food_fkey',
        format('UPDATE recipe_ingredients SET food_id = %L WHERE (user_id, recipe_id) = (%L, %L)', :'other_food', :'u1', :'recipe')),
    ('an entry of a product and a recipe', 'diary_entries_item_check', pg_temp.set('diary_entries', format('recipe_id = %L', :'recipe'))),
    ('an entry of nothing', 'diary_entries_item_check', pg_temp.set('diary_entries', 'food_id = NULL')),
    ('deleting a product that has entries', 'diary_entries_food_fkey', format('DELETE FROM foods WHERE (user_id, id) = (%L, %L)', :'u1', :'food')),
    ('a second library product with a barcode', 'foods_library_barcode_key',
        format('INSERT INTO foods (user_id, id, in_library, name, barcode, kcal_per_100, created_at) SELECT user_id, gen_random_uuid(), true, ''x'', barcode, 1, now() FROM foods WHERE user_id = %L AND in_library AND barcode IS NOT NULL LIMIT 1', :'u1')),
    ('two rows of a recipe in one place', 'recipe_ingredients_position_key',
        format('INSERT INTO recipe_ingredients SELECT user_id, gen_random_uuid(), recipe_id, food_id, position, grams FROM recipe_ingredients WHERE (user_id, recipe_id) = (%L, %L)', :'u1', :'recipe')),
    ('a recipe with another user''s photo', 'recipes_photo_fkey',
        format('INSERT INTO recipe_images (id, user_id, size_bytes) VALUES (''check'', %L, 1); ', :'u2') || pg_temp.set('recipes', 'photo_id = ''check''')),
    ('deleting a photo that a recipe shows', 'recipes_photo_fkey', 'DELETE FROM recipe_images'),
    ('an ingredient row before its recipe', 'recipe_ingredients_recipe_fkey',
        format('INSERT INTO recipe_ingredients VALUES (%L, gen_random_uuid(), gen_random_uuid(), %L, 0, 10)', :'u1', :'food')),
    ('a second weight of a day', 'weights_pkey', format('INSERT INTO weights VALUES (%L, %L, 70)', :'u1', :'weighed')),
    -- closed sets and "all or none"
    ('an unknown meal', 'diary_entries_meal_check', pg_temp.set('diary_entries', 'meal = ''other''')),
    ('one macro without the others', 'diary_entries_macros_known_check', pg_temp.set('diary_entries', 'fat_g = NULL, protein_g = 1, carbs_g = 1')),
    ('a manual target without its grams', 'profiles_manual_target_check',
        pg_temp.set('profiles', 'manual_kcal = 2000, manual_protein_g = NULL, manual_fat_g = NULL, manual_carbs_g = NULL')),
    ('a plan to keep the weight with a pace', 'profiles_plan_check', pg_temp.set('profiles', 'goal = ''maintain''')),
    ('a Novus shop code as a barcode', 'foods_barcode_check', pg_temp.set('foods', 'barcode = ''novus02860414000000''')),
    ('a picture without a catalogue slug', 'foods_image_check', pg_temp.set('foods', 'has_image = true, catalog_slug = NULL')),
    ('a weight of 20 kg', 'weights_kg_check', format('INSERT INTO weights VALUES (%L, ''1999-01-01'', 20)', :'u1')),
    -- NaN
    ('entry: kcal NaN', 'diary_entries_nutrition_check', format('UPDATE diary_entries SET kcal = ''NaN'' WHERE (user_id, id) = (%L, %L)', :'u1', :'recipe_entry')),
    ('entry: a macro NaN', 'diary_entries_nutrition_check', format('UPDATE diary_entries SET protein_g = ''NaN'', fat_g = 0, carbs_g = 0 WHERE (user_id, id) = (%L, %L)', :'u1', :'recipe_entry')),
    ('entry: grams NaN', 'diary_entries_grams_check', pg_temp.set('diary_entries', 'grams = ''NaN''')),
    ('product: kcal NaN', 'foods_kcal_check', pg_temp.set('foods', 'kcal_per_100 = ''NaN''')),
    ('product: a macro NaN', 'foods_macros_check', pg_temp.set('foods', 'protein_per_100 = ''NaN'', fat_per_100 = 0, carbs_per_100 = 0')),
    ('product: serving NaN', 'foods_serving_g_check', pg_temp.set('foods', 'serving_g = ''NaN''')),
    ('product: pack NaN', 'foods_package_g_check', pg_temp.set('foods', 'package_g = ''NaN''')),
    ('recipe: cooked weight NaN', 'recipes_cooked_weight_g_check', pg_temp.set('recipes', 'cooked_weight_g = ''NaN''')),
    ('recipe row: grams NaN', 'recipe_ingredients_grams_check', pg_temp.set('recipe_ingredients', 'grams = ''NaN''')),
    ('weight NaN', 'weights_kg_check', pg_temp.set('weights', 'kg = ''NaN''')),
    ('daily target: a macro NaN', 'daily_targets_macros_check', format('INSERT INTO daily_targets VALUES (%L, ''2020-01-01'', 2000, ''NaN'', 0, 0)', :'u1')),
    ('manual target: a macro NaN', 'profiles_manual_macros_check',
        pg_temp.set('profiles', 'manual_kcal = 2000, manual_protein_g = ''NaN'', manual_fat_g = 0, manual_carbs_g = 0')),
    -- days and moments
    ('entry: day infinity', 'diary_entries_day_check', pg_temp.set('diary_entries', 'day = ''infinity''')),
    ('entry: day -infinity', 'diary_entries_day_check', pg_temp.set('diary_entries', 'day = ''-infinity''')),
    ('entry: day in 2099', 'diary_entries_day_check', pg_temp.set('diary_entries', 'day = ''2099-01-01''')),
    ('entry: logged at infinity', 'diary_entries_created_at_check', pg_temp.set('diary_entries', 'created_at = ''infinity''')),
    ('weight: day infinity', 'weights_day_check', format('INSERT INTO weights VALUES (%L, ''infinity'', 70)', :'u1')),
    ('weight: day in 2099', 'weights_day_check', format('INSERT INTO weights VALUES (%L, ''2099-01-01'', 70)', :'u1')),
    ('daily target: day infinity', 'daily_targets_first_day_check', format('INSERT INTO daily_targets VALUES (%L, ''infinity'', 2000, 1, 1, 1)', :'u1')),
    ('birthday in 2099', 'profiles_date_of_birth_check', pg_temp.set('profiles', 'date_of_birth = ''2099-01-01''')),
    ('birthday infinity', 'profiles_date_of_birth_check', pg_temp.set('profiles', 'date_of_birth = ''infinity''')),
    ('product: created at infinity', 'foods_created_at_check', pg_temp.set('foods', 'created_at = ''infinity''')),
    ('product: last used at infinity', 'foods_last_used_check', pg_temp.set('foods', 'last_used_in_recipe_at = ''infinity''')),
    ('recipe: created at infinity', 'recipes_created_at_check', pg_temp.set('recipes', 'created_at = ''infinity''')),
    -- texts
    ('product: a name of one space', 'foods_name_check', pg_temp.set('foods', 'name = '' ''')),
    ('product: a name of 5 MB', 'foods_name_check', pg_temp.set('foods', 'name = repeat(''x'', 5000000)')),
    ('product: a brand of one space', 'foods_brand_check', pg_temp.set('foods', 'brand = '' ''')),
    ('product: a brand of 5 MB', 'foods_brand_check', pg_temp.set('foods', 'brand = repeat(''x'', 5000000)')),
    ('product: an emoji of 5 MB', 'foods_emoji_check', pg_temp.set('foods', 'emoji = repeat(''x'', 5000000)')),
    ('product: any text as a slug', 'foods_catalog_slug_check', pg_temp.set('foods', 'catalog_slug = ''anything''')),
    ('product: a path as a slug', 'foods_catalog_slug_check', pg_temp.set('foods', 'catalog_slug = ''../../recipe-image''')),
    ('product: a path in a Gemini slug', 'foods_catalog_slug_check', pg_temp.set('foods', 'catalog_slug = ''gemini-a/../../recipe-image''')),
    ('product: a slug of 5 MB', 'foods_catalog_slug_check', pg_temp.set('foods', 'catalog_slug = ''gemini-'' || repeat(''x'', 5000000)')),
    ('recipe: a name of one space', 'recipes_name_check', pg_temp.set('recipes', 'name = '' ''')),
    ('recipe: a name of 5 MB', 'recipes_name_check', pg_temp.set('recipes', 'name = repeat(''x'', 5000000)')),
    ('recipe: a description of 5 MB', 'recipes_description_check', pg_temp.set('recipes', 'description = repeat(''x'', 5000000)')),
    ('recipe: an emoji of 5 MB', 'recipes_emoji_check', pg_temp.set('recipes', 'emoji = repeat(''x'', 5000000)')),
    ('person: a name of one space', 'profiles_display_name_check', pg_temp.set('profiles', 'display_name = '' ''')),
    ('person: a name of 5 MB', 'profiles_display_name_check', pg_temp.set('profiles', 'display_name = repeat(''x'', 5000000)')),
    -- the rest
    ('a recipe that is saved without ingredients', 'recipes_ingredients_check',
        format('INSERT INTO recipes (user_id, id, in_library, name, created_at) VALUES (%L, gen_random_uuid(), true, ''x'', now())', :'u1')),
    ('a recipe that loses its last ingredient', 'recipes_ingredients_check',
        format('DELETE FROM recipe_ingredients WHERE (user_id, recipe_id) = (%L, %L)', :'u1', :'recipe')),
    ('gaining at 20 percent', 'profiles_pace_percent_check', pg_temp.set('profiles', 'goal = ''gain'', pace_percent = 20')),
    ('1 g of a product with 9,999,999 kcal', 'diary_entries_density_check', pg_temp.set('diary_entries', 'grams = 1, kcal = 9999999')),
    ('1 g of a product with 500 g of protein', 'diary_entries_density_check', pg_temp.set('diary_entries', 'grams = 1, kcal = 1, protein_g = 500, fat_g = 0, carbs_g = 0'))
) t (about, expected, command);

INSERT INTO checks (about, expected, actual) SELECT 'accepts: ' || about, 'accepted', pg_temp.answer(command) FROM (VALUES
    ('the id of another user''s product, as a separate row',
        format('INSERT INTO foods (user_id, id, in_library, name, kcal_per_100, created_at) VALUES (%L, %L, true, ''x'', 1, now())', :'u1', :'other_food')),
    ('swapping the rows of a recipe', format('UPDATE recipe_ingredients SET position = 39 - position WHERE (user_id, recipe_id) = (%L, %L)', :'u1', :'recipe')),
    ('replacing all rows of a recipe', format('DELETE FROM recipe_ingredients WHERE (user_id, recipe_id) = (%1$L, %2$L); INSERT INTO recipe_ingredients VALUES (%1$L, gen_random_uuid(), %2$L, %3$L, 0, 5000)', :'u1', :'recipe', :'food')),
    ('a new recipe and then its row', format('INSERT INTO recipes (user_id, id, in_library, name, created_at) VALUES (%1$L, %2$L, true, ''x'', now()); INSERT INTO recipe_ingredients VALUES (%1$L, gen_random_uuid(), %2$L, %3$L, 39, 1)', :'u1', gen_random_uuid(), :'food')),
    ('deleting a recipe with its rows', format('DELETE FROM diary_entries WHERE (user_id, recipe_id) = (%1$L, %2$L); DELETE FROM recipes WHERE (user_id, id) = (%1$L, %2$L)', :'u1', :'recipe')),
    ('a recipe name of 60 family emoji, 60 characters in Swift', pg_temp.set('recipes', 'name = repeat(U&''\+01F468\200D\+01F469\200D\+01F467\200D\+01F466'', 60)')),
    ('a description of 2000 family emoji', pg_temp.set('recipes', 'description = repeat(U&''\+01F468\200D\+01F469\200D\+01F467\200D\+01F466'', 2000)')),
    ('a product name of 60 family emoji', pg_temp.set('foods', 'name = repeat(U&''\+01F468\200D\+01F469\200D\+01F467\200D\+01F466'', 60)')),
    ('a flag as an emoji', pg_temp.set('foods', 'emoji = U&''\+01F3F4\+0E0067\+0E0062\+0E0065\+0E006E\+0E0067\+0E007F''')),
    ('a Gemini slug in Ukrainian', pg_temp.set('foods', 'catalog_slug = U&''gemini-\043A\0430\0432\0430-2.5''')),
    ('a slug of each shop', pg_temp.set('foods', 'catalog_slug = ''varus:AB-12''')),
    ('the largest amount of the densest product', pg_temp.set('diary_entries', 'grams = 99999, kcal = 9999 * 999.99, protein_g = 999.9 * 999.99, fat_g = 0, carbs_g = 0')),
    ('an entry of a recipe with a far too small cooked weight', format('UPDATE diary_entries SET grams = 10, kcal = 1000000 WHERE (user_id, id) = (%L, %L)', :'u1', :'recipe_entry')),
    ('the largest serving and pack an installed app writes', pg_temp.set('foods', 'serving_g = 99999, package_g = 99999')),
    ('an entry a year ahead', pg_temp.set('diary_entries', 'day = CURRENT_DATE + 366')),
    ('gaining at 15 percent, losing at 20', pg_temp.set('profiles', 'goal = ''gain'', pace_percent = 15') || '; ' || pg_temp.set('profiles', 'goal = ''lose'', pace_percent = 20')),
    ('the smallest and the largest body', pg_temp.set('profiles', 'height_cm = 220, target_weight_kg = 30') || '; ' || pg_temp.set('weights', 'kg = 220')),
    ('the largest daily target', pg_temp.set('profiles', 'manual_kcal = 9999, manual_protein_g = 999.9, manual_fat_g = 999.9, manual_carbs_g = 999.9'))
) t (about, command);

-- Erasure: the tables come from the catalogue, so a new one cannot be forgotten --------------------------------------
DELETE FROM sessions;  -- of a person who is linked since the trial
INSERT INTO sessions VALUES (:'u1', decode(repeat('ab', 32), 'hex')), (:'u2', decode(repeat('cd', 32), 'hex'));
INSERT INTO applied_changes (user_id, change_id, revision) SELECT id, gen_random_uuid(), 2 FROM users;
INSERT INTO daily_targets SELECT id, '2020-01-01', 2000, 1, 1, 1 FROM users;
INSERT INTO recipe_shares (token, user_id, v, payload, expires_at) SELECT 'check' || id, id, 1, '{}', now() FROM users;
INSERT INTO recipe_images (id, user_id, size_bytes) SELECT 'new' || id, id, 1 FROM users;
-- written by the old backend during the switch: only the old owner
INSERT INTO recipe_images (id, owner_uid, size_bytes) SELECT 'old' || user_id, firebase_uid, 1 FROM imported_accounts;
INSERT INTO recipe_shares (token, owner_uid, v, payload, expires_at) SELECT 'old' || user_id, firebase_uid, 1, '{}', now() FROM imported_accounts;
CREATE FUNCTION pg_temp.rows_of(who uuid) RETURNS TABLE (name text, n bigint) LANGUAGE plpgsql AS $$
DECLARE t record;
BEGIN
    FOR t IN SELECT c.table_schema, c.table_name, c.column_name FROM information_schema.columns c
             WHERE c.table_schema NOT LIKE 'pg\_%' AND c.table_schema <> 'information_schema'
               AND (c.column_name = 'user_id' OR (c.table_name, c.column_name) = ('users', 'id'))
               AND c.table_name <> 'deleted_accounts' LOOP
        RETURN QUERY EXECUTE format('SELECT %L::text, count(*) FROM %I.%I WHERE %I = $1', t.table_name, t.table_schema, t.table_name, t.column_name) USING who;
    END LOOP;
END $$;
INSERT INTO checks (about, expected, actual)
SELECT 'tables without an owner', 'account_links deleted_accounts emoji_picks gemini_queries products schema_migrations server_state', string_agg(tablename, ' ' ORDER BY tablename)
FROM pg_tables WHERE schemaname NOT LIKE 'pg\_%' AND schemaname <> 'information_schema' AND tablename NOT IN (SELECT name FROM pg_temp.rows_of(:'u1'));
SELECT claim_old_uploads() AS claimed \gset
INSERT INTO checks (about, expected, actual) SELECT 'old uploads get their new owner', '4', :'claimed';
UPDATE recipe_images SET user_id = NULL WHERE id LIKE 'old%';  -- as if they came after that
CREATE TEMP TABLE before ON COMMIT DROP AS SELECT 'erased' AS who, * FROM pg_temp.rows_of(:'u1') UNION ALL SELECT 'kept', * FROM pg_temp.rows_of(:'u2');
INSERT INTO checks (about, expected, actual)
SELECT 'erasure: owned tables that had rows before it', count(*)::text, count(*) FILTER (WHERE n > 0)::text FROM before WHERE who = 'erased';
CREATE TEMP TABLE his_photos ON COMMIT DROP AS
    SELECT id FROM recipe_images WHERE user_id = :'u1' OR owner_uid = (SELECT firebase_uid FROM imported_accounts WHERE user_id = :'u1');
SELECT firebase_uid AS old_uid FROM imported_accounts WHERE user_id = :'u1' \gset
CREATE TEMP TABLE returned ON COMMIT DROP AS SELECT erase_account(:'u1') AS id;
SET CONSTRAINTS ALL IMMEDIATE;
INSERT INTO checks (about, expected, actual) SELECT 'erasure: returns the ids of all photos, the old uploads too',
    (SELECT string_agg(id, ' ' ORDER BY id) FROM his_photos), (SELECT string_agg(id, ' ' ORDER BY id) FROM returned);
INSERT INTO checks (about, expected, actual) SELECT 'erasure: rows left of the user', '0', sum(n)::text FROM pg_temp.rows_of(:'u1');
INSERT INTO checks (about, expected, actual) SELECT 'erasure: rows left under the old uid', '0',
    ((SELECT count(*) FROM recipe_images WHERE owner_uid = :'old_uid') + (SELECT count(*) FROM recipe_shares WHERE owner_uid = :'old_uid'))::text;
INSERT INTO checks (about, expected, actual)
SELECT 'erasure: rows of the other user', (SELECT sum(n) + 1 FROM before WHERE who = 'kept')::text, sum(n)::text FROM pg_temp.rows_of(:'u2');
INSERT INTO checks (about, expected, actual) SELECT 'erasure: written down', '1', count(*)::text FROM deleted_accounts WHERE user_id = :'u1';

-- Each of the other rules once, on the user who is left.
SELECT :'u2' AS me \gset
DELETE FROM sessions; DELETE FROM applied_changes; DELETE FROM daily_targets; DELETE FROM account_links; DELETE FROM products; DELETE FROM gemini_queries;
INSERT INTO sessions (user_id, token_hash) VALUES (:'me', sha256('one'));
INSERT INTO applied_changes VALUES (:'me', gen_random_uuid(), 1);
INSERT INTO daily_targets VALUES (:'me', '2001-01-01', 2000, 1, 1, 1);
INSERT INTO account_links (source_id, target_id, revision_at_link) VALUES (gen_random_uuid(), :'me', 0);
INSERT INTO products (slug, source) VALUES ('zakaz:rules', 'zakaz');
INSERT INTO gemini_queries (query_norm) VALUES ('rules');
INSERT INTO recipe_images (id, user_id, size_bytes) VALUES ('rules', :'me', 1);
INSERT INTO recipe_shares (token, v, payload, expires_at, user_id) VALUES ('rules', 1, '{}', now(), :'me');
CREATE FUNCTION pg_temp.of_one(target text, change text) RETURNS text LANGUAGE sql AS $$
    SELECT format('UPDATE %I SET %s WHERE ctid = (SELECT min(ctid) FROM %I)', target, change, target) $$;
INSERT INTO checks (about, expected, actual) SELECT 'refuses: a second row with the key of ' || name, name || '_pkey',
    pg_temp.answer(format('INSERT INTO %I SELECT * FROM %I LIMIT 1', name, name))
FROM unnest('{account_links,applied_changes,daily_targets,deleted_accounts,diary_entries,foods,gemini_queries,imported_accounts,products,profiles,recipe_images,recipe_ingredients,recipe_shares,recipes,server_state,sessions,users,weights}'::text[]) name;
INSERT INTO checks (about, expected, actual) SELECT 'refuses: ' || about, expected, pg_temp.answer(command) FROM (VALUES
    ('a link to itself', 'account_links_other_account_check', format('INSERT INTO account_links VALUES (%L, %L, 0)', :'me', :'me')),
    ('two open links to one account', 'account_links_open_key', format('INSERT INTO account_links VALUES (gen_random_uuid(), %L, 0)', :'me')),
    ('two accounts of one Firebase user', 'imported_accounts_firebase_uid_key', 'WITH u AS (INSERT INTO users (id) VALUES (gen_random_uuid()) RETURNING id) INSERT INTO imported_accounts SELECT id, (SELECT min(firebase_uid) FROM imported_accounts), 0 FROM u'),
    ('a second epoch', 'server_state_singleton_check', 'INSERT INTO server_state (singleton) VALUES (false)'),
    ('a token that is not a hash', 'sessions_token_hash_check', pg_temp.of_one('sessions', 'token_hash = ''x''')),
    ('one token for two users', 'sessions_token_hash_key', 'WITH u AS (INSERT INTO users (id) VALUES (gen_random_uuid()) RETURNING id) INSERT INTO sessions SELECT id, sha256(''one'') FROM u'),
    ('an Apple identity without its time', 'users_apple_link_check', pg_temp.of_one('users', 'apple_sub = ''x''')),
    ('a token of Apple without an identity', 'users_apple_token_check', pg_temp.of_one('users', 'apple_refresh_token = ''x''')),
    ('one Apple identity for two users', 'users_apple_sub_key', 'INSERT INTO users (id, apple_sub, apple_linked_at) VALUES (gen_random_uuid(), ''x'', now()), (gen_random_uuid(), ''x'', now())'),
    ('a lineage that is a list', 'users_lineage_check', pg_temp.of_one('users', 'lineage = ''[]''')),
    ('a negative revision', 'users_revision_check', pg_temp.of_one('users', 'revision = -1')),
    ('a target of 0 kcal', 'daily_targets_kcal_check', pg_temp.of_one('daily_targets', 'kcal = 0')),
    ('an entry of a recipe that is not there', 'diary_entries_recipe_fkey', 'UPDATE diary_entries SET recipe_id = gen_random_uuid() WHERE recipe_id IS NOT NULL'),
    ('a product with one macro', 'foods_macros_known_check', pg_temp.of_one('foods', 'protein_per_100 = 1, fat_per_100 = NULL, carbs_per_100 = 1')),
    ('an unknown source', 'foods_source_check', pg_temp.of_one('foods', 'source = ''tk''')),
    ('two library products with one slug', 'foods_library_slug_key', format('INSERT INTO foods (user_id, id, in_library, name, catalog_slug, kcal_per_100, created_at) SELECT %L, gen_random_uuid(), true, ''x'', ''zakaz:rules'', 1, now() FROM generate_series(1, 2)', :'me')),
    ('a question of 501 characters', 'gemini_queries_query_norm_check', pg_temp.of_one('gemini_queries', 'query_norm = repeat(''x'', 501)')),
    ('an empty question', 'gemini_queries_query_norm_check', pg_temp.of_one('gemini_queries', 'query_norm = ''''')),
    ('a slug with a path in it', 'products_slug_check', pg_temp.of_one('products', 'slug = ''zakaz:../x''')),
    ('a product of an unknown source', 'products_source_check', pg_temp.of_one('products', 'source = ''tk''')),
    ('a barcode with a space', 'products_barcode_check', pg_temp.of_one('products', 'barcode = ''1 2''')),
    ('1201 kcal in 100 g', 'products_kcal_check', pg_temp.of_one('products', 'kcal = 1201')),
    ('102 g of protein in 100 g', 'products_macros_check', pg_temp.of_one('products', 'protein = 102')),
    ('three macros that are 120 g', 'products_macros_sum_check', pg_temp.of_one('products', 'protein = 40, fat = 40, carbs = 40')),
    ('a serving of 0 g', 'products_default_serving_g_check', pg_temp.of_one('products', 'default_serving_g = 0')),
    ('a pack that is NaN', 'products_package_g_check', pg_temp.of_one('products', 'package_g = ''NaN''')),
    ('an unknown activity', 'profiles_activity_check', pg_temp.of_one('profiles', 'activity = ''lazy''')),
    ('an unknown goal', 'profiles_goal_check', pg_temp.of_one('profiles', 'goal = ''grow''')),
    ('an unknown sex', 'profiles_sex_check', pg_temp.of_one('profiles', 'sex = ''x''')),
    ('a height of 119.9 cm', 'profiles_height_cm_check', pg_temp.of_one('profiles', 'height_cm = 119.9')),
    ('a manual target of 0 kcal', 'profiles_manual_kcal_check', pg_temp.of_one('profiles', 'manual_kcal = 0, manual_protein_g = 0, manual_fat_g = 0, manual_carbs_g = 0')),
    ('a target weight of 29.9 kg', 'profiles_target_weight_kg_check', pg_temp.of_one('profiles', 'goal = ''lose'', pace_percent = 10, target_weight_kg = 29.9')),
    ('a photo id with a path in it', 'recipe_images_id_check', 'UPDATE recipe_images SET id = ''../x'' WHERE id = ''rules'''),
    ('a 41st ingredient', 'recipe_ingredients_position_check', pg_temp.of_one('recipe_ingredients', 'position = 40')),
    ('a share that jsonb makes larger than 2 MiB', 'recipe_shares_payload_check', format('UPDATE recipe_shares SET payload = %L', '[' || repeat('1e300,', 7000) || '1]')),
    ('an empty barcode of the shop', 'products_barcode_check', pg_temp.of_one('products', 'barcode = '''''))
) t(about, expected, command);
-- Both edges of every range: the last value that is taken, and the first one that is not. coverage.py moves each bound by
-- one step and looks whether this notices it. %1$s is the value.
CREATE FUNCTION pg_temp.edges(rule text, target text, change text, low text, high text, below text, above text, filter text DEFAULT 'true') RETURNS void LANGUAGE plpgsql AS $$
DECLARE edge text; expected text;
BEGIN
    FOR edge, expected IN VALUES (low, 'accepted'), (high, 'accepted'), (below, rule), (above, rule) LOOP
        IF edge IS NOT NULL THEN
            INSERT INTO checks (about, expected, actual) SELECT format('%s: %s at %s', CASE expected WHEN 'accepted' THEN 'takes' ELSE 'refuses' END, rule, left(edge, 40)), expected,
                pg_temp.answer(format('UPDATE %I SET %s WHERE ctid = (SELECT min(ctid) FROM %I WHERE %s)', target, format(change, edge), target, filter));
        END IF;
    END LOOP;
END $$;
SELECT count(*) FROM (VALUES
    ('daily_targets_kcal_check', 'daily_targets', 'kcal = %1$s', '1', '9999', '0', '10000', 'true'),
    ('daily_targets_first_day_check', 'daily_targets', 'first_day = %1$s', '''1900-01-01''', 'CURRENT_DATE + 31', '''1899-12-31''', 'CURRENT_DATE + 32', 'true'),
    ('weights_day_check', 'weights', 'day = %1$s', '''1900-01-01''', 'CURRENT_DATE + 31', '''1899-12-31''', 'CURRENT_DATE + 32', 'true'),
    ('weights_kg_check', 'weights', 'kg = %1$s', '30', '220', '29.9', '220.1', 'true'),
    ('diary_entries_day_check', 'diary_entries', 'day = %1$s', '''1900-01-01''', 'CURRENT_DATE + 3660', '''1899-12-31''', 'CURRENT_DATE + 3661', 'true'),
    ('diary_entries_grams_check', 'diary_entries', 'grams = %1$s, kcal = 0, protein_g = 0, fat_g = 0, carbs_g = 0', '0.1', '99999', '0', '99999.1', 'true'),
    ('diary_entries_density_check', 'diary_entries', 'grams = 10, protein_g = 0, fat_g = 0, carbs_g = 0, kcal = %1$s', '0', '1001', NULL, '1001.001', 'food_id IS NOT NULL'),
    ('diary_entries_density_check', 'diary_entries', 'grams = 10, protein_g = 0, fat_g = %1$s, carbs_g = 0, kcal = 0', '0', '101', NULL, '101.001', 'food_id IS NOT NULL'),
    ('foods_kcal_check', 'foods', 'kcal_per_100 = %1$s', '0', '9999', '-0.001', '9999.001', 'true'),
    ('foods_package_g_check', 'foods', 'package_g = %1$s', '0.1', '99999', '0', '99999.1', 'true'),
    ('foods_serving_g_check', 'foods', 'serving_g = %1$s', '0.1', '99999', '0', '99999.1', 'true'),
    ('foods_barcode_check', 'foods', 'in_library = false, barcode = repeat(''1'', %1$s)', '14', NULL, '13', '15', 'true'),
    ('foods_emoji_check', 'foods', 'emoji = repeat(''x'', %1$s)', '1', '100', '0', '101', 'true'),
    ('recipes_emoji_check', 'recipes', 'emoji = repeat(''x'', %1$s)', '1', '100', '0', '101', 'true'),
    ('foods_name_check', 'foods', 'name = repeat(''x'', %1$s)', '1', '2000', '0', '2001', 'true'),
    ('foods_brand_check', 'foods', 'brand = repeat(''x'', %1$s)', '1', '2000', '0', '2001', 'true'),
    ('recipes_name_check', 'recipes', 'name = repeat(''x'', %1$s)', '1', '2000', '0', '2001', 'true'),
    ('recipes_description_check', 'recipes', 'description = repeat(''x'', %1$s)', '1', '60000', '0', '60001', 'true'),
    ('profiles_display_name_check', 'profiles', 'display_name = repeat(''x'', %1$s)', '1', '2000', '0', '2001', 'true'),
    ('foods_catalog_slug_check', 'foods', 'in_library = false, has_image = false, catalog_slug = ''zakaz:'' || repeat(''9'', %1$s)', '1', '64', '0', '65', 'true'),
    ('foods_catalog_slug_check', 'foods', 'in_library = false, has_image = false, catalog_slug = ''gemini-'' || repeat(''x'', %1$s)', '1', '993', '0', '994', 'true'),
    ('products_slug_check', 'products', 'slug = ''zakaz:'' || repeat(''9'', %1$s)', '1', '64', '0', '65', 'true'),
    ('products_slug_check', 'products', 'slug = ''gemini-'' || repeat(''x'', %1$s)', '1', '993', '0', '994', 'true'),
    ('products_barcode_check', 'products', 'barcode = repeat(''1'', %1$s)', '1', '64', '0', '65', 'true'),
    ('recipe_images_id_check', 'recipe_images', 'id = repeat(''x'', %1$s)', '1', '64', '0', '65', 'id = ''rules'''),
    ('gemini_queries_query_norm_check', 'gemini_queries', 'query_norm = repeat(''x'', %1$s)', '1', '500', '0', '501', 'true'),
    ('products_kcal_check', 'products', 'kcal = %1$s', '0', '1200', '-0.1', '1200.1', 'true'),
    ('products_default_serving_g_check', 'products', 'default_serving_g = %1$s', '0.1', '99999', '0', '99999.1', 'true'),
    ('products_package_g_check', 'products', 'package_g = %1$s', '0.1', '99999', '0', '99999.1', 'true'),
    ('products_macros_sum_check', 'products', 'protein = NULL, fat = 50, carbs = %1$s', '0', '51.5', NULL, '51.6', 'true'),
    ('products_macros_sum_check', 'products', 'protein = 50, fat = NULL, carbs = %1$s', '0', '51.5', NULL, '51.6', 'true'),
    ('products_macros_sum_check', 'products', 'protein = 50, fat = %1$s, carbs = NULL', '0', '51.5', NULL, '51.6', 'true'),
    ('profiles_date_of_birth_check', 'profiles', 'date_of_birth = %1$s', '''1900-01-01''', 'CURRENT_DATE', '''1899-12-31''', 'CURRENT_DATE + 1', 'true'),
    ('profiles_height_cm_check', 'profiles', 'height_cm = %1$s', '120', '220', '119.9', '220.1', 'true'),
    ('profiles_manual_kcal_check', 'profiles', 'manual_kcal = %1$s, manual_protein_g = 0, manual_fat_g = 0, manual_carbs_g = 0', '1', '9999', '0', '10000', 'true'),
    ('profiles_pace_percent_check', 'profiles', 'goal = ''lose'', target_weight_kg = 60, pace_percent = %1$s', '5', '20', '4', '21', 'true'),
    ('profiles_pace_percent_check', 'profiles', 'goal = ''gain'', target_weight_kg = 60, pace_percent = %1$s', '5', '15', '4', '16', 'true'),
    ('profiles_target_weight_kg_check', 'profiles', 'goal = ''lose'', pace_percent = 10, target_weight_kg = %1$s', '30', '220', '29.9', '220.1', 'true'),
    ('profiles_plan_check', 'profiles', 'goal = ''maintain'', pace_percent = NULL, target_weight_kg = %1$s', 'NULL', NULL, NULL, '60', 'true'),
    ('profiles_plan_check', 'profiles', 'goal = ''lose'', pace_percent = 10, target_weight_kg = %1$s', '60', NULL, 'NULL', NULL, 'true'),
    ('profiles_plan_check', 'profiles', 'goal = ''lose'', pace_percent = NULL, target_weight_kg = %1$s', NULL, NULL, 'NULL', NULL, 'true'),
    ('profiles_manual_target_check', 'profiles', '(manual_kcal, manual_protein_g, manual_fat_g, manual_carbs_g) = (%1$s)', 'NULL, NULL, NULL, NULL', '1, 1, 1, 1', '1, NULL, NULL, NULL', '1, 1, 1, NULL', 'true'),
    ('profiles_manual_target_check', 'profiles', '(manual_kcal, manual_protein_g, manual_fat_g, manual_carbs_g) = (%1$s)', NULL, NULL, '1, 1, NULL, NULL', NULL, 'true'),
    ('foods_macros_known_check', 'foods', '(protein_per_100, fat_per_100, carbs_per_100) = (%1$s)', 'NULL, NULL, NULL', '1, 1, 1', '1, NULL, NULL', '1, 1, NULL', 'true'),
    ('diary_entries_macros_known_check', 'diary_entries', 'kcal = 0, (protein_g, fat_g, carbs_g) = (%1$s)', 'NULL, NULL, NULL', '0, 0, 0', '0, NULL, NULL', '0, 0, NULL', 'true'),
    ('diary_entries_item_check', 'diary_entries', 'food_id = %1$s', 'food_id', NULL, 'NULL', NULL, 'food_id IS NOT NULL'),
    ('recipe_ingredients_grams_check', 'recipe_ingredients', 'grams = %1$s', '1', '5000', '0.9', '5000.1', 'true'),
    ('recipe_ingredients_position_check', 'recipe_ingredients', 'position = %1$s', '39', NULL, '-1', '40', 'position > 0'),
    ('recipe_ingredients_position_check', 'recipe_ingredients', 'position = %1$s', '0', NULL, NULL, NULL, 'position = 0'),
    ('recipes_cooked_weight_g_check', 'recipes', 'cooked_weight_g = %1$s', '1', '20000', '0.9', '20000.1', 'true'),
    ('recipe_shares_payload_check', 'recipe_shares', 'payload = to_jsonb(repeat(''x'', %1$s - 2))', '3', '2097152', NULL, '2097153', 'true'),
    ('sessions_token_hash_check', 'sessions', 'token_hash = decode(repeat(''00'', %1$s), ''hex'')', '32', NULL, '31', '33', 'true'),
    ('users_revision_check', 'users', 'revision = %1$s', '0', NULL, '-1', NULL, 'true')
) t(rule, target, change, low, high, below, above, filter), LATERAL (SELECT pg_temp.edges(rule, target, change, low, high, below, above, filter)) done \g /dev/null
-- The same for the three macros of each table, and for each time of a synced row.
SELECT count(*) FROM (VALUES
    ('daily_targets_macros_check', 'daily_targets', '{protein_g,fat_g,carbs_g}'::text[], '', '9999', '9999.001', '-0.001', 'true'),
    ('foods_macros_check', 'foods', '{protein_per_100,fat_per_100,carbs_per_100}', '', '999.9', '999.901', '-0.001', 'true'),
    ('products_macros_check', 'products', '{protein,fat,carbs}', '', '101.5', '101.6', '-0.1', 'true'),
    ('profiles_manual_macros_check', 'profiles', '{manual_protein_g,manual_fat_g,manual_carbs_g}', 'manual_kcal = 1, ', '999.9', '999.901', '-0.001', 'true'),
    ('diary_entries_nutrition_check', 'diary_entries', '{protein_g,fat_g,carbs_g,kcal}', '', '99999999', '99999999.001', '-0.001', 'recipe_id IS NOT NULL')
) t(rule, target, columns, more, high, above, below, filter), unnest(columns) moved,
LATERAL (SELECT pg_temp.edges(rule, target, more || (SELECT string_agg(c || CASE c WHEN moved THEN ' = %1$s' ELSE ' = 0' END, ', ') FROM unnest(columns) c), '0', high, below, above, filter)) done \g /dev/null
SELECT count(*) FROM (VALUES ('foods_created_at_check', 'foods', 'created_at'), ('foods_last_used_check', 'foods', 'last_used_in_recipe_at'),
    ('recipes_created_at_check', 'recipes', 'created_at'), ('diary_entries_created_at_check', 'diary_entries', 'created_at')) t(rule, target, moment),
LATERAL (SELECT pg_temp.edges(rule, target, moment || ' = %1$s', '''2000-01-01Z''', 'date_trunc(''milliseconds'', now()) + INTERVAL ''366 days''', '''1999-12-31T23:00:00Z''', 'now() + INTERVAL ''366 days 1 hour''')) done \g /dev/null

INSERT INTO checks (about, expected, actual) SELECT 'columns that may be empty', 'account_links.unlinked_at diary_entries.carbs_g diary_entries.fat_g diary_entries.food_id diary_entries.protein_g diary_entries.recipe_id emoji_picks.emoji foods.barcode foods.brand foods.carbs_per_100 foods.catalog_slug foods.emoji foods.fat_per_100 foods.last_used_in_recipe_at foods.package_g foods.protein_per_100 foods.serving_g foods.source gemini_queries.slug products.barcode products.barcodes products.brand products.carbs products.default_serving_g products.emoji products.fat products.image_url products.is_liquid products.kcal products.name products.package_g products.protein products.serving_name products.unit profiles.display_name profiles.manual_carbs_g profiles.manual_fat_g profiles.manual_kcal profiles.manual_protein_g profiles.pace_percent profiles.target_weight_kg recipe_images.owner_uid recipe_images.user_id recipe_shares.owner_uid recipe_shares.user_id recipes.cooked_weight_g recipes.description recipes.emoji recipes.photo_id users.apple_linked_at users.apple_refresh_token users.apple_sub users.email', string_agg(c.relname || '.' || a.attname, ' ' ORDER BY c.relname COLLATE "C", a.attname COLLATE "C")
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped AND NOT a.attnotnull;
INSERT INTO checks (about, expected, actual) SELECT 'indexes that only make something fast', 'diary_entries_food_idx diary_entries_recipe_idx idx_products_barcode idx_recipe_images_owner idx_recipe_shares_expires idx_recipe_shares_owner recipe_ingredients_food_idx recipe_shares_user_id_idx recipes_photo_idx', string_agg(i.relname, ' ' ORDER BY i.relname COLLATE "C")
FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid WHERE i.relnamespace = 'public'::regnamespace AND NOT x.indisunique;

SELECT n, about, CASE WHEN expected = actual THEN actual ELSE 'expected ' || coalesce(expected, '-') || ', got ' || coalesce(actual, '-') END AS answer,
       CASE WHEN expected = actual THEN 'ok' ELSE 'NOT OK' END AS result FROM checks ORDER BY n;
SELECT count(*) FILTER (WHERE about LIKE 'refuses%') AS refused, count(*) FILTER (WHERE about LIKE 'accepts%') AS accepted, count(*) AS checks FROM checks;
SELECT count(*) FILTER (WHERE expected IS DISTINCT FROM actual) > 0 AS failed FROM checks \gset
ROLLBACK;
\if :failed
    DO $$ BEGIN RAISE EXCEPTION 'a check is not ok'; END $$;
\endif
