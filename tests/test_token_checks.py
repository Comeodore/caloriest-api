"""Checking a token can mean a download of Google's keys, so it must not hold up other requests."""
import asyncio
import time

import pytest

SLOW = 0.6
OF_A_USER = [("POST", "/v1/recipe-share"), ("DELETE", "/v1/recipe-share"), ("POST", "/v1/recipe-image"),
             ("DELETE", "/v1/recipe-image"), ("DELETE", "/v1/recipe-image/" + "a" * 22),
             ("POST", "/v1/recipe-image/" + "a" * 22 + "/copy"), ("DELETE", "/v1/account")]


@pytest.mark.parametrize("method, path", [*OF_A_USER, ("GET", "/v1/product?slug=none:1")])
def test_a_slow_check_does_not_hold_up_another_request(api, signed_in, monkeypatch, method, path):
    from firebase_admin import auth as fb_auth

    check = fb_auth.verify_id_token
    monkeypatch.setattr(fb_auth, "verify_id_token", lambda token: time.sleep(SLOW) or check(token))

    async def scenario(client):
        body = {"json": {"v": 1, "d": [{}]}} if method == "POST" else {}
        started = time.monotonic()
        slow = asyncio.create_task(client.request(method, path, headers=signed_in("ann"), **body))
        await asyncio.sleep(0.05)
        other = await client.get("/healthz")
        waited = time.monotonic() - started
        return other.status_code, waited, (await slow).status_code

    status, waited, checked = api.run(scenario)
    assert status == 200
    assert waited < SLOW / 2
    assert checked != 401
