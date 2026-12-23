"""Applies the numbered SQL files of migrations/, each one once and in order.

    python -m app.migrate up        apply what is pending
    python -m app.migrate pending   print the names of the pending files, change nothing
    python -m app.migrate adopt     mark 0001 as applied on a database that already has exactly its schema

A file runs in one transaction together with its line in schema_migrations, so it is applied whole or not at all. A file
that starts with "-- no transaction" (CREATE INDEX CONCURRENTLY) runs statement by statement and has to be repeatable.
An applied file is never edited: its checksum is compared on every run. There are no down files: a mistake is corrected
by the next file.
"""
import asyncio
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple, Optional

import asyncpg

FOLDER = Path(__file__).resolve().parent.parent / "migrations"
LOCK_KEY = 7_203_101
LOCK_WAIT_SECONDS = 60.0  # for another run of this program
ATTEMPTS = 3  # of a file that could not get a lock on a table
RETRY_SECONDS = 3.0

_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
_NO_TRANSACTION = "-- no transaction"
_NOT_FOR_US = re.compile(r"^\s*(\\|(BEGIN|COMMIT|ROLLBACK|START)(\s+(TRANSACTION|WORK))?\s*;)", re.IGNORECASE | re.MULTILINE)


class MigrationError(Exception):
    """Something the operator has to decide. Nothing is half applied."""


class Migration(NamedTuple):
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()

    @property
    def in_transaction(self) -> bool:
        return not self.sql.startswith(_NO_TRANSACTION)


def read_folder(folder: Path) -> list[Migration]:
    files = []
    for path in sorted(folder.glob("[!.]*.sql")):
        match = _NAME.fullmatch(path.name)
        if not match:
            raise MigrationError(f"{path.name}: the name has to look like 0002_what_it_does.sql")
        files.append(Migration(int(match[1]), path.name, path.read_text(encoding="utf-8")))
    if [file.version for file in files] != list(range(1, len(files) + 1)):
        raise MigrationError("the files are not numbered 0001, 0002, ... without gaps and repeats")
    for file in files:
        if _NOT_FOR_US.search(file.sql):
            raise MigrationError(f"{file.name}: BEGIN, COMMIT and psql commands do not belong in a migration")
        if not file.in_transaction:
            try:
                statements(file.sql)    # before the first file is applied
            except MigrationError as e:
                raise MigrationError(f"{file.name}: {e}. It cannot be split into statements for certain") from None
    return files


async def _applied(conn: asyncpg.Connection) -> Optional[dict[int, asyncpg.Record]]:
    if not await conn.fetchval("SELECT to_regclass('public.schema_migrations') IS NOT NULL"):
        return None
    return {row["version"]: row for row in await conn.fetch("SELECT version, name, checksum FROM public.schema_migrations")}


def _pending(files: list[Migration], applied: dict) -> list[Migration]:
    for file in files:
        row = applied.get(file.version)
        if row and (row["name"], row["checksum"]) != (file.name, file.checksum):
            raise MigrationError(f"{file.name} is not the file that was applied as {row['name']}: put it back and add a new one")
    newest = max(applied, default=0)
    pending = [file for file in files if file.version not in applied]
    if any(file.version < newest for file in pending):
        raise MigrationError(f"{pending[0].name} was never applied, but {newest:04d} was")
    return pending


