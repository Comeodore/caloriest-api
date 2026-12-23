"""Sign in with Apple, the server side: checks the identity token, exchanges the code, revokes.

Nothing here opens a connection. The two HTTP functions are given from outside:
    get(url) -> (status, body)            post(url, form) -> (status, body)
`body` is the parsed JSON, or None when there is none. Both have a timeout of their own and raise OSError
(TimeoutError is one) when no answer came.
"""
import asyncio
import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import jwt

logger = logging.getLogger(__name__)

ISSUER = "https://appleid.apple.com"
KEYS_URL = ISSUER + "/auth/keys"
TOKEN_URL = ISSUER + "/auth/token"
REVOKE_URL = ISSUER + "/auth/revoke"

CLOCK_SKEW_SECONDS = 60
KEY_REFETCH_SECONDS = 60
CLIENT_SECRET_SECONDS = 5 * 60
SHORTEST_NONCE = 32
LONGEST_TOKEN = 8 * 1024

Http = Callable[..., Awaitable[tuple[int, Any]]]


class AppleRefused(Exception):
    """This sign-in is not valid. The person has to go through Apple's sheet again."""


class AppleUnavailable(Exception):
    """Apple did not answer, or our own configuration is wrong. It says nothing about the person."""


@dataclass(frozen=True)
class Identity:
    sub: str
    email: Optional[str]    # shown to the operator only; it never finds an account


@dataclass(frozen=True)
class AppleConfig:
    client_id: str          # the bundle id
    team_id: str
    key_id: str
    private_key: str        # the text of the .p8 file, from a secret


class AppleKeys:
    """Apple's public keys by `kid`. An unknown `kid` causes at most one download in KEY_REFETCH_SECONDS, and a
    download that fails leaves the keys there were."""

    def __init__(self, get: Http, clock: Callable[[], float] = time.monotonic):
        self._get = get
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._asked_at: Optional[float] = None
        self._last_failed = False
        self._lock = asyncio.Lock()

    async def key(self, kid: str) -> jwt.PyJWK:
        if kid not in self._keys:
            async with self._lock:
                due = self._asked_at is None or self._clock() - self._asked_at >= KEY_REFETCH_SECONDS
                if kid not in self._keys and due:
                    self._asked_at = self._clock()
                    self._last_failed = not await self._download()
        if kid in self._keys:
            return self._keys[kid]
        if self._last_failed:
            raise AppleUnavailable("keys")
        raise AppleRefused("unknown key")

    async def _download(self) -> bool:
        try:
            status, body = await self._get(KEYS_URL)
            found = {}
            for item in body["keys"] if status == 200 else []:
                if item.get("kty") == "RSA" and item.get("alg") == "RS256":
                    found[item["kid"]] = jwt.PyJWK(item)
        except (OSError, KeyError, TypeError, AttributeError, jwt.PyJWTError) as error:
            logger.warning(f"apple keys: {type(error).__name__}")
            return False
        if not found:
            logger.warning(f"apple keys: status {status}, no usable key")
            return False
        self._keys = found
        return True


class Apple:
    def __init__(self, config: AppleConfig, get: Http, post: Http, clock: Callable[[], float] = time.monotonic):
        self._config = config
        self._post = post
        self._keys = AppleKeys(get, clock)

    async def sign_in(self, identity_token: str, code: str, nonce: str) -> tuple[Identity, str]:
        """Both proofs of one sign-in: the signed token, and the code that Apple accepts once."""
        identity = await self.verify(identity_token, nonce)
        return identity, await self._exchange(code, identity.sub)

    async def verify(self, identity_token: str, nonce: str) -> Identity:
        if not isinstance(nonce, str) or len(nonce) < SHORTEST_NONCE:
            raise AppleRefused("nonce too short")
        claims = await self._claims(identity_token)
        expected = hashlib.sha256(nonce.encode()).hexdigest()
        given = claims.get("nonce")
        if not isinstance(given, str) or not hmac.compare_digest(given.encode(), expected.encode()):
            raise AppleRefused("nonce")
        email = claims.get("email")
        return Identity(claims["sub"], email if isinstance(email, str) and email else None)

    async def _claims(self, token: str) -> dict:
        if not isinstance(token, str) or len(token) > LONGEST_TOKEN:
            raise AppleRefused("token")
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                raise AppleRefused("header")
            claims = jwt.decode(
                token,
                await self._keys.key(header["kid"]),
                algorithms=["RS256"],
                audience=self._config.client_id,
                issuer=ISSUER,
                leeway=CLOCK_SKEW_SECONDS,
                options={"require": ["iss", "aud", "exp", "iat", "sub"]},
            )
        except jwt.PyJWTError as error:
            raise AppleRefused(type(error).__name__) from None
        if not claims["sub"]:
            raise AppleRefused("sub")
        return claims

    def client_secret(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {"iss": self._config.team_id, "iat": now, "exp": now + CLIENT_SECRET_SECONDS, "aud": ISSUER,
             "sub": self._config.client_id},
            self._config.private_key,
            algorithm="ES256",
            headers={"kid": self._config.key_id},
        )

    async def _exchange(self, code: str, sub: str) -> str:
        """The refresh token. The code must belong to the same person as the identity token."""
        try:
            status, body = await self._call(TOKEN_URL, grant_type="authorization_code", code=code)
        except OSError as error:
            raise AppleUnavailable(type(error).__name__) from None
        body = body if isinstance(body, dict) else {}
        if status == 400 and body.get("error") == "invalid_grant":
            raise AppleRefused("code")
        if status != 200 or not body.get("refresh_token") or not body.get("id_token"):
            # invalid_client is ours: a wrong key, team or bundle id. The person can do nothing about it.
            logger.error(f"apple token: status {status} {body.get('error')}")
            raise AppleUnavailable("token")
        if (await self._claims(body["id_token"]))["sub"] != sub:
            raise AppleRefused("code of another person")
        return body["refresh_token"]

    async def revoke(self, refresh_token: str) -> bool:
        """False when Apple did not confirm. The caller goes on: a deletion never depends on Apple."""
        try:
            status, body = await self._call(REVOKE_URL, token=refresh_token, token_type_hint="refresh_token")
        except OSError as error:
            logger.warning(f"apple revoke: {type(error).__name__}")
            return False
        if status != 200:
            logger.warning(f"apple revoke: status {status} {body.get('error') if isinstance(body, dict) else ''}")
        return status == 200

    async def _call(self, url: str, **form: str) -> tuple[int, Any]:
        return await self._post(
            url, {"client_id": self._config.client_id, "client_secret": self.client_secret(), **form})
