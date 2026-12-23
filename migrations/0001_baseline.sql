-- What the service made by itself at every start until December 2026, object for object. An existing database gets this
-- file marked as applied (python -m app.migrate adopt), a new one runs it.

CREATE TABLE products (
    slug              text PRIMARY KEY,
    name              text,
    brand             text,
    kcal              double precision,
    protein           double precision,
    fat               double precision,
    carbs             double precision,
    barcode           text,
    source            text DEFAULT 'unknown',
    fetched_at        timestamptz DEFAULT now(),
    updated_at        timestamptz DEFAULT now(),
    is_liquid         boolean,
    unit              text,
    default_serving_g double precision,
    serving_name      text,
    emoji             text,
    image_url         text,
    barcodes          text[],
    package_g         double precision
);
CREATE INDEX idx_products_barcode ON products (barcode) WHERE barcode IS NOT NULL;

CREATE TABLE gemini_queries (
    query_norm text PRIMARY KEY,
    slug       text,
    found      boolean NOT NULL DEFAULT true,
    created_at timestamptz DEFAULT now()
);

CREATE TABLE recipe_shares (
    token      text PRIMARY KEY,
    owner_uid  text NOT NULL,
    v          int NOT NULL,
    payload    jsonb NOT NULL,
    created_at timestamptz DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX idx_recipe_shares_owner ON recipe_shares (owner_uid);
CREATE INDEX idx_recipe_shares_expires ON recipe_shares (expires_at);

CREATE TABLE recipe_images (
    id         text PRIMARY KEY,
    owner_uid  text NOT NULL,
    size_bytes bigint NOT NULL,
    created_at timestamptz DEFAULT now()
);
CREATE INDEX idx_recipe_images_owner ON recipe_images (owner_uid);
