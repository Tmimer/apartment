import datetime
import os
import re
from typing import Optional
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env_file():
    """Loads .env from project root via python-dotenv with a safe fallback parser."""
    env_path = os.path.join(BASE_DIR, ".env")
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
        return
    except Exception:
        pass

    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = val
        except Exception as e:
            print(f"[!] Warning reading .env fallback: {e}")


_load_env_file()

db_connection_error = None


def _normalize_database_url(raw_url: str) -> str:
    """Strips surrounding whitespace/quotes and normalizes PostgreSQL driver schemes."""
    url = (raw_url or "").strip().strip('"').strip("'")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


_URI_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9_+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
_BARE_CRED_RE = re.compile(r"([^\s/:@]+:)([^@\s]+)(@)")
_DSN_PASSWORD_RE = re.compile(r"(?i)(password\s*=\s*)('[^']*'|\"[^\"]*\"|[^\s;]+)")


def sanitize_db_error(exc: Exception, max_len: int = 300) -> str:
    """Returns a single-line, credential-free summary of a DB exception for server logs."""
    msg = re.sub(r"\s+", " ", str(exc) or type(exc).__name__).strip()
    msg = _URI_CRED_RE.sub(r"\1***\3", msg)
    msg = _BARE_CRED_RE.sub(r"\1***\3", msg)
    msg = _DSN_PASSWORD_RE.sub(r"\1***", msg)

    raw_url = (os.getenv("DATABASE_URL") or "").strip()
    if raw_url:
        try:
            pw = make_url(_normalize_database_url(raw_url)).password
            if pw and len(pw) >= 3:
                msg = msg.replace(pw, "***")
        except Exception:
            pass

    if len(msg) > max_len:
        return msg[: max(0, max_len - 3)] + "..."
    return msg


def get_configured_engine(raw_url: Optional[str] = None):
    global db_connection_error
    url = _normalize_database_url(raw_url or os.getenv("DATABASE_URL") or "")
    if url:
        try:
            if "postgresql" in url:
                sa_url = make_url(url)
                connect_args = {}
                if "connect_timeout" not in sa_url.query:
                    connect_args["connect_timeout"] = 10
                host = (sa_url.host or "").lower()
                if (
                    host not in ("", "localhost", "127.0.0.1", "::1")
                    and "." in host
                    and "sslmode" not in sa_url.query
                ):
                    connect_args["sslmode"] = "require"
                eng = create_engine(
                    url,
                    pool_pre_ping=True,
                    pool_size=3,
                    max_overflow=5,
                    pool_recycle=300,
                    pool_timeout=15,
                    connect_args=connect_args,
                )
                return eng
            elif url.startswith("sqlite"):
                connect_args = {"check_same_thread": False}
                eng = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
                return eng
            else:
                eng = create_engine(url, pool_pre_ping=True)
                return eng
        except Exception as e:
            db_connection_error = type(e).__name__
            print(f"[!] Failed to configure PostgreSQL engine ({db_connection_error}): {sanitize_db_error(e)}")

    # Fallback to local SQLite database
    sqlite_path = os.path.join(BASE_DIR, "plants_tracker.db")
    fallback_url = f"sqlite:///{sqlite_path}"
    eng = create_engine(fallback_url, connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.close()

    return eng


engine = get_configured_engine()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def _clip_strings_to_column_length(mapper, connection, target):
    """Trims str values to their String(N) size before INSERT/UPDATE.

    SQLite ignores lengths but Postgres raises on an over-long value, which turned a long
    typed name or AI-generated text into an HTTP 500. Text columns (no length) are untouched.
    """
    for column in mapper.columns:
        length = getattr(column.type, "length", None)
        if not length:
            continue
        try:
            key = mapper.get_property_by_column(column).key
        except Exception:
            continue
        value = getattr(target, key, None)
        if isinstance(value, str) and len(value) > length:
            setattr(target, key, value[:length])


event.listen(Base, "before_insert", _clip_strings_to_column_length, propagate=True)
event.listen(Base, "before_update", _clip_strings_to_column_length, propagate=True)


def utc_now() -> datetime.datetime:
    """Returns current UTC time as a naive datetime matching DateTime DB columns."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
