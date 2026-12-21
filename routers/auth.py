import os
import threading
import time
from collections import deque
from typing import Deque, Dict
from fastapi import APIRouter, Depends, Request, Response, Form, HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import get_db
from security import (
    verify_passcode,
    get_expected_token,
    bump_session_version,
    require_auth_api,
    COOKIE_NAME,
    COOKIE_MAX_AGE,
    is_authenticated,
    ALLOWED_USERS,
    DEFAULT_USER
)

auth_router = APIRouter(tags=["authentication"])


class LoginRequest(BaseModel):
    passcode: str


# ===================== PASSCODE BRUTE-FORCE THROTTLE =====================
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SECONDS = 15 * 60
_login_failures: Dict[str, Deque[float]] = {}
_login_lock = threading.Lock()


def reset_login_throttle() -> None:
    """Clears all failed-login counters (used by tests)."""
    with _login_lock:
        _login_failures.clear()


def _login_client_key(request: Request) -> str:
    # Behind Render's proxy request.client is the proxy; the right-most X-Forwarded-For hop is the
    # address the proxy itself saw, which a client cannot spoof by sending its own header.
    xff = request.headers.get("x-forwarded-for") or ""
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    if hops:
        return hops[-1]
    return request.client.host if request.client else "unknown"


def _recent_failures(key: str, now: float) -> Deque[float]:
    if len(_login_failures) > 1000:
        # Forget clients whose failures have all aged out so the table can't grow without bound
        for stale in [k for k, q in _login_failures.items() if not q or now - q[-1] > LOGIN_WINDOW_SECONDS]:
            _login_failures.pop(stale, None)
    q = _login_failures.setdefault(key, deque())
    while q and now - q[0] > LOGIN_WINDOW_SECONDS:
        q.popleft()
    return q


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


@auth_router.post("/api/auth/login")
def api_login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Validates passcode and sets persistent HTTP-only session cookie (30 days)."""
    key = _login_client_key(request)
    now = time.monotonic()
    with _login_lock:
        failures = _recent_failures(key, now)
        if len(failures) >= LOGIN_MAX_FAILURES:
            retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - failures[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many wrong passcodes. Please wait a few minutes and try again.",
                headers={"Retry-After": str(retry_after)},
            )

    if not verify_passcode(payload.passcode):
        with _login_lock:
            _recent_failures(key, now).append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect passcode. Please try again."
        )

    with _login_lock:
        _login_failures.pop(key, None)

    token = get_expected_token(db=db, request=request)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        # Secure on HTTPS (Render terminates TLS and sets X-Forwarded-Proto) so the cookie is never sent
        # over plain HTTP; stays off for http://localhost development.
        secure=_is_https_request(request),
        path="/"
    )
    return {
        "status": "ok",
        "message": "Authenticated successfully",
        "profiles": ALLOWED_USERS,
        "default_profile": DEFAULT_USER
    }


@auth_router.post("/api/auth/logout")
def api_logout(request: Request, response: Response):
    """Clears the persistent session cookie on this device."""
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    return {"status": "ok", "message": "Logged out"}


@auth_router.post("/api/auth/logout-all", dependencies=[Depends(require_auth_api)])
def api_logout_all(request: Request, response: Response, db: Session = Depends(get_db)):
    """Revokes every active session cookie server-side and clears this device's cookie."""
    new_version = bump_session_version(db=db, request=request)
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    return {
        "status": "ok",
        "message": "Logged out all devices.",
        "session_version": new_version,
    }


@auth_router.get("/api/auth/status")
def auth_status(request: Request):
    """Checks whether the client possesses a valid session cookie."""
    authed = is_authenticated(request)
    return {
        "authenticated": authed,
        "profiles": ALLOWED_USERS,
        "default_profile": DEFAULT_USER
    }


@auth_router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    """Serves the clean mobile-friendly passcode login screen."""
    if is_authenticated(request):
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    login_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "login.html")
    if os.path.exists(login_path):
        with open(login_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())

    # Fallback inline login page
    return HTMLResponse(content="""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Apartment Passcode</title></head>
<body style="background:#0b0f19;color:#fff;font-family:sans-serif;text-align:center;padding:50px;">
<h2>Apartment Hub</h2><p>Please enter passcode to continue.</p></body></html>""")
