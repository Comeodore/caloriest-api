"""The operator's command: gives an imported account the Apple identity of an account made a moment ago.

    DATABASE_URL=... python link.py list
    DATABASE_URL=... python link.py link   --target <id> [--source <id or account code>]
    DATABASE_URL=... python link.py unlink --target <id> [--accept-changes]

As caloriest_migrator. The address comes from the environment, so it is not in the process list. Ids are written in full.
A backup that is older than the link does not know it: after such a restore the person signs in and this runs again.
What the phone of the new account has not sent yet is not lost: it takes it along when it signs in again.

users.revision is not raised: no synced row changes. So the import may still be repeated with a newer export after the
link, until the first change of the phone, and the phone downloads what it brought. `unlink` counts such an import as a
change since the link.
"""
import argparse
import asyncio
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

import asyncpg

FRESH = timedelta(hours=24)
LOCK_TIMEOUT = "5s"


class LinkRefused(Exception):
    pass


@dataclass(frozen=True)
class Account:
    id: uuid.UUID
    email: Optional[str]
    created_at: datetime
    signed_in_at: Optional[datetime]
    revision: int
    linked: bool
    young: bool
    rows: dict[str, int]    # by table, only the ones that are not empty

    @property
    def fresh(self) -> bool:
        return self.linked and self.young and self.revision == 0 and not self.rows


def account_code(user_id: uuid.UUID) -> str:
    """What the phone shows on its first screen, for the person to read out."""
    return f"{user_id.hex[:4]}-{user_id.hex[4:8]}".upper()


async def _owned_tables(conn) -> list[tuple[str, str]]:
    """From the database itself, so a table added later is counted too. imported_accounts is bookkeeping, not data."""
    return [(row["table"], row["column"]) for row in await conn.fetch(
        """SELECT c.conrelid::regclass::text AS table, quote_ident(a.attname) AS column
           FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
           WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass AND c.conrelid::regclass::text NOT IN ('sessions', 'imported_accounts')
           ORDER BY 1""")]


async def account(conn, user_id: uuid.UUID) -> Optional[Account]:
    row = await conn.fetchrow(
        """SELECT u.*, s.signed_in_at, u.created_at > now() - $2::interval AS young
           FROM users u LEFT JOIN sessions s ON s.user_id = u.id WHERE u.id = $1""", user_id, FRESH)
    if row is None:
        return None
    rows = {}
    for table, column in await _owned_tables(conn):
        count = await conn.fetchval(f"SELECT count(*) FROM {table} WHERE {column} = $1", user_id)
        if count:
            rows[table] = count
    return Account(row["id"], row["email"], row["created_at"], row["signed_in_at"], row["revision"],
                   row["apple_sub"] is not None, row["young"], rows)


async def fresh_accounts(conn) -> list[Account]:
    ids = await conn.fetch(
        "SELECT id FROM users WHERE apple_sub IS NOT NULL AND created_at > now() - $1::interval ORDER BY created_at",
        FRESH)
    return [found for row in ids if (found := await account(conn, row["id"])).fresh]


async def imported_accounts(conn) -> list[Account]:
    ids = await conn.fetch("SELECT id FROM users WHERE apple_sub IS NULL ORDER BY created_at")
    return [await account(conn, row["id"]) for row in ids]


async def choose_source(conn, given: Optional[str]) -> uuid.UUID:
    if given:
        try:
            return uuid.UUID(given)
        except ValueError:
            pass
    fresh = await fresh_accounts(conn)
    if given:
        fresh = [one for one in fresh if account_code(one.id) == given.strip().upper()]
    if len(fresh) != 1:
        raise LinkRefused(f"{len(fresh)} fresh accounts match, it has to be exactly one: give --source")
    return fresh[0].id


async def _checked(conn, source_id: uuid.UUID, target_id: uuid.UUID) -> tuple[Account, Account]:
    if source_id == target_id:
        raise LinkRefused("source and target are the same account")
    source, target = await account(conn, source_id), await account(conn, target_id)
    if source is None or target is None:
        raise LinkRefused(f"the {'source' if source is None else 'target'} does not exist")
    if target.linked:
        raise LinkRefused("the target already has an Apple identity: unlink it first")
    if not target.rows:
        raise LinkRefused("the target holds no data: is it the imported account?")
    if not source.linked:
        raise LinkRefused("the source has no Apple identity: it is an imported account")
    if source.rows or source.revision:
        raise LinkRefused(f"the source was used and holds data {source.rows}: the person deletes that account in "
                          "the app, signs in again and stops at the first screen")
    if not source.young:
        raise LinkRefused("the source was not created in the last 24 hours")
    return source, target


async def _describe(conn, source: Account, target: Account) -> str:
    days = await conn.fetchrow("SELECT min(day) AS first, max(day) AS last FROM diary_entries WHERE user_id = $1",
                               target.id)
    others = [one for one in await fresh_accounts(conn) if one.id != source.id]
    lines = [
        "The new account, whose sign-in is moved. It is deleted, it holds nothing:",
        f"  id              {source.id}",
        f"  account code    {account_code(source.id)}   <- the person reads the same code from the phone",
        f"  Apple e-mail    {source.email or 'not given'}",
        f"  created         {source.created_at:%Y-%m-%d %H:%M:%S %Z}",
        f"  last sign-in    {source.signed_in_at:%Y-%m-%d %H:%M:%S %Z}" if source.signed_in_at else
        "  last sign-in    signed out",
        "The imported account, which gets the sign-in:",
        f"  id              {target.id}",
        f"  e-mail          {target.email or 'none'}",
        f"  holds           {', '.join(f'{table} {count}' for table, count in target.rows.items())}",
        f"  diary           {days['first']} to {days['last']}",
    ]
    if others:
        lines.append(f"CAREFUL: {len(others)} more fresh account(s): " + ", ".join(account_code(o.id) for o in others))
    return "\n".join(lines)


