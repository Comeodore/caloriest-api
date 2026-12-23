"""The connection to Apple for app/apple.py, and what stands in for it while the server has no key."""
import logging
from pathlib import Path
from typing import Any, Optional

import httpx

from app.apple import Apple, AppleConfig, AppleUnavailable
from app.config import Settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0  # one request; a sign-in makes one or two, and the app waits 30


class AppleHttp:
    def __init__(self):
        self._client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS)

    async def close(self) -> None:
        await self._client.aclose()

    async def get(self, url: str) -> tuple[int, Any]:
        return await self._answer("GET", url)

    async def post(self, url: str, form: dict) -> tuple[int, Any]:
        return await self._answer("POST", url, data=form)

    async def _answer(self, method: str, url: str, **more) -> tuple[int, Any]:
        try:
            answer = await self._client.request(method, url, **more)
        except httpx.HTTPError as error:
            raise ConnectionError(type(error).__name__) from None
        try:
            return answer.status_code, answer.json()
        except ValueError:
            return answer.status_code, None


class NoApple:
    """No sign-in, so nobody has a token to revoke either."""

    async def sign_in(self, identity_token: str, code: str, nonce: str):
        raise AppleUnavailable("not configured")

    async def revoke(self, refresh_token: str) -> bool:
        return False


def apple_from(settings: Settings, http: AppleHttp) -> "Apple | NoApple":
    """The service starts without the key, and with a wrong one: everything but the sign-in works."""
    key = _key(settings.apple_key_file)
    if not (key and settings.apple_team_id and settings.apple_key_id):
        logger.warning("⚠️ Sign in with Apple is off: APPLE_TEAM_ID, APPLE_KEY_ID or the key file is missing")
        return NoApple()
    apple = Apple(AppleConfig(settings.apple_bundle_id, settings.apple_team_id, settings.apple_key_id, key), http.get, http.post)
    try:
        apple.client_secret()
    except Exception as error:  # its text can hold a part of the key
        logger.error(f"❌ Sign in with Apple is off: the key file is not a key ({type(error).__name__})")
        return NoApple()
    return apple


def _key(file: str) -> Optional[str]:
    try:
        return Path(file).read_text()
    except (OSError, ValueError):
        return None
