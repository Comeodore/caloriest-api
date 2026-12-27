-- Photos and shares belong to accounts and to nobody else: the owner that builds from before the accounts wrote
-- (owner_uid) goes, and with it the list of the accounts that were moved here. Works with the previous image, for every
-- caller with a session.

LOCK TABLE recipe_images, recipe_shares IN ACCESS EXCLUSIVE MODE;
-- Once more: what such a build uploaded after the move has only its old owner.
SELECT claim_old_uploads();
-- What is left belongs to nobody who moved. The nightly sweep sets the files of these photos aside.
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
-- Said that a deleted account was a copy to try the app with, which the move could bring back.
ALTER TABLE deleted_accounts DROP COLUMN trial;
