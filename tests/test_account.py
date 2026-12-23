import asyncio
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from google.api_core.exceptions import InvalidArgument, ServiceUnavailable

from app import auth, main
from app.firestore_client import FirestoreClient
from app.photos import ASIDE_SECONDS, SweepRefused
from conftest import ADMIN

SUBCOLLECTIONS = ("diary", "foods", "dishes", "ingredients", "weights", "private")


class Store:
    """The part of a Firestore client that deleting an account needs, over a set of document paths."""

    def __init__(self, *paths):
        self.docs = set(paths)
        self.commits_left = None
        self.stray = []

    def collection(self, name):
        return Collection(self, name)

    def batch(self):
        return Batch(self)


class Document:
    def __init__(self, store, path):
        self._store = store
        self.path = path

    def collections(self):
        below = [path[len(self.path) + 1 :] for path in self._store.docs if path.startswith(f"{self.path}/")]
        return [Collection(self._store, f"{self.path}/{name}") for name in sorted({rest.split("/")[0] for rest in below})]

    def delete(self):
        self._store.docs.discard(self.path)


class Collection:
    def __init__(self, store, path):
        self._store = store
        self._path = path

    def document(self, name):
        return Document(self._store, f"{self._path}/{name}")

    def recursive(self):
        return self

    def select(self, fields):
        assert fields == ["__name__"]
        return self

    def stream(self):
        paths = sorted(path for path in self._store.docs if path.startswith(f"{self._path}/")) + self._store.stray
        return iter([type("Snapshot", (), {"reference": Document(self._store, path)}) for path in paths])


class Batch:
    def __init__(self, store):
        self._store = store
        self._paths = []

    def delete(self, reference):
        self._paths.append(reference.path)

    def commit(self):
        if len(self._paths) > 500:
            raise InvalidArgument("maximum 500 writes allowed per request")
        if self._store.commits_left == 0:
            raise ServiceUnavailable("try again")
        if self._store.commits_left:
            self._store.commits_left -= 1
        self._store.docs.difference_update(self._paths)


def account(uid, entries=2):
    paths = [f"users/{uid}"]
    for name in SUBCOLLECTIONS:
        paths += [f"users/{uid}/{name}/{i}" for i in range(entries)]
    return paths + [f"users/{uid}/dishes/0/photos/p/sizes/s"]


def client_for(store):
    client = FirestoreClient()
    client._db = store
    return client


def test_deletes_the_whole_account_and_nothing_else():
    others = account("annabel") + account("an") + ["shared/ann", "shared/ann/foods/1"]
    store = Store(*account("ann", entries=250), *others)

    deleted = asyncio.run(asyncio.to_thread(client_for(store).delete_user, "ann"))

    assert store.docs == set(others)
    assert deleted == 6 * 250 + 1


def test_deletes_what_is_left_below_a_missing_user_document():
    store = Store("users/ann/diary/1", "users/ann/private/profile", "users/bob")

    client_for(store).delete_user("ann")

    assert store.docs == {"users/bob"}


def test_deleting_twice_is_safe():
    store = Store(*account("ann"), "users/bob")
    client = client_for(store)

    assert client.delete_user("ann") == 13
    assert client.delete_user("ann") == 0
    assert store.docs == {"users/bob"}


def test_a_failure_is_raised_and_the_next_call_finishes():
    store = Store(*account("ann", entries=250))
    store.commits_left = 1
    client = client_for(store)

    with pytest.raises(ServiceUnavailable):
        client.delete_user("ann")
    assert "users/ann" in store.docs

    store.commits_left = None
    client.delete_user("ann")
    assert store.docs == set()


def test_refuses_to_delete_outside_the_account():
    store = Store(*account("ann"), "users/bob/foods/1")
    store.stray = ["users/bob/foods/1"]
    before = set(store.docs)

    with pytest.raises(RuntimeError):
        client_for(store).delete_user("ann")
    assert store.docs == before


