-- The emoji that the service chose for a product or a recipe, by question (app/emoji.py), so that the same thing gets the
-- same picture in every account and the model is asked once. Only the service reads it: no phone, and no row of a user
-- refers to it. Works with the previous image, which does not know it.
--
-- The key is a SHA-256 of what was asked: the kind and the name, folded; for a recipe also the names of its main
-- ingredients. So the table names no account and stores no word that a user typed. The key is no secret, though: whoever
-- guesses a name can compute it and see that this name was asked about. A row belongs to no account and stays when the
-- account that led to it is deleted. An emoji of NULL is an answer too: nothing fits. A row of another prompt_version
-- counts as absent and is replaced by the next answer, so nothing has to be deleted when the prompt changes.
-- The rights of the service come from set_service_rights(), which app/migrate.py calls with every file.

CREATE TABLE emoji_picks (
    question_key   text PRIMARY KEY,
    emoji          text,
    prompt_version integer NOT NULL,
    picked_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT emoji_picks_question_key_check CHECK (question_key ~ '^[0-9a-f]{64}$'),
    CONSTRAINT emoji_picks_emoji_check CHECK (char_length(emoji) BETWEEN 1 AND 100)
);
