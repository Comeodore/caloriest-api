-- Users, their one session, and the bookkeeping of the sync, the import, the operator's links and deletions.
-- Works with the previous image, which reads none of it. The rights of the service are in roles.sql.

CREATE TABLE users (
    id                  uuid PRIMARY KEY,
    apple_sub           text CONSTRAINT users_apple_sub_key UNIQUE,
    apple_refresh_token text,
    email               text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    apple_linked_at     timestamptz,
    -- Raised once by every transaction that changes a row of the user, under the lock of this row.
    revision            bigint NOT NULL DEFAULT 0,
    -- Which states of earlier epochs this copy contains: {"<epoch>": <revision>}. Written by ops/firebase-exit/finish_restore.py, and by a
    -- phone that gives its copy back. A state that the revision still equals was not touched since the restore, and only
    -- then may a phone with a higher revision of that epoch replace the copy.
    lineage             jsonb NOT NULL DEFAULT '{}',
    CONSTRAINT users_revision_check CHECK (revision >= 0),
    CONSTRAINT users_lineage_check CHECK (jsonb_typeof(lineage) = 'object'),
    CONSTRAINT users_apple_link_check CHECK ((apple_sub IS NULL) = (apple_linked_at IS NULL)),
    CONSTRAINT users_apple_token_check CHECK (apple_refresh_token IS NULL OR apple_sub IS NOT NULL)
);

-- One session for one account: signing in replaces the row.
CREATE TABLE sessions (
    user_id      uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    token_hash   bytea NOT NULL CONSTRAINT sessions_token_hash_key UNIQUE,
    signed_in_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sessions_token_hash_check CHECK (octet_length(token_hash) = 32)
);

-- The changes already applied, so that a repeat answers with the same revision and does nothing.
-- Rows older than 90 days are deleted by the nightly job.
CREATE TABLE applied_changes (
    user_id    uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    change_id  uuid NOT NULL,
    revision   bigint NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, change_id)
);

-- One row. A restore from a backup sets a new epoch; a phone that knows another one uploads its whole copy.
CREATE TABLE server_state (
    singleton boolean PRIMARY KEY DEFAULT true CONSTRAINT server_state_singleton_check CHECK (singleton),
    epoch     uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO server_state DEFAULT VALUES;

-- The accounts that came from Firebase: who owned the old rows, and the revision the last import left. The app has
-- written to an account when users.revision is another one. Dropped by 0009.
CREATE TABLE imported_accounts (
    user_id      uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    firebase_uid text NOT NULL CONSTRAINT imported_accounts_firebase_uid_key UNIQUE,
    revision     bigint NOT NULL,
    imported_at  timestamptz NOT NULL DEFAULT now(),
    -- A copy to try the new app with, while the person goes on in the old one: old builds are not refused, their photos and
    -- shares stay theirs, and import.py may throw the copy away. The import on the day of the switch sets it to false.
    trial        boolean NOT NULL DEFAULT false
);

-- One row for each time the operator gave an imported account its Apple identity (link.py). It tells the phone of the
-- temporary account "sign in again" and not "this account was deleted" (both ids are in deleted_accounts), and it knows
-- whether the account was changed since. No foreign keys: the source is gone by design, and the target may go later.
CREATE TABLE account_links (
    source_id        uuid PRIMARY KEY,
    target_id        uuid NOT NULL,
    revision_at_link bigint NOT NULL,
    linked_at        timestamptz NOT NULL DEFAULT now(),
    unlinked_at      timestamptz,
    CONSTRAINT account_links_other_account_check CHECK (source_id <> target_id)
);
CREATE UNIQUE INDEX account_links_open_key ON account_links (target_id) WHERE unlinked_at IS NULL;

-- Outlives the user row on purpose, and holds nothing but its random id: the phone of a deleted account hears 410 and not
-- "sign in again". import.py asks it too: the same export must not bring a deleted account back, except a trial copy.
CREATE TABLE deleted_accounts (
    user_id    uuid PRIMARY KEY,
    deleted_at timestamptz NOT NULL DEFAULT now(),
    trial      boolean NOT NULL DEFAULT false
);

-- With the rights of its owner: the service can delete an account, but cannot write "deleted" about one that lives,
-- which would make a phone erase its copy.
CREATE FUNCTION record_deleted_account() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    INSERT INTO public.deleted_accounts (user_id, trial)
        VALUES (OLD.id, EXISTS (SELECT FROM public.imported_accounts i WHERE i.user_id = OLD.id AND i.trial))
        ON CONFLICT DO NOTHING;
    RETURN OLD;
END $$;
-- Before, because the line in imported_accounts goes with the user.
CREATE TRIGGER users_record_deletion BEFORE DELETE ON users FOR EACH ROW EXECUTE FUNCTION record_deleted_account();
