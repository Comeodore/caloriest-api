"""The error codes an app can rely on. What the installed app reads today stays next to them."""
import pytest

from conftest import ADMIN

LOOKUPS = ["/v1/search?q=x", "/v1/product?slug=zakaz:1", "/v1/barcode/1", "/v1/ai?q=x"]
OF_A_USER = [("POST", "/v1/recipe-share"), ("DELETE", "/v1/recipe-share"), ("POST", "/v1/recipe-image"),
             ("DELETE", "/v1/recipe-image"), ("DELETE", "/v1/recipe-image/" + "a" * 22),
             ("POST", "/v1/recipe-image/" + "a" * 22 + "/copy"), ("DELETE", "/v1/account")]


@pytest.mark.parametrize("path", LOOKUPS)
def test_a_lookup_without_a_valid_token(api, signed_in, path):
    for headers in ({}, signed_in("bad")):
        refused = api.get(path, headers=headers)
        assert refused.status_code == 401
        assert refused.json() == {"error": "unauthorized", "detail": "unauthorized"}


@pytest.mark.parametrize("method, path", OF_A_USER)
def test_a_users_own_route_without_a_valid_token(api, signed_in, method, path):
    body = {"json": {"v": 1, "d": [{}]}} if method == "POST" else {}
    for headers, detail in (({}, "missing_token"), (ADMIN, "missing_token"), (signed_in("bad"), "invalid_token")):
        refused = api.request(method, path, headers=headers, **body)
        assert refused.status_code == 401
        assert refused.json() == {"error": "unauthorized", "detail": detail}


def test_other_errors_keep_their_body(api):
    assert api.get("/v1/nothing").json() == {"detail": "Not Found"}
    assert "detail" in api.get("/v1/search").json()


@pytest.mark.parametrize("message, seconds", [
    ("429 RESOURCE_EXHAUSTED. {'error': {'details': [{'retryDelay': '17s'}]}}", "17"),
    ("429 RESOURCE_EXHAUSTED. Please retry in 41.237s.", "42"),
    ("429 RESOURCE_EXHAUSTED. {'error': {'details': [{'retryDelay': '0s'}]}}", "1"),
    ("429 RESOURCE_EXHAUSTED", "60"),
])
def test_too_many_questions_for_gemini(api, gemini, message, seconds):
    gemini.answers["борщ"] = RuntimeError(message)
    limited = api.get("/v1/ai", params={"q": "борщ"})

    assert limited.status_code == 429
    assert limited.json() == {"error": "rate_limited", "found": False, "query": "борщ", "reason": "ai_rate_limited"}
    assert limited.headers["Retry-After"] == seconds