@pytest.mark.parametrize("uid", ["", None, "/", "ann/foods/1", "ann/", "/ann"])
def test_refuses_an_id_that_is_not_one_account(uid):
    store = Store(*account("ann"))

    with pytest.raises(ValueError):
        client_for(store).delete_user(uid)
    assert store.docs == set(account("ann"))


def test_deleting_without_a_connection_fails():
    with pytest.raises(RuntimeError):
        FirestoreClient().delete_user("ann")


def session(authorization):
    return auth.verify_bearer_session(authorization, "project")


def test_session_gives_the_user_and_the_time_of_sign_in(signed_in):
    uid, auth_time = session(signed_in("ann")["Authorization"])

    assert uid == "ann"
    assert abs(time.time() - auth_time) < 60


@pytest.mark.parametrize("authorization", [None, "", "Basic ann", "Bearer ", "Bearer bad"])
def test_session_needs_a_valid_token(signed_in, authorization):
    with pytest.raises(HTTPException) as refused:
        session(authorization)
    assert refused.value.status_code == 401


@pytest.mark.parametrize("claims", [{"uid": "ann"}, {"uid": "ann", "auth_time": None}, {"auth_time": 1}])
def test_session_without_a_user_or_a_sign_in_time_is_refused(signed_in, monkeypatch, claims):
    monkeypatch.setattr("firebase_admin.auth.verify_id_token", lambda token: claims)
    with pytest.raises(HTTPException) as refused:
        session("Bearer ann")
    assert refused.value.status_code == 401


def test_a_refused_token_is_not_logged(signed_in, monkeypatch, caplog):
    def refuse(token):
        raise ValueError(f"Wrong number of segments in token: {token}")

    monkeypatch.setattr("firebase_admin.auth.verify_id_token", refuse)
    for check in (session, lambda token: auth.verify_request_auth(token, None, "project", "admin")):
        with pytest.raises(HTTPException):
            check("Bearer half-a-token")

    assert "ValueError" in caplog.text
    assert "half-a-token" not in caplog.text


JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
SHARE = {"v": 1, "d": [{"n": "Борщ"}]}
INCOMPLETE = (503, {"error": "deletion_incomplete"})


@pytest.fixture
def folder(photo_folder):
    return photo_folder


@pytest.fixture
def store(monkeypatch):
    store = Store(*account("ann"), *account("bob"))
    monkeypatch.setattr(main, "firestore_client", client_for(store))
    return store


@pytest.fixture
def data_of(api, db, store, folder, signed_in):
    """Two accounts with data everywhere; answers what is left of one."""
    for uid in ("ann", "bob"):
        for _ in range(2):
            assert api.post("/v1/recipe-share", json=SHARE, headers=signed_in(uid)).status_code == 200
            assert api.post("/v1/recipe-image", content=JPEG, headers=signed_in(uid)).status_code == 200
    owners = {image_id: row["owner_uid"] for image_id, row in db.recipe_images.items()}

    def left(uid):
        return {
            "documents": len([path for path in store.docs if path.split("/")[1] == uid]),
            "photos": len([row for row in db.recipe_images.values() if row["owner_uid"] == uid]),
            "files": len([path for path in folder.glob("*.jpg") if owners[path.stem] == uid]),
            "shares": len([row for row in db.shares.values() if row["owner_uid"] == uid]),
        }

    return left


NOTHING = {"documents": 0, "photos": 0, "files": 0, "shares": 0}
EVERYTHING = {"documents": 14, "photos": 2, "files": 2, "shares": 2}


@pytest.fixture
def delete_account(api, signed_in):
    def delete(uid="ann", seconds_ago=0):
        answer = api.delete("/v1/account", headers=signed_in(uid, seconds_ago))
        return answer.status_code, answer.json()

    return delete


def test_an_account_is_deleted_everywhere_and_no_other(data_of, delete_account):
    assert data_of("ann") == data_of("bob") == EVERYTHING

    assert delete_account("ann") == (200, {"deleted": True})
    assert (data_of("ann"), data_of("bob")) == (NOTHING, EVERYTHING)
    assert delete_account("ann") == (200, {"deleted": True})
    assert (data_of("ann"), data_of("bob")) == (NOTHING, EVERYTHING)


