-- Two roles instead of one: caloriest_migrator owns the schema and changes it, caloriest_api only reads and writes rows.
-- What the operator runs by hand (import.py, link.py, finish_restore.py) runs as caloriest_migrator too. Those programs
-- write to every table, the list of deleted accounts included, so a third role would have the rights of the owner except DDL.
-- Run by a superuser on the service's database, any number of times:
--   docker exec -i <postgres container> sh -c 'psql -X -U "$POSTGRES_USER" -d <database>' < roles.sql
--   docker exec -it <postgres container> sh -c 'psql -X -U "$POSTGRES_USER" -d <database>'   then: \password caloriest_migrator
--
-- Then the service itself: DATABASE_URL in its .env with the role caloriest_api and its password (\password), and a
-- restart. Until that is done it still runs with the rights it had, and nothing here limits it.
--
-- WHEN: after `adopt`, and after the release without the startup DDL runs and is also the one a rollback goes to. An
-- older image runs CREATE TABLE and ALTER TABLE at every start, and without the right to do it never gets healthy.
-- To go back to such an image, first:
--   REASSIGN OWNED BY caloriest_migrator TO caloriest_api; GRANT CREATE ON SCHEMA public TO caloriest_api;
\set ON_ERROR_STOP on
-- Another name for the service: psql -v runtime=caloriest_service ...
\if :{?runtime} \else \set runtime caloriest_api \endif
\set migrator caloriest_migrator
BEGIN;
SET LOCAL lock_timeout = '5s';

-- The role that POSTGRES_USER named when the container was made can never lose its superuser rights, so it cannot be the
-- service. The way out needs no change of that role: give the service a new one.
SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = :'runtime' AND oid = 10) AS is_bootstrap \gset
\if :is_bootstrap
    \warn The role :runtime is the superuser this server was made with. Run this file with a new name for the service,
    \warn   -v runtime=caloriest_service
    \warn then: \\password caloriest_service, and the new name and password in DATABASE_URL of the service. Nothing was changed.
    DO $$ BEGIN RAISE EXCEPTION 'the service must not be the bootstrap superuser'; END $$;
\endif

SELECT format('CREATE ROLE %I LOGIN', r) FROM unnest(ARRAY[:'runtime', :'migrator']) r
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) \gexec
ALTER ROLE :"runtime" NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 30;
ALTER ROLE :"migrator" NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 5;

-- A role keeps what it was a member of: caloriest_migrator, or pg_execute_server_program, would undo all of this.
SELECT format('REVOKE %I FROM %I', g.rolname, m.rolname) FROM pg_auth_members x
JOIN pg_roles g ON g.oid = x.roleid JOIN pg_roles m ON m.oid = x.member WHERE m.rolname IN (:'runtime', :'migrator') \gexec

-- The database: only these two (and superusers). Somebody else who connects as an ordinary role, such as a monitoring
-- exporter, needs his own GRANT CONNECT here: the first table of preflight.sql shows who does.
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I, %I', current_database(), :'runtime', :'migrator') \gexec
-- `adopt` compares with temporary tables.
SELECT format('GRANT TEMPORARY ON DATABASE %I TO %I', current_database(), :'migrator') \gexec
SELECT format('REVOKE TEMPORARY, CREATE ON DATABASE %I FROM %I', current_database(), :'runtime') \gexec
REVOKE CREATE ON SCHEMA public FROM PUBLIC, :"runtime";
GRANT USAGE ON SCHEMA public TO :"runtime", :"migrator";
GRANT CREATE ON SCHEMA public TO :"migrator";

-- What exists goes to the migrator. A sequence of a serial column goes with its table.
SELECT format('ALTER TABLE public.%I OWNER TO %I', relname, :'migrator') FROM pg_class
WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = pg_class.oid AND d.deptype = 'e') \gexec
SELECT format('ALTER ROUTINE public.%I(%s) OWNER TO %I', proname, pg_get_function_identity_arguments(oid), :'migrator') FROM pg_proc
WHERE pronamespace = 'public'::regnamespace
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = pg_proc.oid AND d.deptype = 'e') \gexec

-- Rows are for the service: no TRUNCATE, no REFERENCES, no TRIGGER. A table that is not in the list gets all four rights.
-- app.migrate calls this function in the transaction of every migration, so a new table never waits for its rights and
-- never has too many, whether this file ran before or after it was made. This list is the only place for them.
CREATE OR REPLACE FUNCTION public.set_service_rights() RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE item record; service text := (SELECT pg_catalog.obj_description('public.set_service_rights()'::pg_catalog.regprocedure));
BEGIN
    FOR item IN
        SELECT c.relname, coalesce(narrow.rights, 'SELECT, INSERT, UPDATE, DELETE') AS rights
        FROM pg_catalog.pg_class c LEFT JOIN (VALUES
            ('schema_migrations', ''),
            ('server_state', 'SELECT'),                     -- a new epoch is made by finish_restore.py
            ('imported_accounts', 'SELECT'),                -- for claim_old_uploads()
            ('account_links', 'SELECT'),                    -- written by link.py
            ('deleted_accounts', 'SELECT'),                 -- written by the trigger of users
            ('applied_changes', 'SELECT, INSERT, DELETE')   -- never edited, deleted after 90 days
        ) narrow (name, rights) ON narrow.name = c.relname
        WHERE c.relnamespace = 'public'::pg_catalog.regnamespace AND c.relkind IN ('r', 'p')
    LOOP
        EXECUTE pg_catalog.format('REVOKE ALL ON public.%I FROM PUBLIC, %I', item.relname, service);
        IF item.rights <> '' THEN
            EXECUTE pg_catalog.format('GRANT %s ON public.%I TO %I', item.rights, item.relname, service);
        END IF;
    END LOOP;
    -- The numbers of a serial or identity column.
    EXECUTE pg_catalog.format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, %I', service);
    EXECUTE pg_catalog.format('GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO %I', service);
END $$;
ALTER FUNCTION public.set_service_rights() OWNER TO :"migrator";
-- The name of the service, where the function finds it.
COMMENT ON FUNCTION public.set_service_rights() IS :'runtime';
REVOKE ALL ON FUNCTION public.set_service_rights() FROM PUBLIC;
SELECT public.set_service_rights() \g /dev/null

-- The service gives up after 2 seconds (DATABASE_TIMEOUT_SECONDS) and drops the connection, but Postgres would go on
-- working for nobody. These stop it. A longer piece of work says so itself: SET LOCAL statement_timeout.
ALTER ROLE :"runtime" SET statement_timeout = '5s';
ALTER ROLE :"runtime" SET lock_timeout = '2s';
ALTER ROLE :"runtime" SET idle_in_transaction_session_timeout = '10s';
COMMIT;

SELECT relname AS table, pg_get_userbyid(relowner) AS owner,
       concat_ws(' ', CASE WHEN has_table_privilege(:'runtime', oid, 'SELECT') THEN 'select' END,
           CASE WHEN has_table_privilege(:'runtime', oid, 'INSERT') THEN 'insert' END,
           CASE WHEN has_table_privilege(:'runtime', oid, 'UPDATE') THEN 'update' END,
           CASE WHEN has_table_privilege(:'runtime', oid, 'DELETE') THEN 'delete' END,
           CASE WHEN has_table_privilege(:'runtime', oid, 'TRUNCATE') THEN 'TRUNCATE' END) AS service_may
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1;
