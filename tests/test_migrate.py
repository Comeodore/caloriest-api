"""app.migrate against a real Postgres (test.sh starts one), and the files of migrations/ against rows the code writes."""
import asyncio
import os
import uuid

import asyncpg
import pytest

from app import migrate
from app.migrate import FOLDER, MigrationError, read_folder, run

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")

ONE = {"0001_one.sql": "CREATE TABLE one (id int PRIMARY KEY);"}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(migrate, "RETRY_SECONDS", 0.05)


@pytest.fixture
def folder(tmp_path):
    def write(files):
        for name, sql in files.items():
            (tmp_path / name).write_text(sql)
        return tmp_path

    return write


def on_empty_schema(scenario):
    async def go():
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
            return await scenario(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


async def versions(conn):
    return [row["version"] for row in await conn.fetch("SELECT version FROM schema_migrations ORDER BY version")]


async def exists(conn, name):
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)


def test_every_file_is_applied_once_and_in_order(folder, capsys):
    async def scenario(conn):
        path = folder({**ONE, "0002_two.sql": "ALTER TABLE one ADD COLUMN b int;"})
        await run("pending", DSN, path)
        assert not await exists(conn, "one")
        await run("up", DSN, path)
        await run("up", DSN, path)
        await run("pending", DSN, path)
        return await versions(conn)

    assert on_empty_schema(scenario) == [1, 2]
    assert capsys.readouterr().out.split("\n") == [
        "0001_one.sql", "0002_two.sql", "applied 0001_one.sql", "applied 0002_two.sql", "the schema is up to date",
        "the schema is up to date", "", ""]


def test_a_failing_file_leaves_nothing_and_stops_the_rest(folder):
    async def scenario(conn):
        path = folder({
            **ONE,
            "0002_bad.sql": "INSERT INTO one VALUES (-7); CREATE TABLE two (); ALTER TABLE one ADD CONSTRAINT positive CHECK (id > 0);",
            "0003_three.sql": "CREATE TABLE three ();",
        })
        with pytest.raises(MigrationError, match=r"0002_bad.sql: 23514 .*\[positive\]") as failure:
            await run("up", DSN, path)
        assert "-7" not in str(failure.value)
        state = await versions(conn), await conn.fetchval("SELECT count(*) FROM one"), await exists(conn, "two"), await exists(conn, "three")
        folder({"0002_bad.sql": "CREATE TABLE two ();"})  # it was never applied, so it may still change
        await run("up", DSN, path)
        return state, await versions(conn)

    assert on_empty_schema(scenario) == (([1], 0, False, False), [1, 2, 3])


def test_an_applied_file_that_was_edited_stops_everything(folder):
    async def scenario(conn):
        path = folder(ONE)
        await run("up", DSN, path)
        folder({"0001_one.sql": ONE["0001_one.sql"] + " -- edited", "0002_two.sql": "CREATE TABLE two ();"})
        for command in ("up", "pending"):
            with pytest.raises(MigrationError, match="0001_one.sql is not the file that was applied"):
                await run(command, DSN, path)
        return await exists(conn, "two")

    assert on_empty_schema(scenario) is False


def test_two_runs_at_once_apply_every_file_once(folder):
    async def scenario(conn):
        path = folder({
            **ONE,
            "0002_slow.sql": "SELECT pg_sleep(1); INSERT INTO one VALUES (1);",
            "0003_index.sql": "-- no transaction\nDROP INDEX CONCURRENTLY IF EXISTS one_two;\nCREATE INDEX CONCURRENTLY one_two ON one (id);",
        })
        await asyncio.wait_for(asyncio.gather(*(run("up", DSN, path) for _ in range(4))), 30)
        return await versions(conn), await conn.fetchval("SELECT count(*) FROM one"), await exists(conn, "one_two")

    assert on_empty_schema(scenario) == ([1, 2, 3], 1, True)


