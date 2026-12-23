-- Limits for what a client can make large, and the shape of an id that becomes a file name.
-- Works with the previous image: it always writes created_at, and its ids have 22 characters.

ALTER TABLE gemini_queries
    ALTER COLUMN created_at SET NOT NULL,
    -- A longer question is answered but not remembered. Above about 2700 bytes the key refused it already.
    ADD CONSTRAINT gemini_queries_query_norm_check CHECK (char_length(query_norm) BETWEEN 1 AND 500);

-- The body is limited to 1 MiB, but jsonb writes 1e300 out as 301 digits: such a body would be read back 40 times larger.
ALTER TABLE recipe_shares
    ALTER COLUMN created_at SET NOT NULL,
    ADD CONSTRAINT recipe_shares_payload_check CHECK (octet_length(payload::text) <= 2 * 1024 * 1024);

ALTER TABLE recipe_images
    ALTER COLUMN created_at SET NOT NULL,
    ADD CONSTRAINT recipe_images_id_check CHECK (id ~ '^[A-Za-z0-9_-]{1,64}$');
