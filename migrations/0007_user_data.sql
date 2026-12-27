-- What Firestore held: the profile, products, recipes and the diary. Works with the previous image, which reads none of it.
--
-- Rules used everywhere
--   * Rows of a user have the key (user_id, id). The id comes from the phone (UUIDv7). With user_id in the key an
--     upsert can never touch another user's row, one index serves the download, the erasure and the references,
--     and every reference is a same-owner reference.
--   * References to foods and recipes have no delete action: a product with history cannot be deleted, only taken
--     out of the library. Everything goes with the user through ON DELETE CASCADE.
--     They are DEFERRED, because the cascades of one DELETE FROM users run one after another and an immediate check
--     fails between them. A change ends with SET CONSTRAINTS ALL IMMEDIATE, so a bad one fails before the COMMIT.
--   * The order inside one change: lock the user row; deletes (diary_entries, recipes, foods); updates; inserts, a table
--     before the ones that refer to it: foods, recipes, recipe_ingredients, diary_entries. Two things depend on it and
--     are not deferred: a recipe comes before its ingredient rows, and a barcode or a slug is free before another
--     library product takes it.
--   * Limits here are wide: they refuse what is impossible, and the exact ones are the app's. Postgres counts code
--     points where Swift counts characters, so a text may be many times longer here than there. Each number has an
--     upper bound, because NaN is larger than every number; each date has two, because infinity is a date.
--     A bound that looks at the clock only ever moves forward, so a stored row stays valid when it is restored.
--   * Times of synced rows have milliseconds, like the phone and the wire: one with more would never be equal on both.
--   * Nutrition is numeric with 3 decimals; the phone rounds the same way before it saves.
--   * protein, fat and carbs are all known or all NULL. NULL is "unknown" (shown as a dash), 0 is zero.

-- The row appears with the onboarding, so its existence is "the profile is complete".
CREATE TABLE profiles (
    user_id            uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    display_name       text,
    sex                text NOT NULL,
    date_of_birth      date NOT NULL,
    height_cm          numeric(4, 1) NOT NULL,
    activity           text NOT NULL,
    goal               text NOT NULL,
    target_weight_kg   numeric(4, 1),
    pace_percent       smallint,           -- share of the daily energy use; the goal gives the direction
    manual_kcal        integer,            -- the target the user typed; NULL means it is calculated
    manual_protein_g   numeric(7, 3),
    manual_fat_g       numeric(7, 3),
    manual_carbs_g     numeric(7, 3),
    CONSTRAINT profiles_display_name_check CHECK (display_name ~ '[^[:space:]]' AND char_length(display_name) <= 2000),
    CONSTRAINT profiles_sex_check CHECK (sex IN ('male', 'female', 'prefer_not_to_say')),
    CONSTRAINT profiles_date_of_birth_check CHECK (date_of_birth BETWEEN DATE '1900-01-01' AND CURRENT_DATE),
    CONSTRAINT profiles_height_cm_check CHECK (height_cm BETWEEN 120 AND 220),
    CONSTRAINT profiles_activity_check CHECK (activity IN ('sedentary', 'light', 'moderate', 'active', 'very_active')),
    CONSTRAINT profiles_goal_check CHECK (goal IN ('lose', 'maintain', 'gain')),
    CONSTRAINT profiles_target_weight_kg_check CHECK (target_weight_kg BETWEEN 30 AND 220),
    CONSTRAINT profiles_plan_check CHECK (
        num_nonnulls(target_weight_kg, pace_percent) = CASE goal WHEN 'maintain' THEN 0 ELSE 2 END),
    CONSTRAINT profiles_pace_percent_check CHECK (pace_percent BETWEEN 5 AND CASE goal WHEN 'gain' THEN 15 ELSE 20 END),
    CONSTRAINT profiles_manual_target_check CHECK (
        num_nonnulls(manual_kcal, manual_protein_g, manual_fat_g, manual_carbs_g) IN (0, 4)),
    CONSTRAINT profiles_manual_kcal_check CHECK (manual_kcal BETWEEN 1 AND 9999),
    CONSTRAINT profiles_manual_macros_check CHECK (
        manual_protein_g BETWEEN 0 AND 999.9 AND manual_fat_g BETWEEN 0 AND 999.9 AND manual_carbs_g BETWEEN 0 AND 999.9)
);

