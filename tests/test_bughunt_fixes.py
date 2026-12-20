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


# ---------- BUG-02: login ?next= must not run javascript: URLs or leave the site ----------
def _run_safe_next_url(cases):
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = open(os.path.join(ROOT_DIR, "templates", "login.html"), encoding="utf-8").read()
    m = re.search(r"function safeNextUrl\(raw\) \{[\s\S]*?\n    \}\n", html)
    assert m, "safeNextUrl() missing from login.html"
    script = (
        "const window = { location: { origin: 'https://hub.example' } };\n"
        + m.group(0)
        + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(safeNextUrl)));"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_login_next_url_is_restricted_to_same_origin_paths():
    cases = [
        "javascript:void(document.title='PWNED')",
        " javascript:alert(1)",
        "https://evil.example/phish",
        "//evil.example",
        "/\\evil.example",
        "",
        None,
        "/ledger",
        "/groceries?tab=shop#x",
    ]
    assert _run_safe_next_url(cases) == ["/", "/", "/", "/", "/", "/", "/", "/ledger", "/groceries?tab=shop#x"]


def test_login_page_redirect_goes_through_safe_next_url():
    html = open(os.path.join(ROOT_DIR, "templates", "login.html"), encoding="utf-8").read()
    assert "window.location.href = safeNextUrl(" in html
    assert "window.location.href = nextUrl" not in html
