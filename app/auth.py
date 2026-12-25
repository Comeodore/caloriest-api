import secrets
from typing import Optional


def admin_token_matches(given: Optional[str], expected: str) -> bool:
    if not given or not expected:
        return False
    return secrets.compare_digest(given.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))
