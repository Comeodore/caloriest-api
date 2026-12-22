"""Routes for the operator. They take the admin token from the X-Admin-Token header and nowhere else."""
import json
import re

import pytest

from conftest import ADMIN

DOCS = ["/docs", "/openapi.json"]
ROUTES = [("GET", path) for path in (*DOCS, "/v1/backfill/images/status", "/v1/backfill/emoji/status")]
ROUTES += [("POST", path) for path in ("/v1/backfill/images", "/v1/backfill/emoji")]


@pytest.mark.parametrize("method, path", ROUTES)
@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "wrong"}, {"X-Admin-Token": "пароль".encode()}])
def test_the_header_is_required(api, db, method, path, headers):
    db.down = True  # a probe reads the 401 of /docs, so it must not depend on the database
    refused = api.request(method, path, params={"token": "test-admin"}, headers=headers)

    assert refused.status_code == 401
    assert refused.json() == {"error": "unauthorized", "detail": "unauthorized"}


def test_the_docs_page_carries_its_schema(api):
    """A browser cannot send the header, so the saved page has to work on its own."""
    page = api.get("/docs").text
    embedded = json.loads(re.search(r'"spec": (\{.*\}),\n', page).group(1))

    assert embedded == api.get("/openapi.json").json()
    assert "/v1/search" in embedded["paths"]
    assert ADMIN["X-Admin-Token"] not in page
