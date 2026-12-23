-- Photos and shares get an owner in users. Works with the previous image: it writes owner_uid only, which stays until 0009.

ALTER TABLE recipe_images
    ALTER COLUMN owner_uid DROP NOT NULL,
    ADD COLUMN user_id uuid,
    ADD CONSTRAINT recipe_images_user_id_fkey FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
    ADD CONSTRAINT recipe_images_user_id_id_key UNIQUE (user_id, id);
ALTER TABLE recipe_shares
    ALTER COLUMN owner_uid DROP NOT NULL,
    ADD COLUMN user_id uuid,
    ADD CONSTRAINT recipe_shares_user_id_fkey FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE;
CREATE INDEX recipe_shares_user_id_idx ON recipe_shares (user_id);

-- Gives the photos and shares the old backend wrote (owner_uid only) to the imported accounts, but not to trial copies. Safe
-- to run at any time and any number of times: by the import, by an erasure, and by 0009 just before owner_uid goes.
CREATE FUNCTION claim_old_uploads() RETURNS bigint LANGUAGE sql AS $$
    WITH images AS (
        UPDATE recipe_images t SET user_id = a.user_id FROM imported_accounts a
        WHERE t.owner_uid = a.firebase_uid AND t.user_id IS NULL AND NOT a.trial RETURNING 1),
    shares AS (
        UPDATE recipe_shares t SET user_id = a.user_id FROM imported_accounts a
        WHERE t.owner_uid = a.firebase_uid AND t.user_id IS NULL AND NOT a.trial RETURNING 1)
    SELECT (SELECT count(*) FROM images) + (SELECT count(*) FROM shares)
$$;

-- The only way the service deletes an account. Returns the ids of the photos, whose rows are gone with the user. The
-- caller sets those files aside BEFORE it commits: when one cannot be moved, everything rolls back and a repeat finishes
-- the work.
CREATE FUNCTION erase_account(who uuid) RETURNS SETOF text LANGUAGE plpgsql AS $$
BEGIN
    PERFORM FROM users WHERE id = who FOR UPDATE;
    PERFORM claim_old_uploads();
    RETURN QUERY SELECT id FROM recipe_images WHERE user_id = who;
    DELETE FROM users WHERE id = who;
END $$;
