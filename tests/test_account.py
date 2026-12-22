import asyncio
import time

import pytest
from fastapi import HTTPException
from google.api_core.exceptions import InvalidArgument, ServiceUnavailable

from app import auth
from app.firestore_client import FirestoreClient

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
