import argparse
import os
import sys
import time
from typing import Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker


def analyze_supabase_url(raw_url: str) -> Dict[str, object]:
    """Validates and inspects a DATABASE_URL safely without exposing its password."""
    from database import _normalize_database_url

    normalized = _normalize_database_url(raw_url)
    if not normalized:
        return {
            "configured": False,
            "masked_url": "",
            "dialect": "sqlite",
            "host": "",
            "port": None,
            "is_direct_ipv6_host": False,
            "is_pooler_host": False,
            "warnings": ["DATABASE_URL is not set; would fall back to local SQLite."],
        }

    sa_url = make_url(normalized)
    host = (sa_url.host or "").lower()
    port = sa_url.port
    masked = sa_url.render_as_string(hide_password=True)
    is_direct_ipv6 = host.startswith("db.") and host.endswith(".supabase.co")
    is_pooler = "pooler.supabase.com" in host
    warnings = []
    if is_direct_ipv6:
        warnings.append(
            "Host looks like Supabase's direct IPv6-only endpoint (db.*.supabase.co), "
            "which often fails on Render. Use the IPv4-compatible Session Pooler URI "
            "(aws-1-eu-central-1.pooler.supabase.com:5432, or aws-0/aws-1 per project) instead."
        )
    if is_pooler and port == 6543:
        warnings.append(
            "Using Transaction Pooler (port 6543). Session Pooler (port 5432) is recommended "
            "for SQLAlchemy prepared statements and DDL migrations."
        )

    return {
        "configured": True,
        "masked_url": masked,
        "dialect": sa_url.get_backend_name(),
        "host": host,
        "port": port,
        "is_direct_ipv6_host": is_direct_ipv6,
        "is_pooler_host": is_pooler,
        "warnings": warnings,
    }


def _fetch_table_row_counts(eng, table_names: List[str]) -> Dict[str, str]:
    """Counts rows per table using an isolated connection/transaction so one missing table never aborts later queries."""
    counts: Dict[str, str] = {}
    for tbl in table_names:
        try:
            with eng.connect() as conn:
                try:
                    cnt = conn.execute(text(f'SELECT COUNT(*) FROM "{tbl}"')).scalar()
                    counts[tbl] = str(cnt)
                except Exception as exc:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    counts[tbl] = f"<unavailable: {type(exc).__name__}>"
        except Exception as exc:
            counts[tbl] = f"<unavailable: {type(exc).__name__}>"
    return counts


def verify_connection(raw_url: Optional[str] = None, init_schema: bool = True) -> int:
    import database

    database._load_env_file()
    target_url = (raw_url or os.getenv("DATABASE_URL") or "").strip()
    if raw_url:
        os.environ["DATABASE_URL"] = target_url

    info = analyze_supabase_url(target_url)
    print(f"[*] Target URL: {info['masked_url'] or 'sqlite:///plants_tracker.db (fallback)'}")
    for w in info["warnings"]:
        print(f"[!] WARNING: {w}")

    if not info["configured"]:
        print("[!] Provide --url or set DATABASE_URL in .env / environment to verify Supabase.")
        return 1

    eng = database.get_configured_engine(target_url)
    t0 = time.perf_counter()
    with eng.connect() as conn:
        val = conn.execute(text("SELECT 1")).scalar()
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ssl_status = "n/a"
        if eng.dialect.name == "postgresql":
            try:
                ssl_status = str(conn.execute(text("SHOW ssl")).scalar() or "unknown")
            except Exception:
                ssl_status = "unknown"

    print(f"[+] SELECT 1 -> {val} ({latency_ms} ms, dialect={eng.dialect.name}, ssl={ssl_status})")

    if init_schema:
        # Bind database module globals so auto_migrate_schema() and init_plant_db() target this engine
        database.engine = eng
        database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

        import models  # noqa: F401
        from migrations import auto_migrate_schema
        from routers.plants import init_plant_db

        database.Base.metadata.create_all(bind=eng)
        auto_migrate_schema()
        init_plant_db()

    table_names = [
        "plants",
        "watering_logs",
        "grocery_items",
        "grocery_staples",
        "meals",
        "maintenance_tasks",
        "date_spots",
        "learned_item_rules",
        "receipt_scans",
        "ledger_transactions",
        "app_config",
    ]
    print("\n[*] Table row counts:")
    row_counts = _fetch_table_row_counts(eng, table_names)
    for tbl in table_names:
        print(f"  - {tbl}: {row_counts[tbl]}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Supabase PostgreSQL connectivity and schema.")
    parser.add_argument("--url", help="Supabase Session Pooler DATABASE_URL (defaults to env/.env).")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Only test SELECT 1 connectivity without creating/migrating tables.",
    )
    args = parser.parse_args()
    return verify_connection(raw_url=args.url, init_schema=not args.check_only)


if __name__ == "__main__":
    raise SystemExit(main())
