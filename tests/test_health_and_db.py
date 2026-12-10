import datetime
import importlib.util
import os
import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
from database import Base, get_db
from models.plants import AppConfig

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_health_module():
    """Load routers/health.py directly without importing routers/__init__.py."""
    health_path = os.path.join(ROOT_DIR, "routers", "health.py")
    spec = importlib.util.spec_from_file_location("routers_health_standalone", health_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


health_module = _load_health_module()
health_router = health_module.health_router


@pytest.fixture()
def health_client():
    fd, db_path = tempfile.mkstemp(prefix="test_health_", suffix=".db")
    os.close(fd)
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionTesting = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    Base.metadata.create_all(bind=eng)

    test_app = FastAPI()
    test_app.include_router(health_router)

    def override_get_db():
        db = SessionTesting()
        try:
            yield db
        finally:
            db.close()

    test_app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(test_app) as client:
            yield client, SessionTesting
    finally:
        test_app.dependency_overrides.clear()
        eng.dispose()
        if os.path.exists(db_path):
            os.remove(db_path)


def test_health_get_and_head_never_leak_url_prefix(health_client, monkeypatch):
    client, _ = health_client
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://postgres.projref:SUPER_SECRET_PASSWORD@aws-0-eu.pooler.supabase.com:5432/postgres",
    )

    for path in ("/health", "/healthz"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["app"] == "Shared Apartment Hub"
        assert body["database_connected"] is True
        assert body["database_url_configured"] is True
        assert body["db_latency_ms"] >= 0
        assert "database_url_prefix" not in body
        assert "SUPER_SECRET" not in resp.text
        assert "projref" not in resp.text

        head_resp = client.head(path)
        assert head_resp.status_code == 200
        assert head_resp.content == b""


def test_health_db_failure_returns_503_without_leaking_secret(monkeypatch):
    test_app = FastAPI()
    test_app.include_router(health_router)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:SUPERSECRET@host/db")

    class BrokenSession:
        bind = None

        def execute(self, *args, **kwargs):
            raise RuntimeError("failed connecting to postgresql://user:SUPERSECRET@host/db")

        def close(self):
            pass

    def override_broken_db():
        yield BrokenSession()

    test_app.dependency_overrides[get_db] = override_broken_db

    with TestClient(test_app) as client:
        resp = client.get("/health")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "error"
        assert data["database_connected"] is False
        assert data["db_error"] == "RuntimeError"
        assert "SUPERSECRET" not in resp.text
        assert "postgresql://" not in resp.text

        head_resp = client.head("/health")
        assert head_resp.status_code == 503
        assert head_resp.content == b""


def test_keepalive_writes_once_and_throttles_within_interval(health_client, monkeypatch):
    _, SessionTesting = health_client
    monkeypatch.setattr(health_module, "_last_keepalive_check_ts", 0.0)

    db = SessionTesting()
    try:
        updated_first = health_module._maybe_update_keepalive(db, "postgresql", force=False)
        assert updated_first is True
        row = db.query(AppConfig).filter(AppConfig.key == health_module.KEEPALIVE_CONFIG_KEY).first()
        assert row is not None
        first_ts = row.value
        datetime.datetime.fromisoformat(first_ts)

        # Second call inside the 6h window should skip redundant writes
        updated_second = health_module._maybe_update_keepalive(db, "postgresql", force=False)
        assert updated_second is False
        row_after = db.query(AppConfig).filter(AppConfig.key == health_module.KEEPALIVE_CONFIG_KEY).first()
        assert row_after.value == first_ts

        # Even if module cache resets, recent DB timestamp should still throttle writes
        monkeypatch.setattr(health_module, "_last_keepalive_check_ts", 0.0)
        updated_third = health_module._maybe_update_keepalive(db, "postgresql", force=False)
        assert updated_third is False
    finally:
        db.close()


def test_normalize_database_url():
    assert (
        database._normalize_database_url('  "postgres://user:pass@host:5432/db"  ')
        == "postgresql+psycopg2://user:pass@host:5432/db"
    )
    assert (
        database._normalize_database_url("postgresql://user:pass@host:5432/db")
        == "postgresql+psycopg2://user:pass@host:5432/db"
    )
    assert (
        database._normalize_database_url("postgresql+psycopg2://user:pass@host:5432/db")
        == "postgresql+psycopg2://user:pass@host:5432/db"
    )


def test_get_configured_engine_supabase_pool_and_ssl(monkeypatch):
    captured = []

    def fake_create_engine(url, **kwargs):
        captured.append((url, kwargs))
        return object()

    monkeypatch.setattr(database, "create_engine", fake_create_engine)

    # Remote Supabase URL gets sslmode=require and Supavisor pool settings
    database.get_configured_engine(
        "postgresql://postgres.abc:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres"
    )
    url1, kw1 = captured[-1]
    assert url1.startswith("postgresql+psycopg2://")
    assert kw1["pool_pre_ping"] is True
    assert kw1["pool_size"] == 3
    assert kw1["max_overflow"] == 5
    assert kw1["pool_recycle"] == 300
    assert kw1["pool_timeout"] == 15
    assert kw1["connect_args"]["sslmode"] == "require"
    assert kw1["connect_args"]["connect_timeout"] == 10

    # Explicit sslmode in query is preserved (not overridden)
    database.get_configured_engine(
        "postgresql://postgres.abc:pw@aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=verify-full"
    )
    _, kw2 = captured[-1]
    assert "sslmode" not in kw2["connect_args"]

    # Localhost does not force sslmode=require
    database.get_configured_engine("postgresql://postgres:pw@localhost:5432/postgres")
    _, kw3 = captured[-1]
    assert "sslmode" not in kw3["connect_args"]


def test_render_yaml_uses_external_database_url():
    render_path = os.path.join(ROOT_DIR, "render.yaml")
    with open(render_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert "databases:" not in content
    assert "fromDatabase:" not in content
    assert "tmimer-plant-db" not in content
    assert "region: frankfurt" in content
    assert "key: DATABASE_URL" in content
    assert "sync: false" in content
