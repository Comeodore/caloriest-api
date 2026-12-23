"""Stands in for Apple and for Google's keys in the rehearsal: HTTPS on 443, under the names that the service asks.

    python outside.py KEY.pem CERTIFICATE.pem

The one key signs everything: Apple's identity tokens, the Firebase tokens of old builds, and this server's own certificate,
which the containers of the rehearsal trust through SSL_CERT_FILE and REQUESTS_CA_BUNDLE. A code of Apple's sheet is
"<person>:<anything>" and works once.
"""
import hashlib
import json
import ssl
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

APPLE, GOOGLE = "appleid.apple.com", "www.googleapis.com"
BUNDLE, PROJECT = "comeodore.Caloriest", "caloriest-febf1"
KID = "rehearsal"
NONCE = "a-raw-nonce-of-the-phone-0123456789abcdef"


class Signer:
    def __init__(self, key):
        self.key = key

    @classmethod
    def new(cls):
        return cls(rsa.generate_private_key(public_exponent=65537, key_size=2048))

    def pem(self) -> str:
        return self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()

    def certificate(self) -> str:
        name, now = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "rehearsal")]), datetime.now(timezone.utc)
        return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(self.key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(APPLE), x509.DNSName(GOOGLE)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
                .sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())

    def _sign(self, **claims) -> str:
        now = int(time.time())
        return jwt.encode({"iat": now, "exp": now + 600, **claims}, self.key, algorithm="RS256", headers={"kid": KID})

    def identity_token(self, person: str, nonce: str = "") -> str:
        more = {"nonce": hashlib.sha256(nonce.encode()).hexdigest()} if nonce else {}
        return self._sign(iss=f"https://{APPLE}", aud=BUNDLE, sub=person, **more)

    def sheet(self, person: str) -> dict:
        return {"identityToken": self.identity_token(person, NONCE), "code": f"{person}:{uuid.uuid4().hex}", "nonce": NONCE}

    def firebase_token(self, uid: str) -> str:
        return self._sign(iss=f"https://securetoken.google.com/{PROJECT}", aud=PROJECT, sub=uid, auth_time=int(time.time()))


def handler(signer: Signer, certificate: str):
    used = set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/auth/keys":
                key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signer.key.public_key()))
                return self.reply(200, {"keys": [{**key, "kid": KID, "alg": "RS256", "use": "sig"}]})
            if self.path.startswith("/robot/v1/metadata/x509/"):
                return self.reply(200, {KID: certificate})
            self.reply(404, {})

        def do_POST(self):
            form = {name: values[0] for name, values in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
            if self.path == "/auth/revoke":
                return self.reply(200, None)
            code = form.get("code", "")
            if self.path != "/auth/token" or code in used or ":" not in code:
                return self.reply(400, {"error": "invalid_grant"})
            used.add(code)
            self.reply(200, {"refresh_token": uuid.uuid4().hex, "id_token": signer.identity_token(code.split(":")[0])})

        def reply(self, status, body):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *arguments):
            pass

    return Handler


if __name__ == "__main__":
    key_file, certificate_file = sys.argv[1:3]
    signer = Signer(serialization.load_pem_private_key(Path(key_file).read_bytes(), None))
    server = ThreadingHTTPServer(("0.0.0.0", 443), handler(signer, Path(certificate_file).read_text()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_file, key_file)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
