import os
import hmac
import hashlib
import threading
import time
from contextlib import contextmanager
from typing import Dict, Iterator, Optional, Tuple
from fastapi import Request, HTTPException, status
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

import database
from models.plants import AppConfig

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

APP_PASSCODE = os.getenv("APP_PASSCODE", "apartment123")
SECRET_KEY = os.getenv("SECRET_KEY", "apartment-hub-secret-salt-2026")
COOKIE_NAME = "apartment_session"
USER_COOKIE_NAME = "apartment_user"
COOKIE_MAX_AGE = 30 * 24 * 60 * 60  # 30 days in seconds

ALLOWED_USERS = ["Tamir", "Mikush"]
DEFAULT_USER = "Tamir"

SESSION_VERSION_CONFIG_KEY = "auth_session_version"
SESSION_VERSION_CACHE_TTL = 5.0

_session_version_lock = threading.Lock()
_session_version_cache: Dict[str, Tuple[int, float]] = {}


def invalidate_session_version_cache() -> None:
    """Clears the in-process session-version cache (used after revocations and in tests)."""
    with _session_version_lock:
        _session_version_cache.clear()


def _cache_key_for_db(db: Session) -> str:
    try:
        bind = db.get_bind()
        if bind is not None and hasattr(bind, "url"):
            return str(bind.url)
    except Exception:
        pass
    return "default"


def _is_missing_table_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "no such table" in msg
        or ("relation" in msg and "does not exist" in msg)
        or ("undefinedtable" in type(exc).__name__.lower())
    )


@contextmanager
def _session_scope(request: Optional[Request] = None, db: Optional[Session] = None) -> Iterator[Session]:
    """Yields a SQLAlchemy Session, honoring FastAPI get_db overrides when `request` is supplied."""
    if db is not None:
        yield db
        return

    override = None
    if request is not None:
        app = getattr(request, "app", None)
        overrides = getattr(app, "dependency_overrides", None)
        if isinstance(overrides, dict):
            override = overrides.get(database.get_db)

    if override is not None:
        gen = override()
        if hasattr(gen, "__next__"):
            sess = next(gen)
            try:
                yield sess
            finally:
                try:
                    next(gen)
                except StopIteration:
                    pass
                except Exception:
                    pass
            return
        yield gen
        return

    sess = database.SessionLocal()
    try:
        yield sess
    finally:
        sess.close()


def get_session_version(db: Optional[Session] = None, request: Optional[Request] = None, use_cache: bool = True) -> int:
    """Reads the current server-side session version from AppConfig (defaults to 1)."""
    with _session_scope(request=request, db=db) as sess:
        cache_key = _cache_key_for_db(sess)
        now = time.monotonic()
        if use_cache:
            with _session_version_lock:
                cached = _session_version_cache.get(cache_key)
                if cached and (now - cached[1]) < SESSION_VERSION_CACHE_TTL:
                    return cached[0]

        try:
            row = sess.query(AppConfig).filter(AppConfig.key == SESSION_VERSION_CONFIG_KEY).first()
            version = 1
            if row and row.value:
                try:
                    parsed = int(row.value.strip())
                    if parsed >= 1:
                        version = parsed
                except ValueError:
                    version = 1
        except (OperationalError, ProgrammingError) as exc:
            if _is_missing_table_error(exc):
                # Fresh/unmigrated test DB before lifespan create_all: no revocations have occurred yet.
                return 1
            raise

        with _session_version_lock:
            _session_version_cache[cache_key] = (version, now)
        return version


def bump_session_version(db: Optional[Session] = None, request: Optional[Request] = None) -> int:
    """Increments the server-side session version, immediately revoking all existing session cookies."""
    with _session_version_lock:
        with _session_scope(request=request, db=db) as sess:
            cache_key = _cache_key_for_db(sess)
            try:
                row = sess.query(AppConfig).filter(AppConfig.key == SESSION_VERSION_CONFIG_KEY).first()
            except (OperationalError, ProgrammingError) as exc:
                if _is_missing_table_error(exc):
                    AppConfig.__table__.create(bind=sess.get_bind(), checkfirst=True)
                    row = None
                else:
                    raise

            current = 1
            if row and row.value:
                try:
                    current = max(1, int(row.value.strip()))
                except ValueError:
                    current = 1

            new_version = current + 1
            if row:
                row.value = str(new_version)
            else:
                sess.add(AppConfig(key=SESSION_VERSION_CONFIG_KEY, value=str(new_version)))
            sess.commit()
            _session_version_cache[cache_key] = (new_version, time.monotonic())
            return new_version


def _legacy_token() -> str:
    """Pre-revocation deterministic HMAC token (accepted only while session version == 1)."""
    return hmac.new(
        SECRET_KEY.encode("utf-8"),
        APP_PASSCODE.strip().encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _token_for_version(version: int) -> str:
    sig = hmac.new(
        SECRET_KEY.encode("utf-8"),
        f"{APP_PASSCODE.strip()}:v{version}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"v{version}:{sig}"


def get_expected_token(version: Optional[int] = None, db: Optional[Session] = None, request: Optional[Request] = None) -> str:
    """Computes the active HMAC-SHA256 session token bound to the current server-side session version."""
    if version is None:
        try:
            version = get_session_version(db=db, request=request)
        except Exception:
            version = 1
    return _token_for_version(version)


create_session_token = get_expected_token


def verify_session_cookie(
    cookie_val: Optional[str],
    current_version: Optional[int] = None,
    db: Optional[Session] = None,
    request: Optional[Request] = None,
) -> bool:
    """Verifies that the provided session cookie matches the active session version."""
    if not cookie_val:
        return False
    val = cookie_val.strip()
    if not val:
        return False

    if current_version is None:
        current_version = get_session_version(db=db, request=request)

    if hmac.compare_digest(val, _token_for_version(current_version)):
        return True
    # Keep pre-existing cookies logged in smoothly on deploy until the first server-side revocation.
    if current_version == 1 and hmac.compare_digest(val, _legacy_token()):
        return True
    return False


def verify_passcode(entered: str) -> bool:
    """Checks whether the entered passcode matches the configured APP_PASSCODE."""
    if not entered:
        return False
    return hmac.compare_digest(entered.strip(), APP_PASSCODE.strip())


def is_authenticated(request: Request) -> bool:
    """Helper to check if a FastAPI request contains a valid, non-revoked session cookie."""
    if getattr(request.state, "authenticated", False) is True:
        return True
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return False
    try:
        return verify_session_cookie(token, request=request)
    except Exception as exc:
        print(f"[!] Auth verification DB error ({type(exc).__name__}): {database.sanitize_db_error(exc)}")
        return False


async def require_auth_api(request: Request):
    """FastAPI dependency for API endpoints: returns 401 if not authenticated."""
    if not is_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Apartment passcode required. Please log in.",
        )


def get_active_profile(request: Request) -> str:
    """Reads profile identifier from header, cookie, or query param, falling back to default."""
    header_user = request.headers.get("X-Apartment-User")
    if header_user in ALLOWED_USERS:
        return header_user
    cookie_user = request.cookies.get(USER_COOKIE_NAME)
    if cookie_user in ALLOWED_USERS:
        return cookie_user
    query_user = request.query_params.get("user")
    if query_user in ALLOWED_USERS:
        return query_user
    return DEFAULT_USER
