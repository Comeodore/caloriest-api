import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.apple import KEY_REFETCH_SECONDS, REVOKE_URL, TOKEN_URL, Apple, AppleRefused, AppleUnavailable
from app.apple_client import AppleHttp, apple_from
from app.config import Settings
from fake_apple import BUNDLE_ID, NONCE


def forged(header: dict, claims: dict, signature: bytes = b"") -> str:
    def part(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return ".".join([part(json.dumps(header).encode()), part(json.dumps(claims).encode()), part(signature)])


def verify(fake, token, nonce=NONCE):
    return asyncio.run(fake.service().verify(token, nonce))


def refused(fake, token, nonce=NONCE):
    with pytest.raises(AppleRefused) as refusal:
        verify(fake, token, nonce)
    return str(refusal.value)


def test_a_good_token(fake):
    identity = verify(fake, fake.token("person-1"))
    assert (identity.sub, identity.email) == ("person-1", "person-1@example.com")


@pytest.mark.parametrize("changes, reason", [
    ({"aud": "com.example.other"}, "InvalidAudienceError"),
    ({"aud": None}, "MissingRequiredClaimError"),
    ({"iss": "https://accounts.google.com"}, "InvalidIssuerError"),
    ({"iss": "https://securetoken.google.com/some-project"}, "InvalidIssuerError"),
    ({"exp": int(time.time()) - 120}, "ExpiredSignatureError"),
    ({"exp": None}, "MissingRequiredClaimError"),
    ({"iat": int(time.time()) + 600}, "ImmatureSignatureError"),
    ({"sub": None}, "MissingRequiredClaimError"),
    ({"sub": ""}, "sub"),
    ({"nonce": None}, "nonce"),
    ({"nonce": "another-raw-nonce-of-the-phone-0123456789"}, "nonce"),
])
def test_wrong_claims(fake, changes, reason):
    assert refused(fake, jwt.encode(
        {k: v for k, v in {**fake.claims(), **changes}.items() if v is not None},
        fake.key, algorithm="RS256", headers={"kid": fake.kid})) == reason


def test_a_clock_that_is_a_minute_off_is_accepted(fake):
    now = int(time.time())
    assert verify(fake, fake.token(iat=now + 40))
    assert verify(fake, fake.token(exp=now - 40))


def test_the_raw_nonce_inside_the_token_is_not_accepted(fake):
    """The phone must give Apple the hash. Were the raw value there, whoever saw the token would know the nonce."""
    assert refused(fake, jwt.encode({**fake.claims(), "nonce": NONCE}, fake.key, algorithm="RS256",
                                    headers={"kid": fake.kid})) == "nonce"


@pytest.mark.parametrize("nonce", ["", "short", None, hashlib.sha256(NONCE.encode()).hexdigest()])
def test_a_useless_nonce(fake, nonce):
    """The last one is the hash, which anybody who holds the token can read out of it."""
    assert "nonce" in refused(fake, fake.token(), nonce)


def test_alg_none(fake):
    for alg in ("none", "None", "NONE"):
        assert refused(fake, forged({"alg": alg, "kid": fake.kid}, fake.claims())) == "header"


def test_hs256_with_the_public_key_as_the_secret(fake):
    header, claims = {"alg": "HS256", "kid": fake.kid}, fake.claims()
    unsigned = forged(header, claims).rsplit(".", 1)[0]
    signature = hmac.new(fake.public_pem(), unsigned.encode(), hashlib.sha256).digest()
    assert refused(fake, forged(header, claims, signature)) == "header"


def test_signed_with_another_key_under_a_known_kid(fake):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert refused(fake, fake.token(key=other)) == "InvalidSignatureError"


def test_a_changed_body(fake):
    header, _, signature = fake.token().split(".")
    body = base64.urlsafe_b64encode(json.dumps(fake.claims("person-2")).encode()).rstrip(b"=").decode()
    assert refused(fake, f"{header}.{body}.{signature}") == "InvalidSignatureError"


@pytest.mark.parametrize("token", ["", "x", "a.b.c", "é.é.é", "a" * 9000, None, 7])
def test_garbage(fake, token):
    refused(fake, token)


def test_a_header_without_a_kid(fake):
    assert refused(fake, jwt.encode(fake.claims(), fake.key, algorithm="RS256")) == "header"


# -- the keys

def test_keys_are_downloaded_once(fake):
    async def go():
        service = fake.service()
        await asyncio.gather(*(service.verify(fake.token(), NONCE) for _ in range(20)))
    asyncio.run(go())
    assert fake.key_downloads == 1


def test_an_unknown_kid_causes_one_download_a_minute(fake):
    async def go():
        service = fake.service()
        await service.verify(fake.token(), NONCE)
        fake.now += KEY_REFETCH_SECONDS
        for _ in range(50):
            with pytest.raises(AppleRefused):
                await service.verify(fake.token(kid="MADEUP"), NONCE)
    asyncio.run(go())
    assert fake.key_downloads == 2


def test_apple_changes_its_key(fake):
    async def go():
        service = fake.service()
        await service.verify(fake.token(), NONCE)
        fake.now += KEY_REFETCH_SECONDS
        fake.key, fake.kid = rsa.generate_private_key(public_exponent=65537, key_size=2048), "KEY2"
        assert (await service.verify(fake.token(), NONCE)).sub == "person-1"
    asyncio.run(go())


@pytest.mark.parametrize("answer", [
    TimeoutError(), ConnectionError(), (503, None), (200, None), (200, []), (200, {}), (200, {"keys": []}),
    (200, {"keys": [{}]}), (200, {"keys": ["x"]}), (200, {"keys": [{"kty": "RSA", "alg": "RS256", "kid": "K"}]}),
])
def test_old_keys_stay_when_the_download_fails(fake, answer):
    async def go():
        service = fake.service()
        await service.verify(fake.token(), NONCE)
        fake.now += KEY_REFETCH_SECONDS
        fake.keys_answer = answer
        with pytest.raises(AppleUnavailable):
            await service.verify(fake.token(kid="KEY2"), NONCE)
        assert await service.verify(fake.token(), NONCE)
        with pytest.raises(AppleUnavailable):        # within the minute: still not a verdict about the person
            await service.verify(fake.token(kid="KEY2"), NONCE)
        assert fake.key_downloads == 2
    asyncio.run(go())


# -- the code and the client secret

def test_client_secret(fake):
    secret = fake.service().client_secret()
    claims = jwt.decode(secret, fake.p8_public, algorithms=["ES256"], audience="https://appleid.apple.com")
    assert jwt.get_unverified_header(secret) == {"alg": "ES256", "kid": "P8KEY12345", "typ": "JWT"}
    assert claims["iss"] == "TEAM123456" and claims["sub"] == BUNDLE_ID
    assert claims["exp"] - claims["iat"] == 300


def test_exchange_and_revoke_send_what_apple_documents(fake):
    async def go():
        service = fake.service()
        _, refresh = await service.sign_in(*fake.sheet())
        assert await service.revoke(refresh)
    asyncio.run(go())
    (token_url, token_form), (revoke_url, revoke_form) = fake.forms
    assert token_url == TOKEN_URL and token_form["grant_type"] == "authorization_code"
    assert set(token_form) == {"client_id", "client_secret", "code", "grant_type"}
    assert revoke_url == REVOKE_URL and revoke_form["token_type_hint"] == "refresh_token"
    assert set(revoke_form) == {"client_id", "client_secret", "token", "token_type_hint"}


def test_a_code_works_once(fake):
    async def go():
        service, sheet = fake.service(), fake.sheet()
        await service.sign_in(*sheet)
        with pytest.raises(AppleRefused):
            await service.sign_in(*sheet)
    asyncio.run(go())


def test_the_code_of_another_person(fake):
    """A stolen identity token with its nonce, sent with the thief's own code."""
    async def go():
        token, _, nonce = fake.sheet("victim")
        _, code, _ = fake.sheet("thief")
        with pytest.raises(AppleRefused, match="another person"):
            await fake.service().sign_in(token, code, nonce)
    asyncio.run(go())


@pytest.mark.parametrize("answer", [
    TimeoutError(), ConnectionError(), (500, None), (429, None), (400, {"error": "invalid_client"}),
    (400, None), (200, {}), (200, {"id_token": "x"}), (200, None),
])
def test_an_exchange_that_says_nothing_about_the_person(fake, answer):
    fake.token_answer = answer
    with pytest.raises(AppleUnavailable):
        asyncio.run(fake.service().sign_in(*fake.sheet()))


def test_nothing_secret_is_logged(fake, caplog):
    caplog.set_level(logging.DEBUG)
    fake.token_answer = (400, {"error": "invalid_client"})
    token, code, nonce = fake.sheet()
    with pytest.raises(AppleUnavailable):
        asyncio.run(fake.service().sign_in(token, code, nonce))
    assert caplog.text and not any(secret in caplog.text for secret in (token, code, nonce, "person-1"))


# -- the connection, and a server without a key

def settings(file, **changes):
    return Settings(_env_file=None, database_url="postgresql://unused.invalid/none", **{
        "apple_team_id": "TEAM123456", "apple_key_id": "P8KEY12345", "apple_key_file": str(file), **changes})


def test_without_a_key_nobody_signs_in_and_the_service_runs(fake, tmp_path, caplog):
    key = tmp_path / "apple-key.p8"
    key.write_text(fake.config.private_key)
    assert isinstance(apple_from(settings(key), fake), Apple)
    broken = tmp_path / "broken.p8"
    broken.write_text("-----BEGIN PRIVATE KEY-----\nhalf-a-key\n")
    for wrong in (settings(tmp_path / "missing.p8"), settings(broken), settings(key, apple_team_id=""), settings(key, apple_key_id="")):
        apple = apple_from(wrong, fake)
        with pytest.raises(AppleUnavailable):
            asyncio.run(apple.sign_in(*fake.sheet()))
        assert asyncio.run(apple.revoke("token")) is False
    assert "half-a-key" not in caplog.text


@pytest.mark.parametrize("answer, expected", [
    (httpx.Response(200, json={"keys": []}), (200, {"keys": []})), (httpx.Response(502, text="<html>"), (502, None)),
    (httpx.Response(200), (200, None)), (httpx.ReadTimeout("slow"), OSError), (httpx.ConnectError("away"), OSError)])
def test_what_the_connection_makes_of_an_answer(answer, expected):
    def apple(request):
        if isinstance(answer, Exception):
            raise answer
        assert request.content in (b"", b"code=a+b")
        return answer
    http = AppleHttp()
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(apple))
    for call in (http.get("https://apple.test/keys"), http.post("https://apple.test/token", {"code": "a b"})):
        if expected is OSError:
            with pytest.raises(OSError):
                asyncio.run(call)
        else:
            assert asyncio.run(call) == expected
