"""Apple for tests. No request leaves the machine.

FakeApple stands behind the real apple.py: it signs tokens, accepts a code once and fails the way a test asks it to.
TrustingApple stands in for apple.py where a test makes thousands of sign-ins: proof("anna") is Anna.
"""
import hashlib
import json
import time
import uuid

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app.apple import ISSUER, KEYS_URL, REVOKE_URL, TOKEN_URL, Apple, AppleConfig, Identity

BUNDLE_ID = "com.example.app"
NONCE = "a-raw-nonce-of-the-phone-0123456789abcdef"


def proof(sub: str) -> tuple[str, str, str]:
    return sub, "", ""


class TrustingApple:
    async def sign_in(self, identity_token, code, nonce):
        return Identity(identity_token, None), "refresh"

    async def revoke(self, refresh_token):
        return True


class FakeApple:
    """Apple's side: signs tokens, accepts a code once, and fails the way a test asks it to."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "KEY1"
        self.keys_answer = None       # a (status, body) or an exception instead of the keys
        self.token_answer = None
        self.revoke_answer = (200, None)
        self.codes = {}
        self.revoked = []
        self.key_downloads = 0
        self.forms = []
        self.now = 0.0
        p8 = ec.generate_private_key(ec.SECP256R1())
        self.p8_public = p8.public_key()
        self.config = AppleConfig(BUNDLE_ID, "TEAM123456", "P8KEY12345", p8.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())

    def service(self) -> Apple:
        return Apple(self.config, self.get, self.post, clock=lambda: self.now)

    def public_pem(self) -> bytes:
        return self.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def key_set(self) -> dict:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}]}

    def claims(self, sub="person-1", nonce=NONCE, **changes) -> dict:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": BUNDLE_ID, "iat": now, "exp": now + 600, "sub": sub,
                  "nonce": hashlib.sha256(nonce.encode()).hexdigest() if nonce else None,
                  "email": f"{sub}@example.com", **changes}
        return {name: value for name, value in claims.items() if value is not None}

    def token(self, sub="person-1", key=None, algorithm="RS256", kid=None, **claims) -> str:
        return jwt.encode(self.claims(sub, **claims), key or self.key, algorithm=algorithm,
                          headers={"kid": kid or self.kid})

    def sheet(self, sub="person-1", **claims) -> tuple[str, str, str]:
        """What the phone has after Apple's sheet: identity token, code, raw nonce."""
        code = f"code-{uuid.uuid4().hex}"
        self.codes[code] = sub
        return self.token(sub, **claims), code, NONCE

    async def get(self, url):
        assert url == KEYS_URL
        self.key_downloads += 1
        answer = self.keys_answer or (200, self.key_set())
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def post(self, url, form):
        self.forms.append((url, form))
        answer = self.token_answer if url == TOKEN_URL else self.revoke_answer
        if isinstance(answer, Exception):
            raise answer
        if url == REVOKE_URL:
            self.revoked.append(form["token"])
            return answer
        if answer:
            return answer
        sub = self.codes.pop(form["code"], None)
        if sub is None:
            return 400, {"error": "invalid_grant"}
        return 200, {"refresh_token": f"refresh-{uuid.uuid4().hex}", "id_token": self.token(sub, nonce=None)}