-- What the target was, from first_day until the day before the next row. The first row also covers every day before
-- it. A fact: it depended on the weight and the plan of that day.
CREATE TABLE daily_targets (
    user_id   uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    first_day date NOT NULL,
    kcal      integer NOT NULL,
    protein_g numeric(7, 3) NOT NULL,
    fat_g     numeric(7, 3) NOT NULL,
    carbs_g   numeric(7, 3) NOT NULL,
    PRIMARY KEY (user_id, first_day),
    CONSTRAINT daily_targets_first_day_check CHECK (first_day BETWEEN DATE '1900-01-01' AND CURRENT_DATE + 31),
    CONSTRAINT daily_targets_kcal_check CHECK (kcal BETWEEN 1 AND 9999),
    CONSTRAINT daily_targets_macros_check CHECK (
        protein_g BETWEEN 0 AND 9999 AND fat_g BETWEEN 0 AND 9999 AND carbs_g BETWEEN 0 AND 9999)
);

-- One weight a day: the day is the key.
CREATE TABLE weights (
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    day     date NOT NULL,
    kg      numeric(4, 1) NOT NULL,
    PRIMARY KEY (user_id, day),
    CONSTRAINT weights_day_check CHECK (day BETWEEN DATE '1900-01-01' AND CURRENT_DATE + 31),
    CONSTRAINT weights_kg_check CHECK (kg BETWEEN 30 AND 220)
);

-- The user's own products: the library, what recipes are made of, and what only the history still needs.
CREATE TABLE foods (
    user_id                uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    id                     uuid NOT NULL,
    in_library             boolean NOT NULL,   -- false: only recipes or past entries use it
    name                   text NOT NULL,
    brand                  text,
    source                 text,               -- NULL: not known
    -- The slug in products it was picked from. Not a foreign key: a product may be saved before the catalogue
    -- has it. The user's numbers are their own and do not follow the catalogue.
    catalog_slug           text,
    has_image              boolean NOT NULL DEFAULT false,  -- the picture is /v1/image/{catalog_slug}
    emoji                  text,
    barcode                text,               -- GTIN-14
    is_liquid              boolean NOT NULL DEFAULT false,
    kcal_per_100           numeric(7, 3) NOT NULL,
    protein_per_100        numeric(7, 3),
    fat_per_100            numeric(7, 3),
    carbs_per_100          numeric(7, 3),
    serving_g              numeric(6, 1),      -- what one eats at a time; only from Gemini or the user
    package_g              numeric(6, 1),      -- the size of the pack
    last_used_in_recipe_at timestamptz(3),     -- orders the recent ingredients of the recipe builder
    created_at             timestamptz(3) NOT NULL,
    PRIMARY KEY (user_id, id),
    CONSTRAINT foods_name_check CHECK (name ~ '[^[:space:]]' AND char_length(name) <= 2000),
    CONSTRAINT foods_brand_check CHECK (brand ~ '[^[:space:]]' AND char_length(brand) <= 2000),
    CONSTRAINT foods_emoji_check CHECK (char_length(emoji) BETWEEN 1 AND 100),
    -- The shapes the backend makes: shop:code, and gemini- followed by the words of the name in any alphabet.
    CONSTRAINT foods_catalog_slug_check CHECK (
        catalog_slug ~ '^((zakaz|silpo|varus|off):[A-Za-z0-9-]{1,64}|gemini-[^][:space:][:cntrl:]/\\?#%]+)$'
        AND char_length(catalog_slug) <= 1000),
    CONSTRAINT foods_created_at_check CHECK (created_at BETWEEN '2000-01-01Z' AND now() + INTERVAL '366 days'),
    CONSTRAINT foods_last_used_check CHECK (last_used_in_recipe_at BETWEEN '2000-01-01Z' AND now() + INTERVAL '366 days'),
    CONSTRAINT foods_source_check CHECK (source IN ('user_created', 'zakaz', 'silpo', 'varus', 'off', 'gemini')),
    CONSTRAINT foods_image_check CHECK (NOT has_image OR catalog_slug IS NOT NULL),
    CONSTRAINT foods_barcode_check CHECK (barcode ~ '^[0-9]{14}$'),
    CONSTRAINT foods_kcal_check CHECK (kcal_per_100 BETWEEN 0 AND 9999),
    CONSTRAINT foods_macros_known_check CHECK (num_nulls(protein_per_100, fat_per_100, carbs_per_100) IN (0, 3)),
    CONSTRAINT foods_macros_check CHECK (
        protein_per_100 BETWEEN 0 AND 999.9 AND fat_per_100 BETWEEN 0 AND 999.9 AND carbs_per_100 BETWEEN 0 AND 999.9),
    CONSTRAINT foods_serving_g_check CHECK (serving_g > 0 AND serving_g <= 99999),
    CONSTRAINT foods_package_g_check CHECK (package_g > 0 AND package_g <= 99999)
);
-- One library row for one product, however it was found.
CREATE UNIQUE INDEX foods_library_barcode_key ON foods (user_id, barcode) WHERE in_library AND barcode IS NOT NULL;
CREATE UNIQUE INDEX foods_library_slug_key ON foods (user_id, catalog_slug) WHERE in_library AND catalog_slug IS NOT NULL;

