"""The step after the restore. restore.sh runs it: restoring is that one command, not this one.

    DATABASE_URL=... python finish_restore.py --photos FOLDER

As caloriest_migrator, while the service stands. One transaction, and safe to repeat:
  * the server gets a new epoch, and every account remembers where it was in the old one: a phone that is ahead of that gives
    its copy back, any other downloads;
  * every session ends, because the backup may hold one that was replaced since.
Then the files of photos without a row are set aside for 30 days (app/photos.py).
"""
import argparse
import asyncio
import os
import uuid
from pathlib import Path
from typing import Callable

import asyncpg

from app.photos import Photos, SweepRefused

BY_HAND = """The backup does not know what happened after it. What of this happened, repeat it:
  * a link or an unlink: the person signs in, then link.py
  * a deletion: the person deletes the account once more, or SELECT erase_account('<id>')
  * an account that was made after the backup starts empty under a new id. Its phone keeps its copy and says so"""


async def finish_restore(conn, new_id: Callable[[], uuid.UUID] = uuid.uuid4) -> None:
    async with conn.transaction():
        await conn.execute(
            "UPDATE users SET lineage = lineage || jsonb_build_object((SELECT epoch FROM server_state), revision)")
        await conn.execute("UPDATE server_state SET epoch = $1", new_id())
        await conn.execute("DELETE FROM sessions")


async def main(folder: Path) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        if not await conn.fetchval("SELECT to_regclass('server_state') IS NOT NULL"):
            print("the backup is from before the accounts: nothing to finish")
            return
        await finish_restore(conn)
        users, links, deleted = await conn.fetchrow(
            "SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM account_links WHERE unlinked_at IS NULL),"
            " (SELECT count(*) FROM deleted_accounts)")
        print(f"A new epoch, and nobody is signed in. In the backup: {users} accounts, {links} links, {deleted} deletions.")
        photos = Photos(folder)
        photos.prepare()
        try:
            known = {row["id"] for row in await conn.fetch("SELECT id FROM recipe_images")}
            print(f"{(await photos.sweep(known, grace=0)).set_aside} photo files without a row set aside")
        except SweepRefused as refused:
            print(f"photo files: {refused}. If this is the right database: python -m app.photos FOLDER --even-most")
        print(BY_HAND)
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--photos", type=Path, required=True)
    asyncio.run(main(parser.parse_args().photos))
