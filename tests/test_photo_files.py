"""The files of the recipe photos beside their rows: what a deletion and the nightly sweep leave on the disk."""
import asyncio
import os
import time
from pathlib import Path

import pytest

from app import main
from app.photos import ASIDE_SECONDS, SweepRefused

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


@pytest.fixture
def folder(photo_folder):
    return photo_folder


@pytest.fixture
def rows(folder):
    """The ids of four photos whose files are there, as the rows of the database name them."""
    ids = [f"photo-{number}" for number in range(4)]
    for photo in ids:
        asyncio.run(main.photos.write(photo, JPEG))
    return ids


def fail(*args):
    raise OSError("the disk is stuck")


def sweep(known, **options):
    return tuple(asyncio.run(main.photos.sweep(set(known), **options)))


def files_in(folder):
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*.jpg"))


def test_a_file_that_the_disk_keeps_goes_with_the_next_clean_up(rows, folder):
    """It is out of sight at once, and gone the next night, not a month later. Also when the clean-up refuses the rest."""
    unlink = Path.unlink
    with pytest.MonkeyPatch.context() as broken:
        broken.setattr(Path, "unlink", lambda path, **more: fail() if path.suffix == ".jpg" else unlink(path, **more))
        asyncio.run(main.photos.remove(rows[:2]))
    assert files_in(folder) == sorted([*(f"deleting/{photo}.jpg" for photo in rows[:2]), *(f"{photo}.jpg" for photo in rows[2:])])
    with pytest.raises(SweepRefused):
        sweep({}, grace=0)
    assert files_in(folder) == sorted(f"{photo}.jpg" for photo in rows[2:])


def test_a_file_without_a_row_waits_a_month(rows, folder):
    lost, *known = rows
    aside = folder / f"aside/{lost}.jpg"
    assert sweep(known) == (0, 0, 0)  # younger than an hour: its upload may still run
    assert sweep(known, grace=0) == (1, 0, 0) and sweep(known, grace=0) == (0, 0, 0)
    for age, left in ((ASIDE_SECONDS - 60, True), (ASIDE_SECONDS + 60, False)):
        os.utime(aside, (time.time() - age,) * 2)
        sweep(known)
        assert aside.exists() == left
    assert files_in(folder) == sorted(f"{photo}.jpg" for photo in known)


def test_a_wrong_database_costs_no_photo(rows, folder):
    """Empty, then one that knows few of the files, then the right one."""
    files = files_in(folder)
    for known in ((), rows[:1]):
        with pytest.raises(SweepRefused, match="none of them was moved"):
            sweep(known, grace=0)
        assert files_in(folder) == files
    assert sweep(rows[:3], grace=0) == (1, 0, 0)
    assert sweep(rows, grace=0) == (0, 1, 0)
    assert files_in(folder) == files


def test_a_deletion_that_was_rolled_back_gives_the_files_back(rows, folder):
    """The machine died before the COMMIT, so the rows are there and the files are set aside."""
    files = files_in(folder)
    asyncio.run(main.photos.set_aside(rows[:2]))
    assert sweep(rows) == (0, 2, 0) and files_in(folder) == files


def test_a_deletion_while_a_clean_up_runs(folder, monkeypatch):
    """The clean-up read the rows before the COMMIT, and puts the file back in the middle of the removal."""
    unlink, moved = Path.unlink, []
    asyncio.run(main.photos.write("one", JPEG))
    asyncio.run(main.photos.set_aside(["one"]))

    def in_between(path, **options):
        unlink(path, **options)
        if path.name == "one.jpg" and not moved:
            moved.append(main.photos._move("one", main.photos.deleting, main.photos.folder))
    monkeypatch.setattr(Path, "unlink", in_between)
    asyncio.run(main.photos.remove(["one"]))
    assert moved and files_in(folder) == []