_DESCRIBE = """
WITH ours AS (
    SELECT c.oid, c.relname, c.relkind FROM pg_class c
    WHERE c.relnamespace = $1 AND c.relkind <> 'i' AND c.relname <> 'schema_migrations'
      AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e'))
SELECT format('%s (%s)', relname, relkind) FROM ours
UNION ALL
SELECT format('%s is unlogged', relname) FROM ours JOIN pg_class USING (oid, relname) WHERE relpersistence = 'u'
UNION ALL
SELECT format('row security of %s', relname) FROM ours JOIN pg_class USING (oid, relname) WHERE relrowsecurity OR relforcerowsecurity
UNION ALL
SELECT format('rule %s.%s', o.relname, r.rulename) FROM ours o JOIN pg_rewrite r ON r.ev_class = o.oid WHERE r.rulename <> '_RETURN'
UNION ALL
SELECT format('policy %s.%s', o.relname, p.polname) FROM ours o JOIN pg_policy p ON p.polrelid = o.oid
UNION ALL
SELECT format('collation of %s.%s: %s', o.relname, a.attname, c.collname) FROM ours o JOIN pg_attribute a ON a.attrelid = o.oid
JOIN pg_collation c ON c.oid = a.attcollation WHERE a.attnum > 0 AND NOT a.attisdropped AND c.collname <> 'default'
UNION ALL
SELECT format('type %s', t.typname) FROM pg_type t WHERE t.typnamespace = $1 AND t.typtype IN ('e', 'd', 'r')
UNION ALL
SELECT format('schema %s', nspname) FROM pg_namespace
WHERE nspname NOT IN ('public', 'information_schema') AND nspname NOT LIKE 'pg\\_%'
UNION ALL
SELECT format('extension %s', extname) FROM pg_extension WHERE extname <> 'plpgsql'
UNION ALL
SELECT format('column %s.%s %s%s%s', o.relname, a.attname, format_type(a.atttypid, a.atttypmod),
              CASE WHEN a.attnotnull THEN ' not null' ELSE '' END, ' default ' || pg_get_expr(d.adbin, d.adrelid))
FROM ours o JOIN pg_attribute a ON a.attrelid = o.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid = o.oid AND d.adnum = a.attnum WHERE o.relkind = 'r'
UNION ALL
SELECT format('constraint %s.%s %s', o.relname, c.conname, pg_get_constraintdef(c.oid))
FROM ours o JOIN pg_constraint c ON c.conrelid = o.oid WHERE c.contype <> 'n'
UNION ALL
SELECT format('index %s', regexp_replace(pg_get_indexdef(i.indexrelid), ' ON \\S+\\.', ' ON '))
    || CASE WHEN i.indisvalid THEN '' ELSE ' INVALID' END
FROM ours o JOIN pg_index i ON i.indrelid = o.oid
UNION ALL
SELECT format('trigger %s.%s', o.relname, t.tgname) FROM ours o JOIN pg_trigger t ON t.tgrelid = o.oid WHERE NOT t.tgisinternal
UNION ALL
SELECT format('function %s', p.proname) FROM pg_proc p
WHERE p.pronamespace = $1 AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
"""


async def _describe(conn: asyncpg.Connection, namespace: str) -> set[str]:
    oid = await conn.fetchval(f"SELECT {namespace}::oid")
    return {row[0] for row in await conn.fetch(_DESCRIBE, oid)}


async def _differences(conn: asyncpg.Connection, baseline: Migration) -> list[str]:
    """What the live schema has and the file does not make, and the reverse. The file runs as temporary tables."""
    live = await _describe(conn, "'public'::regnamespace")
    whole_database = ("schema ", "extension ")  # seen from the temporary tables too, and the file makes none
    trial = conn.transaction()
    await trial.start()
    try:
        await conn.execute("SET LOCAL search_path TO pg_temp")
        await conn.execute(baseline.sql)
        expected = {line for line in await _describe(conn, "pg_my_temp_schema()") if not line.startswith(whole_database)}
    finally:
        await trial.rollback()
    return sorted([f"only in the database: {line}" for line in live - expected]
                  + [f"only in {baseline.name}: {line}" for line in expected - live])


async def _record(conn: asyncpg.Connection, file: Migration) -> None:
    await conn.execute("INSERT INTO public.schema_migrations (version, name, checksum) VALUES ($1, $2, $3)",
                       file.version, file.name, file.checksum)


async def _create_history(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE public.schema_migrations (
            version    integer PRIMARY KEY,
            name       text NOT NULL,
            checksum   text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )""")


async def _set_rights(conn: asyncpg.Connection) -> None:
    """What the service may do with each table. The function is made by roles.sql; without it there is one role."""
    if await conn.fetchval("SELECT to_regproc('public.set_service_rights') IS NOT NULL"):
        await conn.execute("SELECT public.set_service_rights()")


async def _settings(conn: asyncpg.Connection, file: Migration) -> None:
    """Fresh for every file: the one before may have changed them."""
    await conn.execute("RESET ALL")
    await conn.execute("SET lock_timeout = '5s'")
    await conn.execute(f"SET statement_timeout = '{'60s' if file.in_transaction else '0'}'")


# A text, a name, the body of a function, a comment, the end of a statement, a word, or any other character.
_TOKEN = re.compile(r"""(?P<text>'(?:[^']|'')*'|"(?:[^"]|"")*"|\$(?P<tag>[A-Za-z_]\w*|)\$.*?\$(?P=tag)\$)|(?P<comment>--[^\n]*|/\*.*?\*/)"""
                    r"""|(?P<end>;)|(?P<word>\w[\w$]*)|.""", re.DOTALL)