-- Weight before cooking, totals and values per 100 g follow from the ingredients and are not stored.
CREATE TABLE recipes (
    user_id         uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    id              uuid NOT NULL,
    in_library      boolean NOT NULL,          -- false: deleted, kept for the entries that were made of it
    name            text NOT NULL,
    description     text,
    emoji           text,
    photo_id        text,
    is_liquid       boolean NOT NULL DEFAULT false,
    cooked_weight_g numeric(6, 1),             -- NULL: the recipe is logged as a whole
    created_at      timestamptz(3) NOT NULL,
    PRIMARY KEY (user_id, id),
    -- A photo that a recipe shows cannot be deleted: SET NULL would change a synced row without raising the revision.
    CONSTRAINT recipes_photo_fkey FOREIGN KEY (user_id, photo_id)
        REFERENCES recipe_images (user_id, id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT recipes_name_check CHECK (name ~ '[^[:space:]]' AND char_length(name) <= 2000),
    CONSTRAINT recipes_description_check CHECK (
        description ~ '[^[:space:]]' AND char_length(description) <= 60000),
    CONSTRAINT recipes_emoji_check CHECK (char_length(emoji) BETWEEN 1 AND 100),
    CONSTRAINT recipes_created_at_check CHECK (created_at BETWEEN '2000-01-01Z' AND now() + INTERVAL '366 days'),
    CONSTRAINT recipes_cooked_weight_g_check CHECK (cooked_weight_g BETWEEN 1 AND 20000)
);
CREATE INDEX recipes_photo_idx ON recipes (user_id, photo_id) WHERE photo_id IS NOT NULL;

CREATE TABLE recipe_ingredients (
    user_id   uuid NOT NULL,
    id        uuid NOT NULL,                   -- the phone's key of the row: it gets back what it sent
    recipe_id uuid NOT NULL,
    food_id   uuid NOT NULL,
    position  smallint NOT NULL,
    grams     numeric(6, 1) NOT NULL,
    PRIMARY KEY (user_id, id),
    CONSTRAINT recipe_ingredients_recipe_fkey FOREIGN KEY (user_id, recipe_id)
        REFERENCES recipes (user_id, id) ON DELETE CASCADE,
    CONSTRAINT recipe_ingredients_food_fkey FOREIGN KEY (user_id, food_id)
        REFERENCES foods (user_id, id) DEFERRABLE INITIALLY DEFERRED,
    -- Deferred: a change may swap two rows.
    CONSTRAINT recipe_ingredients_position_key UNIQUE (user_id, recipe_id, position) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT recipe_ingredients_position_check CHECK (position BETWEEN 0 AND 39),
    CONSTRAINT recipe_ingredients_grams_check CHECK (grams BETWEEN 1 AND 5000)
);
CREATE INDEX recipe_ingredients_food_idx ON recipe_ingredients (user_id, food_id);

-- A recipe has at least one ingredient (position_check gives the most, 40). Deferred: its rows come after it.
CREATE FUNCTION check_recipe_has_ingredients() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE owner uuid; recipe uuid;
BEGIN
    IF TG_TABLE_NAME = 'recipes' THEN owner := NEW.user_id; recipe := NEW.id;
    ELSE owner := OLD.user_id; recipe := OLD.recipe_id; END IF;
    IF EXISTS (SELECT FROM recipes r WHERE (r.user_id, r.id) = (owner, recipe))
       AND NOT EXISTS (SELECT FROM recipe_ingredients i WHERE (i.user_id, i.recipe_id) = (owner, recipe)) THEN
        RAISE EXCEPTION 'a recipe without ingredients'
            USING ERRCODE = 'check_violation', TABLE = 'recipes', CONSTRAINT = 'recipes_ingredients_check';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER recipes_ingredients_check AFTER INSERT ON recipes
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_recipe_has_ingredients();
CREATE CONSTRAINT TRIGGER recipe_ingredients_last_check AFTER DELETE OR UPDATE OF recipe_id ON recipe_ingredients
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_recipe_has_ingredients();

-- What was eaten. The nutrition is the fact of that day and is never recomputed by itself; the name, the picture
-- and the unit come from the product or the recipe.
CREATE TABLE diary_entries (
    user_id    uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    id         uuid NOT NULL,
    day        date NOT NULL,                  -- the user's day, which changes at 04:00; never derived from created_at
    meal       text NOT NULL,
    food_id    uuid,
    recipe_id  uuid,
    grams      numeric(6, 1) NOT NULL,
    kcal       numeric(12, 3) NOT NULL,
    protein_g  numeric(12, 3),
    fat_g      numeric(12, 3),
    carbs_g    numeric(12, 3),
    created_at timestamptz(3) NOT NULL,        -- when it was logged; orders the day (then id) and the recents
    PRIMARY KEY (user_id, id),
    CONSTRAINT diary_entries_food_fkey FOREIGN KEY (user_id, food_id)
        REFERENCES foods (user_id, id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT diary_entries_recipe_fkey FOREIGN KEY (user_id, recipe_id)
        REFERENCES recipes (user_id, id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT diary_entries_item_check CHECK (num_nonnulls(food_id, recipe_id) = 1),
    -- The app opens any day, also a future one.
    CONSTRAINT diary_entries_day_check CHECK (day BETWEEN DATE '1900-01-01' AND CURRENT_DATE + 3660),
    CONSTRAINT diary_entries_created_at_check CHECK (created_at BETWEEN '2000-01-01Z' AND now() + INTERVAL '366 days'),
    CONSTRAINT diary_entries_meal_check CHECK (meal IN ('breakfast', 'lunch', 'dinner', 'snacks')),
    CONSTRAINT diary_entries_grams_check CHECK (grams > 0 AND grams <= 99999),
    CONSTRAINT diary_entries_macros_known_check CHECK (num_nulls(protein_g, fat_g, carbs_g) IN (0, 3)),
    CONSTRAINT diary_entries_nutrition_check CHECK (
        kcal BETWEEN 0 AND 99999999 AND protein_g BETWEEN 0 AND 99999999 AND fat_g BETWEEN 0 AND 99999999
        AND carbs_g BETWEEN 0 AND 99999999),
    -- No more than the largest product the app takes: 9999 kcal and 999.9 g of each macro in 100 g. A recipe has no
    -- such limit, because its cooked weight may be typed far too small.
    CONSTRAINT diary_entries_density_check CHECK (food_id IS NULL OR (
        kcal <= grams * 100 + 1 AND (protein_g IS NULL OR greatest(protein_g, fat_g, carbs_g) <= grams * 10 + 1)))
);
-- For the check that a product or a recipe has no history before it is deleted. The server never reads by day.
CREATE INDEX diary_entries_food_idx ON diary_entries (user_id, food_id) WHERE food_id IS NOT NULL;
CREATE INDEX diary_entries_recipe_idx ON diary_entries (user_id, recipe_id) WHERE recipe_id IS NOT NULL;
