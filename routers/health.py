import datetime
import os
import threading
import time
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import SessionLocal, engine, get_db, sanitize_db_error
from models.plants import AppConfig, WateringLog

health_router = APIRouter(tags=["health"])

KEEPALIVE_CONFIG_KEY = "last_keepalive_ping"
KEEPALIVE_INTERVAL_SECONDS = 6 * 3600  # 6 hours

_keepalive_lock = threading.Lock()
_last_keepalive_check_ts: float = 0.0


def _get_db_type(db: Session) -> str:
    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "get_bind"):
        try:
            bind = db.get_bind()
        except Exception:
            bind = None
    dialect = bind.dialect.name if (bind is not None and getattr(bind, "dialect", None) is not None) else engine.dialect.name
    return "postgresql" if "postgres" in dialect else "sqlite_ephemeral"


def _parse_utc_iso(raw_value: str):
    if not raw_value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(raw_value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def _maybe_update_keepalive(db: Session, db_type: str, force: bool = False) -> bool:
    """
    Reads app_config on every healthcheck and updates last_keepalive_ping at most
    once every 6 hours on PostgreSQL (or when forced) so Supabase registers real DB activity.
    """
    global _last_keepalive_check_ts
    try:
        row = db.query(AppConfig).filter(AppConfig.key == KEEPALIVE_CONFIG_KEY).first()
        if not force and db_type != "postgresql":
            return False

        now_ts = time.time()
        with _keepalive_lock:
            if not force and (now_ts - _last_keepalive_check_ts) < KEEPALIVE_INTERVAL_SECONDS:
                return False

            now_dt = datetime.datetime.now(datetime.timezone.utc)
            last_dt = _parse_utc_iso(row.value) if row is not None else None
            needs_write = (
                row is None
                or last_dt is None
                or (now_dt - last_dt).total_seconds() >= KEEPALIVE_INTERVAL_SECONDS
            )

            if needs_write:
                now_iso = now_dt.isoformat()
                if row is None:
                    db.add(AppConfig(key=KEEPALIVE_CONFIG_KEY, value=now_iso))
                else:
                    row.value = now_iso
                db.commit()
                _last_keepalive_check_ts = now_ts
                return True

            _last_keepalive_check_ts = now_ts
            return False
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


@health_router.api_route("/health", methods=["GET", "HEAD"])
@health_router.api_route("/healthz", methods=["GET", "HEAD"])
def healthcheck(request: Request, db: Session = Depends(get_db)):
    """Public uptime and database connectivity check for Render, cronjobs, and UptimeRobot."""
    raw_env = os.getenv("DATABASE_URL") or ""
    db_type = _get_db_type(db)
    start = time.perf_counter()

    try:
        db.execute(text("SELECT 1")).scalar()
        keepalive_updated = _maybe_update_keepalive(db, db_type)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)

        if request.method == "HEAD":
            return Response(status_code=200)

        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "app": "Shared Apartment Hub",
                "database_type": db_type,
                "database_connected": True,
                "database_url_configured": bool(raw_env),
                "db_latency_ms": latency_ms,
                "keepalive_updated": keepalive_updated,
            },
        )
    except Exception as e:
        err_name = type(e).__name__
        print(f"[!] Healthcheck DB failure ({err_name}): {sanitize_db_error(e)}")

        if request.method == "HEAD":
            return Response(status_code=503)

        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "app": "Shared Apartment Hub",
                "database_type": db_type,
                "database_connected": False,
                "database_url_configured": bool(raw_env),
                "db_error": err_name,
            },
        )


@health_router.get("/health/audit-logs")
def audit_watering_logs():
    """Diagnostic check to verify database cleanliness directly in production."""
    db = SessionLocal()
    try:
        corrupted = db.query(WateringLog).filter(
            (WateringLog.raw_elapsed_hours.isnot(None) & (WateringLog.raw_elapsed_hours < 1.0)) |
            (WateringLog.effective_interval_hours.isnot(None) & (WateringLog.effective_interval_hours < 6.0))
        ).all()
        return {
            "status": "clean" if not corrupted else "corrupted_found",
            "corrupted_count": len(corrupted),
            "message": "Database is clean - no corrupted logs found." if not corrupted else f"Found {len(corrupted)} corrupted log(s)",
            "corrupted_rows": [
                {
                    "id": c.id,
                    "plant_id": c.plant_id,
                    "watered_at": c.watered_at.isoformat() if c.watered_at else None,
                    "raw_elapsed_hours": c.raw_elapsed_hours,
                    "effective_interval_hours": c.effective_interval_hours
                }
                for c in corrupted
            ]
        }
    finally:
        db.close()
