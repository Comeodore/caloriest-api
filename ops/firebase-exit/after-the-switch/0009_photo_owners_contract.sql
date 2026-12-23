-- ONE RELEASE AFTER THE IMPORT. Move it into migrations/ when no running image writes owner_uid any more, and none that
-- does will be started again. It ends the import: imported_accounts goes, and import.py refuses to run after it.
-- First take the photos of the accounts that were not kept, because their files have to be deleted too:
--     SELECT claim_old_uploads(); SELECT id FROM recipe_images WHERE user_id IS NULL;

LOCK TABLE recipe_images, recipe_shares IN ACCESS EXCLUSIVE MODE;
-- Once more: a photo uploaded through the old backend during the switch has only its old owner.
SELECT claim_old_uploads();
DELETE FROM recipe_images WHERE user_id IS NULL;
DELETE FROM recipe_shares WHERE user_id IS NULL;

ALTER TABLE recipe_images ALTER COLUMN user_id SET NOT NULL, DROP COLUMN owner_uid;
ALTER TABLE recipe_shares ALTER COLUMN user_id SET NOT NULL, DROP COLUMN owner_uid;

CREATE OR REPLACE FUNCTION erase_account(who uuid) RETURNS SETOF text LANGUAGE plpgsql AS $$
BEGIN
    PERFORM FROM users WHERE id = who FOR UPDATE;
    RETURN QUERY SELECT id FROM recipe_images WHERE user_id = who;
    DELETE FROM users WHERE id = who;
END $$;
CREATE OR REPLACE FUNCTION record_deleted_account() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    INSERT INTO public.deleted_accounts (user_id) VALUES (OLD.id) ON CONFLICT DO NOTHING;
    RETURN OLD;
END $$;
DROP FUNCTION claim_old_uploads();
DROP TABLE imported_accounts;