def statements(sql: str) -> list[str]:
    """One by one and without comments: a comment alone is no statement, and Postgres answers nothing to it.

    This is not the parser of Postgres. What it cannot split for certain it refuses: such a file goes into a transaction,
    or says the same in another way."""
    found, current = [], ""
    for token in _TOKEN.finditer(sql):
        said, word = token[0], token["word"]
        if said in ("'", '"', "$"):
            raise MigrationError(f"a {said} without its end, or a name with $ in it")
        if sql.startswith("/*", token.start()) and not token["comment"]:
            raise MigrationError("a /* without its end")
        if token["comment"] and said.startswith("/*") and "/*" in said[2:]:
            raise MigrationError("a comment in a comment")
        if token["text"] and said.startswith("'") and re.search(r"(?:^|\W)(?:[eE]|[uU]&)$", current):
            raise MigrationError("an E'' or U&'' text")
        if word and ("$" in word or word.upper() == "ATOMIC"):
            raise MigrationError("a name with $ in it" if "$" in word else "a body with BEGIN ATOMIC")
        if token["end"]:
            found.append(current.strip())
            current = ""
        else:
            current += " " if token["comment"] else said
    return [statement for statement in [*found, current.strip()] if statement]


async def _apply(conn: asyncpg.Connection, file: Migration) -> None:
    await _settings(conn, file)
    if file.in_transaction:
        async with conn.transaction():
            await conn.execute(file.sql)
            await _record(conn, file)
            await _set_rights(conn)
        return
    for statement in statements(file.sql):
        await conn.execute(statement)
    if await conn.fetchval("SELECT EXISTS (SELECT FROM pg_index WHERE NOT indisvalid)"):
        raise MigrationError(f"{file.name}: an index is INVALID")
    await _record(conn, file)
    await _set_rights(conn)


async def _up(conn: asyncpg.Connection, files: list[Migration]) -> None:
    applied = await _applied(conn)
    if applied is None:
        if await _describe(conn, "'public'::regnamespace") - {"function set_service_rights"}:
            raise MigrationError("the database has tables but no history: run `adopt` first")
        async with conn.transaction():
            await _create_history(conn)
            await _set_rights(conn)
        applied = {}
    for file in _pending(files, applied):
        for attempt in range(1, ATTEMPTS + 1):
            try:
                await _apply(conn, file)
                break
            except asyncpg.LockNotAvailableError:
                if attempt == ATTEMPTS:
                    raise MigrationError(f"{file.name}: somebody holds a lock on a table it changes, try again later") from None
                await asyncio.sleep(RETRY_SECONDS)
            except asyncpg.PostgresError as e:
                # Not str(e): its detail can hold a row of a user.
                where = f" [{e.constraint_name}]" if getattr(e, "constraint_name", None) else ""
                raise MigrationError(f"{file.name}: {e.sqlstate} {e.message}{where}") from None
        print(f"applied {file.name}", flush=True)
    print("the schema is up to date", flush=True)


async def _adopt(conn: asyncpg.Connection, files: list[Migration]) -> None:
    if await _applied(conn) is not None:
        raise MigrationError("this database already has a history")
    differences = await _differences(conn, files[0])
    if differences:
        raise MigrationError("\n  ".join([f"the schema is not the one of {files[0].name}, nothing was marked:", *differences]))
    async with conn.transaction():
        await _create_history(conn)
        await _record(conn, files[0])
    print(f"the schema equals {files[0].name}: marked as applied", flush=True)


async def _lock(conn: asyncpg.Connection) -> None:
    """Asks again and again instead of waiting in the server: a waiting statement keeps a snapshot, and CREATE INDEX
    CONCURRENTLY of the run that has the lock would wait for that snapshot for ever."""
    give_up = asyncio.get_running_loop().time() + LOCK_WAIT_SECONDS
    while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
        if asyncio.get_running_loop().time() > give_up:
            raise MigrationError("another migration has been running for a minute")
        await asyncio.sleep(0.2)


async def run(command: str, dsn: str, folder: Path = FOLDER) -> None:
    files = read_folder(folder)
    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        if command == "pending":
            applied = await _applied(conn)
            print("\n".join(file.name for file in _pending(files, applied or {})))
            return
        await _lock(conn)  # it ends with the connection
        await {"up": _up, "adopt": _adopt}[command](conn, files)
    finally:
        await conn.close(timeout=5)


def main() -> None:
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command not in ("up", "pending", "adopt"):
        sys.exit("usage: python -m app.migrate up | pending | adopt")
    dsn = os.environ.get("MIGRATION_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("MIGRATION FAILED: set MIGRATION_DATABASE_URL or DATABASE_URL")
    try:
        asyncio.run(run(command, dsn))
    except MigrationError as e:
        sys.exit(f"MIGRATION FAILED: {e}")
    except (OSError, TimeoutError, asyncpg.PostgresError) as e:
        sys.exit(f"MIGRATION FAILED: {type(e).__name__}: {getattr(e, 'message', None) or 'no connection'}")


if __name__ == "__main__":
    main()
