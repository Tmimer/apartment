"""
Copies every app table from one database to another (e.g. old Render Postgres -> new Supabase).

Usage (PowerShell), URLs passed through env vars so passwords stay out of shell history args:
    $env:SOURCE_DATABASE_URL = "postgresql://...render.com/..."
    $env:TARGET_DATABASE_URL = "postgresql://postgres.<ref>:<pw>@aws-1-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require"
    py scripts/copy_database.py            # dry run: row counts only
    py scripts/copy_database.py --apply    # create schema on target + copy rows + reset id sequences

The target must be empty (no rows in app tables) unless --allow-nonempty-target is given.
"""
import argparse
import os
import sys
from typing import Dict, List

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from sqlalchemy import MetaData, func, inspect, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from database import Base, _normalize_database_url, get_configured_engine  # noqa: E402
import models  # noqa: E402,F401  (registers every table on Base.metadata)

BATCH_SIZE = 500


def _masked(url: str) -> str:
    return make_url(_normalize_database_url(url)).render_as_string(hide_password=True)


def _row_counts(engine, table_names: List[str]) -> Dict[str, int]:
    existing = set(inspect(engine).get_table_names())
    counts: Dict[str, int] = {}
    with engine.connect() as conn:
        for name in table_names:
            if name not in existing:
                counts[name] = -1
                continue
            counts[name] = conn.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar() or 0
    return counts


def _reset_postgres_sequences(conn, table) -> None:
    for col in table.primary_key.columns:
        if not col.autoincrement or col.type.python_type is not int:
            continue
        seq = conn.execute(
            text("SELECT pg_get_serial_sequence(:t, :c)"), {"t": table.name, "c": col.name}
        ).scalar()
        if not seq:
            continue
        max_id = conn.execute(select(func.max(table.c[col.name]))).scalar()
        if max_id is None:
            conn.execute(text("SELECT setval(:s, 1, false)"), {"s": seq})
        else:
            conn.execute(text("SELECT setval(:s, :v, true)"), {"s": seq, "v": int(max_id)})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Actually create schema and copy rows.")
    parser.add_argument("--allow-nonempty-target", action="store_true")
    args = parser.parse_args()

    src_url = os.getenv("SOURCE_DATABASE_URL") or ""
    dst_url = os.getenv("TARGET_DATABASE_URL") or ""
    if not src_url or not dst_url:
        print("Set SOURCE_DATABASE_URL and TARGET_DATABASE_URL env vars first.")
        return 2

    src = get_configured_engine(src_url)
    dst = get_configured_engine(dst_url)
    if src.dialect.name == "sqlite" and "sqlite" not in src_url:
        print("Source URL could not be configured (fell back to local SQLite). Aborting.")
        return 2
    if dst.dialect.name == "sqlite" and "sqlite" not in dst_url:
        print("Target URL could not be configured (fell back to local SQLite). Aborting.")
        return 2

    print(f"Source: {_masked(src_url)}")
    print(f"Target: {_masked(dst_url)}")

    tables = Base.metadata.sorted_tables  # parents before children (FK order)
    names = [t.name for t in tables]
    src_counts = _row_counts(src, names)
    dst_counts = _row_counts(dst, names)
    print(f"\n{'table':32} {'source':>8} {'target':>8}")
    for n in names:
        s = "missing" if src_counts[n] < 0 else src_counts[n]
        d = "missing" if dst_counts[n] < 0 else dst_counts[n]
        print(f"{n:32} {s!s:>8} {d!s:>8}")

    if not args.apply:
        print("\nDry run only. Re-run with --apply to copy.")
        return 0

    if any(c > 0 for c in dst_counts.values()) and not args.allow_nonempty_target:
        print("\nTarget already has rows. Refusing to copy (use --allow-nonempty-target to override).")
        return 3

    Base.metadata.create_all(bind=dst)
    src_meta = MetaData()
    src_meta.reflect(bind=src)

    with dst.begin() as dconn:
        for table in tables:
            if table.name not in src_meta.tables:
                continue
            src_table = src_meta.tables[table.name]
            shared_cols = [c.name for c in table.columns if c.name in src_table.c]
            copied = 0
            with src.connect() as sconn:
                result = sconn.execution_options(stream_results=True).execute(
                    select(*[src_table.c[c] for c in shared_cols])
                )
                while True:
                    rows = result.fetchmany(BATCH_SIZE)
                    if not rows:
                        break
                    dconn.execute(table.insert(), [dict(zip(shared_cols, r)) for r in rows])
                    copied += len(rows)
            if dst.dialect.name == "postgresql":
                _reset_postgres_sequences(dconn, table)
            print(f"[+] {table.name}: copied {copied} row(s)")

    final = _row_counts(dst, names)
    mismatched = [n for n in names if src_counts[n] >= 0 and final[n] != src_counts[n] + max(dst_counts[n], 0)]
    if mismatched:
        print(f"\n[!] Row count mismatch in: {', '.join(mismatched)}")
        return 1
    print("\nDone. All row counts match.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