def test_only_a_user_who_signed_in_a_moment_ago_can_delete_the_account(api, data_of, delete_account, signed_in):
    assert delete_account("ann", seconds_ago=590) == (200, {"deleted": True})

    status, body = delete_account("bob", seconds_ago=610)
    assert (status, body["error"]) == (401, "reauth_required")
    for headers in ({}, ADMIN, signed_in("bad"), {**ADMIN, **signed_in("bad")}):
        refused = api.delete("/v1/account", headers=headers)
        assert (refused.status_code, refused.json()["error"]) == (401, "unauthorized")
    assert data_of("bob") == EVERYTHING


def test_firestore_goes_first(data_of, delete_account, store):
    store.commits_left = 0

    assert delete_account() == INCOMPLETE
    assert data_of("ann") == EVERYTHING

    store.commits_left = None
    assert delete_account() == (200, {"deleted": True})
    assert (data_of("ann"), data_of("bob")) == (NOTHING, EVERYTHING)


def test_without_firestore_nothing_is_deleted(data_of, delete_account, monkeypatch):
    monkeypatch.setattr(main, "firestore_client", FirestoreClient())
    assert delete_account() == INCOMPLETE
    assert data_of("ann") == EVERYTHING


def fail(*args):
    raise OSError("users/ann is stuck")


async def fail_later(*args):
    fail()


@pytest.mark.parametrize("owner, method, failure, left", [
    ("db", "delete_recipe_images_of_owner", fail_later, {"photos": 2, "files": 2, "shares": 2}),
    ("db", "delete_shares_for_owner", fail_later, {"photos": 0, "files": 0, "shares": 2}),
])
def test_a_repeat_finishes_what_a_failure_left(data_of, delete_account, caplog, owner, method, failure, left):
    with pytest.MonkeyPatch.context() as broken:
        broken.setattr(getattr(main, owner), method, failure)
        assert delete_account() == INCOMPLETE
    assert data_of("ann") == {"documents": 0, **left}
    assert "ann" not in "".join(record.getMessage() for record in caplog.records if record.name.startswith("app."))

    assert delete_account() == (200, {"deleted": True})
    assert (data_of("ann"), data_of("bob")) == (NOTHING, EVERYTHING)


def sweep(known, **options):
    return tuple(asyncio.run(main.photos.sweep(set(known), **options)))


def files_in(folder):
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*.jpg"))


def test_a_file_that_the_disk_keeps_goes_with_the_next_clean_up(data_of, delete_account, db, folder):
    """It is out of sight at once, and gone the next night, not a month later. Also when the clean-up refuses the rest."""
    unlink = Path.unlink
    with pytest.MonkeyPatch.context() as broken:
        broken.setattr(Path, "unlink", lambda path, **more: fail() if path.suffix == ".jpg" else unlink(path, **more))
        assert delete_account() == (200, {"deleted": True})
    assert data_of("ann") == NOTHING and len(list((folder / "deleting").iterdir())) == 2
    with pytest.raises(SweepRefused):
        sweep({}, grace=0)
    assert list((folder / "deleting").iterdir()) == []
    assert data_of("bob") == EVERYTHING


def test_a_file_without_a_row_waits_a_month(data_of, db, folder):
    rows = set(db.recipe_images)
    lost = sorted(rows)[0]
    rows.remove(lost)
    aside = folder / f"aside/{lost}.jpg"
    assert sweep(rows) == (0, 0, 0)  # younger than an hour: its upload may still run
    assert sweep(rows, grace=0) == (1, 0, 0) and sweep(rows, grace=0) == (0, 0, 0)
    for age, left in ((ASIDE_SECONDS - 60, True), (ASIDE_SECONDS + 60, False)):
        os.utime(aside, (time.time() - age,) * 2)
        sweep(rows)
        assert aside.exists() == left
    assert files_in(folder) == sorted(f"{photo}.jpg" for photo in rows)


