"""Regression tests for the December 2026 bug hunt (see APARTMENT_BUGS.md)."""
import json
import os

import pytest

import database

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- BUG-01: tests must never point at the production database ----------
def test_pytest_session_uses_local_sqlite_not_env_database():
    url = database.engine.url
    assert url.get_backend_name() == "sqlite"
    assert "supabase" not in str(url)
    for key in ("GEMINI_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
        assert not os.environ.get(key)
