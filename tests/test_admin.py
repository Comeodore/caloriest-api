import pytest

from app.auth import admin_token_matches

PATHS = ["/docs", "/openapi.json"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}, {"X-Admin-Token": "пароль".encode()}])
def test_the_header_is_required(api, db, path, headers):
    db.down = True  # a probe reads the 401 of /docs, so it must not depend on the database
    refused = api.get(path, params={"token": "test-admin"}, headers=headers)

    assert refused.status_code == 401
    assert refused.json() == {"error": "unauthorized", "detail": "unauthorized"}


@pytest.mark.parametrize("given", ["", None, "anything"])
def test_no_admin_token_configured_admits_nobody(given):
    assert not admin_token_matches(given, "")
