"""Sessions: a signed cookie, and the dependencies that guard every route.

Stateless rather than a session table, because the only thing a table would buy
here is revocation - and `users.token_version` buys that for one integer.
"""
from __future__ import annotations

import time  # noqa: F401  (tests monkeypatch it; itsdangerous reads the clock here)
from functools import lru_cache
from typing import Any

from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .settings import get_settings
from .store import users

COOKIE_NAME = "h3_session"
_SALT = "h3-studio-session-v1"


@lru_cache(maxsize=1)
def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=_SALT)


def issue(user: dict[str, Any]) -> str:
    return _serializer().dumps({"uid": str(user["id"]), "tv": user["token_version"]})


def read(token: str) -> tuple[str, int] | None:
    if not token:
        return None
    max_age = get_settings().session_max_age_days * 86400
    try:
        data = _serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    uid, tv = data.get("uid"), data.get("tv")
    if not isinstance(uid, str) or not isinstance(tv, int):
        return None
    return uid, tv


def set_cookie(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=s.session_max_age_days * 86400,
        httponly=True,            # unreadable from JavaScript, so XSS cannot steal it
        secure=s.cookie_secure,
        samesite="lax",           # blocks cross-site POSTs; the app is same-origin
        path="/",
    )


def clear_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


async def session_user(request: Request) -> dict[str, Any] | None:
    """The signed-in user, or None.

    The token_version comparison is why a disabled account stops working at once
    rather than whenever its cookie happens to expire.

    This is also the one place every authenticated request passes through, which
    is why "who is on the app" is recorded here: with no session table there is
    nothing else to count. A read only marks presence; anything else marks a
    person doing something, which is the difference between a GPU somebody is
    using and a GPU somebody left on. `users.touch` throttles the writes.
    """
    parsed = read(request.cookies.get(COOKIE_NAME, ""))
    if parsed is None:
        return None
    uid, tv = parsed
    user = await users.by_id(uid)
    if user is None or not user["is_active"] or user["token_version"] != tv:
        return None
    await users.touch(uid, acted=request.method not in ("GET", "HEAD", "OPTIONS"))
    return user


async def current_user(request: Request) -> dict[str, Any]:
    """FastAPI dependency: the signed-in user, or 401."""
    user = await session_user(request)
    if user is None:
        raise HTTPException(401, "not signed in")
    return user


def is_developer(user: dict[str, Any]) -> bool:
    """May use the Lab: the add-ons still being tried out. Admins always may."""
    return user["role"] == "admin" or bool(user.get("is_developer"))


async def require_developer(
        user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not is_developer(user):
        raise HTTPException(403, "developers only")
    return user


async def require_admin(
        user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(403, "admins only")
    return user