def test_a_failed_concurrent_index_is_built_again_by_the_next_run(folder):
    async def scenario(conn):
        path = folder({"0001_one.sql": "CREATE TABLE one (id int); INSERT INTO one VALUES (1), (1);",
                       "0002_index.sql": "-- no transaction\nDROP INDEX CONCURRENTLY IF EXISTS one_key;\n"
                                         "CREATE UNIQUE INDEX CONCURRENTLY one_key ON one (id);"})
        with pytest.raises(MigrationError, match="0002_index.sql: 23505"):
            await run("up", DSN, path)
        invalid = await conn.fetchval("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = 'one_key'::regclass")
        await conn.execute("DELETE FROM one WHERE ctid = '(0,1)'")
        await run("up", DSN, path)
        return invalid, await versions(conn)

    assert on_empty_schema(scenario) == (True, [1, 2])


def test_comments_in_a_file_without_a_transaction(folder):
    """After a statement, at the end, with a semicolon, and what only looks like one."""
    async def scenario(conn):
        path = folder({"0001_one.sql": "CREATE TABLE one (id int, t text DEFAULT 'a;--b', \"x;y\" int);",
                       "0002_two.sql": "-- no transaction\nCREATE INDEX CONCURRENTLY a ON one (id); -- the first; of two\n"
                                       "/* and; the second */ CREATE INDEX CONCURRENTLY b ON one (\"x;y\") WHERE t <> ';--';\n-- the end"})
        await run("up", DSN, path)
        return await versions(conn), await exists(conn, "a"), await exists(conn, "b")

    assert on_empty_schema(scenario) == ([1, 2], True, True)


def test_statements():
    assert migrate.statements("SELECT ';'; -- x;\n\nCREATE FUNCTION f() AS $$ a; -- b\n $$;/* ; */ ; SELECT 1") == [
        "SELECT ';'", "CREATE FUNCTION f() AS $$ a; -- b\n $$", "SELECT 1"]
    # A body with a tag, another body in it, and a tag that only looks like the end.
    body = "CREATE FUNCTION f() RETURNS text LANGUAGE sql AS $x$ SELECT $$a; b$$ || ';' $x$"
    assert migrate.statements(f"{body}; SELECT $_1$;$$;$_1$; SELECT a, 1.5 FROM \"t;$\"") == [body, "SELECT $_1$;$$;$_1$", "SELECT a, 1.5 FROM \"t;$\""]


@pytest.mark.parametrize("sql", [
    r"SELECT E'it\'s; x'; SELECT 1", r"SELECT e'\\'; SELECT 1", "SELECT U&'d;' UESCAPE '!'; SELECT 1", "/* a /* b; */ c; */ SELECT 1", "SELECT 1; /* no end; SELECT 2",
    "CREATE FUNCTION f() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; SELECT 2; END; SELECT 1",
    "CREATE INDEX a$b$c ON one (id); CREATE INDEX b ON one (id); -- $b$", "SELECT 'no end; SELECT 1", 'SELECT "no end; SELECT 1', "SELECT $x$ no end; SELECT 1",
    "SELECT $1; SELECT 1"])
def test_what_the_splitter_is_not_certain_of_is_refused(folder, sql):
    """Before a single file is applied, and only where a file has to be split."""
    with pytest.raises(MigrationError, match="0002_two.sql: .*cannot be split"):
        read_folder(folder({**ONE, "0002_two.sql": f"-- no transaction\n{sql}"}))
    assert len(read_folder(folder({"0002_two.sql": sql}))) == 2


def test_a_body_with_a_tag_in_a_file_without_a_transaction(folder):
    async def scenario(conn):
        body = "CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $x$ BEGIN PERFORM 1; RETURN 2; END $x$;"
        await run("up", DSN, folder({**ONE, "0002_two.sql": f"-- no transaction\n{body}\nCREATE INDEX CONCURRENTLY a ON one (id);"}))
        return await conn.fetchval("SELECT f()"), await exists(conn, "a")

    assert on_empty_schema(scenario) == (2, True)


