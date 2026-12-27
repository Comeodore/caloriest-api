-- Shared recipes that stay in step. The receiver has rows of his own, and a line here says which recipe of the author they follow;
-- app/following.py writes them. Works with the previous image: it reads none of it, and when a recipe goes the line goes with it.
--
-- When in doubt the receiver keeps his recipe: without its line it is simply his own.

CREATE TABLE followed_recipes (
    id               uuid PRIMARY KEY,           -- the ids of the receiver's rows are made from it
    user_id          uuid NOT NULL,              -- the receiver
    recipe_id        uuid NOT NULL,
    author_id        uuid NOT NULL,
    author_recipe_id uuid NOT NULL,
    created_at       timestamptz(3) NOT NULL DEFAULT now(),
    CONSTRAINT followed_recipes_recipe_key UNIQUE (user_id, recipe_id),
    CONSTRAINT followed_recipes_once_key UNIQUE (author_id, author_recipe_id, user_id),
    CONSTRAINT followed_recipes_recipe_fkey FOREIGN KEY (user_id, recipe_id)
        REFERENCES recipes (user_id, id) ON DELETE CASCADE,
    CONSTRAINT followed_recipes_author_fkey FOREIGN KEY (author_id, author_recipe_id)
        REFERENCES recipes (user_id, id) ON DELETE CASCADE,
    CONSTRAINT followed_recipes_somebody_else_check CHECK (user_id <> author_id)
);

-- A link that invites to recipes, and carries nothing itself. Whoever has a recipe may make one, also of a recipe that he received:
-- it leads to the recipe of its author, so the next person follows the author and not the one who sent it.
CREATE TABLE recipe_invites (
    token      text PRIMARY KEY,
    user_id    uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,  -- who made it
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE TABLE recipe_invite_items (
    token            text NOT NULL REFERENCES recipe_invites (token) ON DELETE CASCADE,
    author_id        uuid NOT NULL,
    author_recipe_id uuid NOT NULL,
    position         smallint NOT NULL,
    PRIMARY KEY (token, author_id, author_recipe_id),
    CONSTRAINT recipe_invite_items_recipe_fkey FOREIGN KEY (author_id, author_recipe_id)
        REFERENCES recipes (user_id, id) ON DELETE CASCADE
);
CREATE INDEX recipe_invite_items_recipe_idx ON recipe_invite_items (author_id, author_recipe_id);

-- As before, and the people who follow a recipe of this account keep it as their own. Their phones hear of it by the revision, but
-- not in an account that came back from a backup and that no phone has written to since (sessions.Session.restored_from): there a
-- step of the revision would hide that a phone may hold more than the backup.
CREATE OR REPLACE FUNCTION erase_account(who uuid) RETURNS SETOF text LANGUAGE plpgsql AS $$
BEGIN
    PERFORM FROM users WHERE id = who OR id IN (SELECT user_id FROM followed_recipes WHERE author_id = who) ORDER BY id FOR UPDATE;
    UPDATE users u SET revision = revision + 1
        WHERE id IN (SELECT user_id FROM followed_recipes WHERE author_id = who)
          AND NOT EXISTS (SELECT FROM jsonb_each_text(u.lineage) state WHERE state.value::bigint = u.revision);
    RETURN QUERY SELECT id FROM recipe_images WHERE user_id = who;
    DELETE FROM users WHERE id = who;
END $$;