def _expected_answer(target: Account) -> str:
    return target.email or str(target.id)


async def link(conn, source_id: uuid.UUID, target_id: uuid.UUID, confirm: Callable[[str, str], bool]) -> bool:
    """`confirm(text, answer)` shows the text and returns whether the operator typed the answer."""
    source, target = await _checked(conn, source_id, target_id)
    if not confirm(await _describe(conn, source, target), _expected_answer(target)):
        return False
    async with conn.transaction(isolation="read_committed"):
        await _lock(conn, source_id, target_id)
        # Minutes may have passed: everything is checked again, now that nobody else can write.
        _, locked_target = await _checked(conn, source_id, target_id)
        if (locked_target.rows, locked_target.revision) != (target.rows, target.revision):
            raise LinkRefused("the target changed while you were reading: start again")
        await conn.execute("INSERT INTO account_links (source_id, target_id, revision_at_link) VALUES ($1, $2, $3)",
                           source_id, target_id, target.revision)
        moved = await conn.fetchrow(
            "DELETE FROM users WHERE id = $1 RETURNING apple_sub, apple_refresh_token", source_id)
        await conn.execute(
            "UPDATE users SET apple_sub = $2, apple_refresh_token = $3, apple_linked_at = now() WHERE id = $1",
            target_id, moved["apple_sub"], moved["apple_refresh_token"])
    return True


async def unlink(conn, target_id: uuid.UUID, confirm: Callable[[str, str], bool], accept_changes: bool = False) -> bool:
    """Takes the Apple identity off again. The data stays. That person signs in as a new, empty account."""
    target, changes = await _unlinkable(conn, target_id, accept_changes)
    text = (f"{target.id}\n  e-mail   {target.email or 'none'}\n  holds    {target.rows}\n"
            f"  changes since the link: {changes}\nIts session ends now and nobody can sign in to it until the next link.")
    if not confirm(text, _expected_answer(target)):
        return False
    async with conn.transaction(isolation="read_committed"):
        await _lock(conn, target_id)
        _, changes_now = await _unlinkable(conn, target_id, accept_changes)
        if changes_now != changes:
            raise LinkRefused("the account changed while you were reading: start again")
        await conn.execute("DELETE FROM sessions WHERE user_id = $1", target_id)
        await conn.execute(
            "UPDATE users SET apple_sub = NULL, apple_refresh_token = NULL, apple_linked_at = NULL WHERE id = $1",
            target_id)
        await conn.execute("UPDATE account_links SET unlinked_at = now() WHERE target_id = $1 AND unlinked_at IS NULL", target_id)
    return True


async def _unlinkable(conn, target_id: uuid.UUID, accept_changes: bool) -> tuple[Account, int]:
    target = await account(conn, target_id)
    at_link = await conn.fetchval(
        "SELECT revision_at_link FROM account_links WHERE target_id = $1 AND unlinked_at IS NULL", target_id)
    if target is None or at_link is None:
        raise LinkRefused("this account was not linked by this command")
    changes = target.revision - at_link
    if changes and not accept_changes:
        raise LinkRefused(f"{changes} change(s) were written since the link and unlinking does not undo them: "
                          "compare with the export, then repeat with --accept-changes")
    return target, changes


async def _lock(conn, *user_ids: uuid.UUID) -> None:
    await conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    await conn.fetch("SELECT id FROM users WHERE id = ANY($1::uuid[]) ORDER BY id FOR UPDATE", list(user_ids))


def ask(text: str, answer: str) -> bool:
    print(text)
    return input(f"Type {answer} to go on: ").strip() == answer


async def main(arguments: argparse.Namespace) -> int:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        if arguments.command == "list":
            for title, accounts in (("fresh", await fresh_accounts(conn)), ("imported", await imported_accounts(conn))):
                for one in accounts:
                    print(f"{title:9} {one.id} {account_code(one.id)} {one.email or '-'} "
                          f"created {one.created_at:%Y-%m-%d %H:%M} {one.rows}")
            return 0
        if arguments.command == "link":
            done = await link(conn, await choose_source(conn, arguments.source), arguments.target, ask)
        else:
            done = await unlink(conn, arguments.target, ask, arguments.accept_changes)
        print("Done." if done else "Nothing was changed.")
        return 0 if done else 1
    except (LinkRefused, OSError, asyncpg.LockNotAvailableError) as refused:
        print(f"Refused: {refused}", file=sys.stderr)
        return 1
    finally:
        await conn.close()


def arguments(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    linking = commands.add_parser("link")
    linking.add_argument("--target", type=uuid.UUID, required=True)
    linking.add_argument("--source")
    unlinking = commands.add_parser("unlink")
    unlinking.add_argument("--target", type=uuid.UUID, required=True)
    unlinking.add_argument("--accept-changes", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(arguments())))
