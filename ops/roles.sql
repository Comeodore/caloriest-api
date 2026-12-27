-- caloriest_migrator owns the schema and runs the migrations, link.py and finish_restore.py. caloriest_api is the service and
-- only reads and writes rows. Run by a superuser on the service's database, any number of times:
--   docker exec -i <postgres container> sh -c 'psql -X -U "$POSTGRES_USER" -d <database>' < roles.sql
-- The roles are made without passwords: set both with \password. The service is limited only when its DATABASE_URL names
-- caloriest_api.
\set ON_ERROR_STOP on
-- Another name for the service: psql -v runtime=caloriest_service ...
\if :{?runtime} \else \set runtime caloriest_api \endif
\set migrator caloriest_migrator
BEGIN;
SET LOCAL lock_timeout = '5s';

-- The role that POSTGRES_USER named when the container was made can never lose its superuser rights, so it cannot be the
-- service.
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

-- Any other ordinary role that connects, such as a monitoring exporter, needs its own GRANT CONNECT here.
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I, %I', current_database(), :'runtime', :'migrator') \gexec
-- `adopt` compares with temporary tables.
SELECT format('GRANT TEMPORARY ON DATABASE %I TO %I', current_database(), :'migrator') \gexec
SELECT format('REVOKE TEMPORARY, CREATE ON DATABASE %I FROM %I', current_database(), :'runtime') \gexec
REVOKE CREATE ON SCHEMA public FROM PUBLIC, :"runtime";
GRANT USAGE ON SCHEMA public TO :"runtime", :"migrator";
GRANT CREATE ON SCHEMA public TO :"migrator";

-- A sequence of a serial column goes with its table.
SELECT format('ALTER TABLE public.%I OWNER TO %I', relname, :'migrator') FROM pg_class
WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = pg_class.oid AND d.deptype = 'e') \gexec
SELECT format('ALTER ROUTINE public.%I(%s) OWNER TO %I', proname, pg_get_function_identity_arguments(oid), :'migrator') FROM pg_proc
WHERE pronamespace = 'public'::regnamespace
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = pg_proc.oid AND d.deptype = 'e') \gexec

-- app.migrate calls this function in the transaction of every migration. A table that is not in the list gets all four
-- rights, and this list is the only place to give it fewer.
CREATE OR REPLACE FUNCTION public.set_service_rights() RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE item record; service text := (SELECT pg_catalog.obj_description('public.set_service_rights()'::pg_catalog.regprocedure));
BEGIN
    FOR item IN
        SELECT c.relname, coalesce(narrow.rights, 'SELECT, INSERT, UPDATE, DELETE') AS rights
        FROM pg_catalog.pg_class c LEFT JOIN (VALUES
            ('schema_migrations', ''),
            ('server_state', 'SELECT'),                     -- a new epoch is made by finish_restore.py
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
-- Not a remark: the function reads the name of the service from here.
COMMENT ON FUNCTION public.set_service_rights() IS :'runtime';
REVOKE ALL ON FUNCTION public.set_service_rights() FROM PUBLIC;
SELECT public.set_service_rights() \g /dev/null

-- The service gives up earlier and drops the connection, but Postgres would go on working for nobody. A longer piece of work
-- says so itself: SET LOCAL statement_timeout.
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
