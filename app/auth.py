import logging
import secrets
from typing import Optional

import firebase_admin
from fastapi import HTTPException
from firebase_admin import auth as fb_auth

logger = logging.getLogger(__name__)


def _ensure_app(project_id: str) -> None:
    if not firebase_admin._apps:
        options = {"projectId": project_id} if project_id else None
        firebase_admin.initialize_app(options=options)


def admin_token_matches(given: Optional[str], expected: str) -> bool:
    if not given or not expected:
        return False
    return secrets.compare_digest(given.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))


def _verified_claims(authorization: Optional[str], project_id: str) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing_token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing_token")
    _ensure_app(project_id)
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception as e:
        logger.warning(f"⚠️ id-token verify failed: {type(e).__name__}")
        raise HTTPException(status_code=401, detail="invalid_token")
    if not decoded.get("uid"):
        raise HTTPException(status_code=401, detail="invalid_token")
    return decoded


def verify_bearer(authorization: Optional[str], project_id: str) -> str:
    return _verified_claims(authorization, project_id)["uid"]


def verify_bearer_session(authorization: Optional[str], project_id: str) -> tuple[str, float]:
    """The uid and the time the user signed in, in seconds since the epoch, to ask for a recent sign-in."""
    claims = _verified_claims(authorization, project_id)
    auth_time = claims.get("auth_time")
    if not isinstance(auth_time, (int, float)):
        raise HTTPException(status_code=401, detail="invalid_token")
    return claims["uid"], auth_time


def verify_request_auth(
    authorization: Optional[str],
    x_admin_token: Optional[str],
    project_id: str,
    admin_token: str,
) -> None:
    if admin_token_matches(x_admin_token, admin_token):
        return
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            _ensure_app(project_id)
            try:
                fb_auth.verify_id_token(token)
                return
            except Exception as e:
                logger.warning(f"⚠️ request auth id-token verify failed: {type(e).__name__}")
    raise HTTPException(status_code=401, detail="unauthorized")
