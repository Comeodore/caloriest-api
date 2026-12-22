import pytest
from fastapi import HTTPException

from app import auth


def allowed(given, expected="s3cret"):
    try:
        auth.verify_request_auth(None, given, "project", expected)
        return True
    except HTTPException as e:
        assert e.status_code == 401
        return False


def test_admin_token():
    assert allowed("s3cret")
    assert not allowed("s3cret ")
    assert not allowed("S3cret")
    assert not allowed("")
    assert not allowed(None)


def test_no_admin_token_configured_admits_nobody():
    assert not allowed("", expected="")
    assert not allowed(None, expected="")
    assert not allowed("anything", expected="")


@pytest.mark.parametrize("given", ["пароль", "s3cret\u00e9", "\udcff"])
def test_admin_token_may_hold_any_characters(given):
    assert not allowed(given)
    assert allowed(given, expected=given)


def test_admin_token_is_compared_in_constant_time(monkeypatch):
    compared = []

    def compare(a, b):
        compared.append((a, b))
        return a == b

    monkeypatch.setattr("secrets.compare_digest", compare)

    assert auth.admin_token_matches("s3cret", "s3cret")
    assert not auth.admin_token_matches("wrong", "s3cret")
    assert allowed("s3cret")
    assert compared == [(b"s3cret", b"s3cret"), (b"wrong", b"s3cret"), (b"s3cret", b"s3cret")]