def test_a_table_in_use_is_waited_for_and_then_given_up(folder, monkeypatch):
    async def settings(conn, file):
        await conn.execute("SET lock_timeout = '100ms'")

    monkeypatch.setattr(migrate, "_settings", settings)

    async def scenario(conn):
        path = folder(ONE)
        await run("up", DSN, path)
        folder({"0002_two.sql": "ALTER TABLE one ADD COLUMN b int;"})
        async with conn.transaction():
            await conn.execute("SELECT * FROM one")
            with pytest.raises(MigrationError, match="somebody holds a lock"):
                await run("up", DSN, path)
        await run("up", DSN, path)
        return await versions(conn)

    assert on_empty_schema(scenario) == [1, 2]


@pytest.mark.parametrize("files, message", [
    ({"1_one.sql": ""}, "the name has to look like"),
    ({**ONE, "0003_three.sql": ""}, "without gaps"),
    ({"0001_one.sql": "BEGIN;\nSELECT 1;\nCOMMIT;"}, "do not belong"),
    ({"0001_one.sql": "\\set ON_ERROR_STOP on\nSELECT 1;"}, "do not belong"),
])
def test_a_folder_that_makes_no_sense_is_refused(folder, files, message):
    with pytest.raises(MigrationError, match=message):
        read_folder(folder(files))


def test_the_body_of_a_function_is_no_transaction(folder):
    sql = "CREATE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$\nBEGIN\n    IF true THEN\n        RETURN NULL;\n    END IF;\nEND $$;"
    assert len(read_folder(folder({"0001_f.sql": sql}))) == 1


def test_an_older_image_leaves_a_newer_database_alone(folder, tmp_path_factory):
    async def scenario(conn):
        await run("up", DSN, folder({**ONE, "0002_two.sql": "CREATE TABLE two ();"}))
        older = tmp_path_factory.mktemp("older")
        (older / "0001_one.sql").write_text(ONE["0001_one.sql"])
        await run("up", DSN, older)
        return await versions(conn)

    assert on_empty_schema(scenario) == [1, 2]


BASELINE = FOLDER / "0001_baseline.sql"


def test_an_existing_database_is_adopted_once_and_only_by_adopt(capsys):
    async def scenario(conn):
        await conn.execute(BASELINE.read_text())
        await conn.execute("INSERT INTO products (slug) VALUES ('zakaz:1')")
        with pytest.raises(MigrationError, match="run `adopt` first"):
            await run("up", DSN)
        await run("adopt", DSN)
        with pytest.raises(MigrationError, match="already has a history"):
            await run("adopt", DSN)
        await run("up", DSN)
        return await versions(conn), await conn.fetchval("SELECT count(*) FROM products")

    applied, rows = on_empty_schema(scenario)
    assert (applied, rows) == ([file.version for file in read_folder(FOLDER)], 1)