def test_a_wrong_database_costs_no_photo(data_of, db, folder):
    """Empty, then one that knows few of the files, then the right one."""
    everybody, files = sorted(db.recipe_images), files_in(folder)
    for known in ((), everybody[:1]):
        with pytest.raises(SweepRefused, match="none of them was moved"):
            sweep(known, grace=0)
        assert files_in(folder) == files
    assert sweep(everybody[:3], grace=0) == (1, 0, 0)
    assert sweep(everybody, grace=0) == (0, 1, 0)
    assert files_in(folder) == files


def test_a_deletion_that_was_rolled_back_gives_the_files_back(data_of, db, folder):
    """The machine died before the COMMIT, so the rows are there and the files are set aside."""
    everybody, files = sorted(db.recipe_images), files_in(folder)
    asyncio.run(main.photos.set_aside(everybody[:2]))
    assert sweep(everybody) == (0, 2, 0) and files_in(folder) == files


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


@pytest.mark.parametrize("method, path, content", [
    ("POST", "/v1/recipe-share", None), ("DELETE", "/v1/recipe-share", None), ("POST", "/v1/recipe-image", JPEG),
    ("POST", "/v1/recipe-image/{photo}/copy", None), ("DELETE", "/v1/recipe-image/{photo}", None), ("DELETE", "/v1/recipe-image", None)])
def test_an_account_that_was_imported_is_changed_by_no_old_build(api, db, data_of, signed_in, method, path, content):
    photo = next(i for i, row in db.recipe_images.items() if row["owner_uid"] == "ann")
    db.moved.add("ann")
    more = {"content": content} if content else {"json": SHARE} if method == "POST" else {}
    refused = api.request(method, path.format(photo=photo), headers=signed_in("ann"), **more)
    assert (refused.status_code, refused.json()["error"]) == (409, "account_moved")
    assert (data_of("ann"), data_of("bob")) == (EVERYTHING, EVERYTHING)
    assert api.request(method, path.format(photo=photo), headers=signed_in("bob"), **more).status_code == 200


def test_an_account_that_will_move_is_frozen_before_the_import(api, db, data_of, delete_account, signed_in, monkeypatch):
    """Deleted between the export and the import, it would be imported anyway."""
    monkeypatch.setattr(main.settings, "moved_uids", "someone, ann\n")
    status, body = delete_account("ann")
    assert (status, body["error"]) == (503, "account_moved")
    assert api.delete("/v1/recipe-image", headers=signed_in("ann")).status_code == 409
    assert (data_of("ann"), data_of("bob")) == (EVERYTHING, EVERYTHING)
    assert delete_account("bob") == (200, {"deleted": True})


def test_an_account_that_was_imported_is_not_deleted_by_an_old_build(db, data_of, delete_account):
    """503: at any other refusal the installed app erases the account by itself and removes the sign-in."""
    db.moved.add("ann")
    status, body = delete_account("ann")
    assert (status, body["error"]) == (503, "account_moved")
    assert (data_of("ann"), data_of("bob")) == (EVERYTHING, EVERYTHING)
    assert delete_account("bob") == (200, {"deleted": True})


def test_an_account_that_takes_too_long(data_of, delete_account, store, limits, monkeypatch):
    done, delete = threading.Event(), main.firestore_client.delete_user
    monkeypatch.setattr(main.firestore_client, "delete_user", lambda uid: done.wait(5) and delete(uid))
    threading.Timer(0.5, done.set).start()
    limits(account=0.1)

    assert delete_account() == INCOMPLETE
    assert data_of("ann")["photos"] == 2
    assert delete_account() == (200, {"deleted": True})
    assert data_of("ann") == NOTHING


def test_the_log_counts_what_was_deleted(data_of, delete_account, caplog):
    caplog.set_level("INFO")
    delete_account("ann")

    lines = [record.getMessage() for record in caplog.records if record.name.startswith("app.")]
    assert "account deleted documents=13 photos=2 shares=2" in lines[-1]
    assert not any("ann" in line for line in lines)
