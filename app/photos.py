"""The files of the recipe photos. The row in recipe_images says which photo is shown and whose it is.

    python -m app.photos FOLDER               what the service does every night. Exit code 1 and one line when it refuses
    python -m app.photos FOLDER --even-most   also when most files have no row, after a look that the database is the right one

    <id>.jpg              a photo that is served
    deleting/<id>.jpg     set aside by a deletion that is under way or could not finish
    aside/<id>.jpg        without a row, deleted after 30 days: the database may be the wrong one for an hour
"""
import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import NamedTuple, Optional

import asyncpg

logger = logging.getLogger(__name__)

GRACE_SECONDS = 3600  # an upload writes the file first and the row after it
ASIDE_SECONDS = 30 * 24 * 3600


class SweepRefused(Exception):
    """Most files have no row. It is more likely that this is not their database."""


class Swept(NamedTuple):
    set_aside: int
    put_back: int
    removed: int


class Photos:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.aside, self.deleting = self.folder / "aside", self.folder / "deleting"

    def prepare(self) -> None:
        for path in (self.folder, self.aside, self.deleting):
            path.mkdir(parents=True, exist_ok=True)

    def path_for(self, photo_id: str) -> Path:
        return self.folder / f"{photo_id}.jpg"

    async def write(self, photo_id: str, data: bytes) -> None:
        def write():
            path = self.path_for(photo_id)
            half = path.with_suffix(".tmp")
            half.write_bytes(data)
            half.replace(path)
        await asyncio.to_thread(write)

    async def copy(self, photo_id: str, new_id: str) -> Optional[int]:
        """Its size, or None when the file is not there."""
        try:
            data = await asyncio.to_thread(self.path_for(photo_id).read_bytes)
        except FileNotFoundError:
            return None
        await self.write(new_id, data)
        return len(data)

    async def set_aside(self, photo_ids: list[str]) -> None:
        """For a deletion, before its COMMIT: a file system cannot roll back. All of them or an OSError. A file that is not
        there is no error: its photo is gone already."""
        def move():
            for photo_id in photo_ids:
                self._move(photo_id, self.folder, self.deleting)
        await asyncio.to_thread(move)

    async def put_back(self, photo_ids: list[str]) -> None:
        """The deletion was rolled back. As many as it can: one that fails must not keep the others away."""
        def move():
            for photo_id in photo_ids:
                self._try(self._move, photo_id, self.deleting, self.folder)
        await asyncio.to_thread(move)

    async def remove(self, photo_ids: list[str]) -> None:
        """After the COMMIT. Out of sight first: what the disk keeps after that waits in deleting/ for the next sweep, and
        not for a month. The others go."""
        def remove():
            for photo_id in photo_ids:
                self._try(self._move, photo_id, self.folder, self.deleting)
                self._try(self._remove, photo_id)
        await asyncio.to_thread(remove)

    async def sweep(self, known: set[str], grace: float = GRACE_SECONDS, even_most: bool = False) -> Swept:
        """`known`: the ids of all rows. Every night, and with no grace after a restore, when the service stands."""
        return await asyncio.to_thread(self._sweep, known, grace, even_most)

    def _sweep(self, known: set[str], grace: float, even_most: bool) -> Swept:
        files, aside, deleting = [{path.stem for path in folder.glob("*.jpg")} for folder in (self.folder, self.aside, self.deleting)]
        back = (aside | deleting) & known
        for photo_id in back:
            self._try(self._move, photo_id, self.deleting, self.folder)
            self._try(self._move, photo_id, self.aside, self.folder)
        gone = deleting - known  # whatever else is refused
        for photo_id in gone:
            self._try(self._remove, photo_id)

        unknown = files - known
        if unknown and not even_most and (not known or 2 * len(unknown) > len(files)):
            raise SweepRefused(f"{len(unknown)} of {len(files)} photo files have no row in this database, none of them was moved")
        moved = [photo_id for photo_id in unknown if self._older(self.path_for(photo_id), grace)]
        for photo_id in moved:
            self._move(photo_id, self.folder, self.aside)
        old = [photo_id for photo_id in aside - known if self._older(self.aside / f"{photo_id}.jpg", ASIDE_SECONDS)]
        for photo_id in old:
            self._try(self._remove, photo_id)
        cut_off = [path for path in self.folder.glob("*.tmp") if self._older(path, GRACE_SECONDS)]
        for path in cut_off:
            path.unlink(missing_ok=True)
        return Swept(len(moved), len(back), len(gone) + len(old) + len(cut_off))

    def _remove(self, photo_id: str) -> None:
        # In this order: a sweep that read the rows before the COMMIT may move the file from deleting/ back meanwhile.
        for folder in (self.deleting, self.folder, self.aside):
            (folder / f"{photo_id}.jpg").unlink(missing_ok=True)

    @staticmethod
    def _move(photo_id: str, source: Path, target: Path) -> None:
        try:
            (source / f"{photo_id}.jpg").rename(target / f"{photo_id}.jpg")
            os.utime(target / f"{photo_id}.jpg")  # the 30 days count from here
        except FileNotFoundError:
            pass

    @staticmethod
    def _older(path: Path, seconds: float) -> bool:
        return path.exists() and path.stat().st_mtime <= time.time() - seconds

    @staticmethod
    def _try(work, *arguments) -> None:
        try:
            work(*arguments)
        except OSError as error:
            logger.error(f"a photo file is left for the next sweep: {type(error).__name__}")


async def main(arguments: argparse.Namespace) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        photos = Photos(arguments.folder)
        photos.prepare()
        print(await photos.sweep({row["id"] for row in await conn.fetch("SELECT id FROM recipe_images")}, even_most=arguments.even_most))
    except SweepRefused as refused:
        sys.exit(f"Refused: {refused}")
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--even-most", action="store_true")
    asyncio.run(main(parser.parse_args()))