@pytest.mark.parametrize("drift, line", [
    ("ALTER TABLE products ALTER source SET DEFAULT 'tk'", "only in the database: column products.source text default 'tk'::text"),
    ("ALTER TABLE products ADD COLUMN old text", "only in the database: column products.old text"),
    ("ALTER TABLE products DROP COLUMN barcodes", "only in 0001_baseline.sql: column products.barcodes text[]"),
    ("DROP INDEX idx_recipe_images_owner", "only in 0001_baseline.sql: index CREATE INDEX idx_recipe_images_owner ON recipe_images"),
    ("ALTER TABLE recipe_images ALTER owner_uid DROP NOT NULL", "only in the database: column recipe_images.owner_uid text"),
    ("ALTER TABLE products ADD CONSTRAINT c CHECK (kcal > 0)", "only in the database: constraint products.c CHECK"),
    ("CREATE TABLE old (id int)", r"only in the database: old \(r\)"),
    ("CREATE VIEW v AS SELECT 1", r"only in the database: v \(v\)"),
    ("ALTER TABLE products ENABLE ROW LEVEL SECURITY", "only in the database: row security of products"),
    ("CREATE RULE r AS ON DELETE TO products DO INSTEAD NOTHING", "only in the database: rule products.r"),
    ('ALTER TABLE products ALTER name TYPE text COLLATE "C"', "only in the database: collation of products.name: C"),
    ("ALTER TABLE products SET UNLOGGED", "only in the database: products is unlogged"),
    ("CREATE TYPE kind AS ENUM ('a')", "only in the database: type kind"),
    ("DROP SCHEMA IF EXISTS more; CREATE SCHEMA more", "only in the database: schema more"),
    ("CREATE EXTENSION pg_trgm", "only in the database: extension pg_trgm"),
    ("CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'", "only in the database: function f"),
])
def test_a_database_that_differs_is_not_adopted(drift, line):
    async def scenario(conn):
        await conn.execute(BASELINE.read_text())
        await conn.execute(drift)
        with pytest.raises(MigrationError, match=line.replace("[", r"\[")):
            await run("adopt", DSN)
        await conn.execute("DROP SCHEMA IF EXISTS more")    # it is not in public, so the next test would find it
        return await exists(conn, "schema_migrations")

    assert on_empty_schema(scenario) is False


def test_what_builds_from_before_the_accounts_left_is_cleared(tmp_path):
    """The files that drop products.unit and the old owner of photos and shares, on rows as such builds wrote them."""
    files = read_folder(FOLDER)
    first = next(file.version for file in files if "drop_products_unit" in file.name)

    async def scenario(conn):
        for file in files[:first - 1]:
            (tmp_path / file.name).write_text(file.sql)
        await run("up", DSN, tmp_path)
        moved, new = uuid.uuid4(), uuid.uuid4()
        await conn.execute("INSERT INTO users (id) VALUES ($1), ($2)", moved, new)
        await conn.execute("INSERT INTO imported_accounts (user_id, firebase_uid, revision) VALUES ($1, 'old-ann', 1)", moved)
        await conn.execute("INSERT INTO products (slug, name, is_liquid, unit) VALUES ('zakaz:1', 'Milk', true, 'ml')")
        for name, owner_uid, user_id in (("late", "old-ann", None), ("lost", "old-bob", None), ("own", None, new)):
            await conn.execute("INSERT INTO recipe_images (id, owner_uid, user_id, size_bytes) VALUES ($1, $2, $3, 1)", name, owner_uid, user_id)
            await conn.execute("INSERT INTO recipe_shares (token, owner_uid, user_id, v, payload, expires_at) VALUES ($1, $2, $3, 1, '{}', now())",
                               name, owner_uid, user_id)
        await run("up", DSN)

        owners = {"late": moved, "own": new}
        assert {row["id"]: row["user_id"] for row in await conn.fetch("SELECT id, user_id FROM recipe_images")} == owners
        assert {row["token"]: row["user_id"] for row in await conn.fetch("SELECT token, user_id FROM recipe_shares")} == owners
        assert await conn.fetchval("SELECT is_liquid FROM products WHERE slug = 'zakaz:1'")
        assert not await exists(conn, "imported_accounts")
        assert await conn.fetch(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND column_name IN ('owner_uid', 'unit', 'trial')") == []
        for table in ("recipe_images", "recipe_shares"):
            with pytest.raises(asyncpg.NotNullViolationError):
                await conn.execute(f"UPDATE {table} SET user_id = NULL")
        assert [row["id"] for row in await conn.fetch("SELECT erase_account($1) AS id", moved)] == ["late"]
        assert [row["user_id"] for row in await conn.fetch("SELECT user_id FROM deleted_accounts")] == [moved]
        assert await conn.fetchval("SELECT count(*) FROM recipe_images") == await conn.fetchval("SELECT count(*) FROM recipe_shares") == 1

    on_empty_schema(scenario)
