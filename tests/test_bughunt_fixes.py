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


# ---------- shared app client for API-level regression tests ----------
@pytest.fixture(scope="module")
def api():
    import tempfile
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database import Base, get_db
    from plants_app import app
    from security import COOKIE_NAME, create_session_token

    fd, path = tempfile.mkstemp(prefix="bughunt_", suffix=".db")
    os.close(fd)
    eng = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=eng)

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    with TestClient(app) as c:
        c.cookies.set(COOKIE_NAME, create_session_token())
        c.Session = Session
        yield c
    app.dependency_overrides.clear()
    eng.dispose()
    try:
        os.remove(path)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _clean_ledger_tables(request):
    if "api" not in request.fixturenames:
        yield
        return
    api = request.getfixturevalue("api")
    from models.groceries import GroceryItem, GroceryPurchaseHistory
    from models.ledger import LedgerSettlement, LedgerTransaction, ReceiptScan
    from services.ai_provider import reset_provider_cooldowns

    db = api.Session()
    for model in (LedgerTransaction, LedgerSettlement, ReceiptScan, GroceryPurchaseHistory, GroceryItem):
        db.query(model).delete()
    db.commit()
    db.close()
    reset_provider_cooldowns()
    yield


# ---------- BUG-03: CORS must not hand the ledger to any website ----------
def test_cors_does_not_reflect_foreign_origin_with_credentials(api):
    r = api.get("/api/ledger/summary", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") is None
    pre = api.options(
        "/api/ledger/transactions",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert pre.headers.get("access-control-allow-origin") is None


# ---------- BUG-04: passcode guessing is throttled ----------
def test_login_is_throttled_after_repeated_wrong_passcodes():
    from fastapi.testclient import TestClient
    from plants_app import app
    from routers.auth import LOGIN_MAX_FAILURES, reset_login_throttle
    from security import APP_PASSCODE

    reset_login_throttle()
    c = TestClient(app)
    try:
        codes = [c.post("/api/auth/login", json={"passcode": f"wrong-{i}"}).status_code for i in range(LOGIN_MAX_FAILURES)]
        assert set(codes) == {401}
        blocked = c.post("/api/auth/login", json={"passcode": APP_PASSCODE})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0

        # A different client (right-most X-Forwarded-For hop) is not locked out by someone else's guesses
        other = c.post("/api/auth/login", json={"passcode": APP_PASSCODE}, headers={"X-Forwarded-For": "spoofed, 203.0.113.9"})
        assert other.status_code == 200
    finally:
        reset_login_throttle()


def test_successful_login_clears_failure_count():
    from fastapi.testclient import TestClient
    from plants_app import app
    from routers.auth import LOGIN_MAX_FAILURES, reset_login_throttle
    from security import APP_PASSCODE

    reset_login_throttle()
    c = TestClient(app)
    try:
        for i in range(LOGIN_MAX_FAILURES - 1):
            assert c.post("/api/auth/login", json={"passcode": f"typo-{i}"}).status_code == 401
        assert c.post("/api/auth/login", json={"passcode": APP_PASSCODE}).status_code == 200
        assert c.post("/api/auth/login", json={"passcode": "typo-again"}).status_code == 401
    finally:
        reset_login_throttle()


# ---------- BUG-05 / BUG-06: duplicate and empty receipt commits ----------
def _commit_payload(**overrides):
    payload = {
        "merchant_name": "Test Market",
        "receipt_type": "supermarket",
        "paid_by": "Tamir",
        "items": [
            {"raw_name": "חלב 3%", "gross_price": 6.90, "net_price": 6.90, "quantity": 1},
            {"raw_name": "לחם", "gross_price": 9.90, "net_price": 9.90, "quantity": 1},
        ],
    }
    payload.update(overrides)
    return payload


def _ledger_rows(api):
    from models.ledger import LedgerTransaction, ReceiptScan

    db = api.Session()
    try:
        return db.query(LedgerTransaction).count(), db.query(ReceiptScan).count()
    finally:
        db.close()


def test_double_commit_of_same_receipt_logs_it_once(api):
    first = api.post("/api/receipts/commit", json=_commit_payload())
    second = api.post("/api/receipts/commit", json=_commit_payload())
    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["transaction_id"] == first.json()["transaction_id"]
    assert _ledger_rows(api) == (1, 1)
    assert api.get("/api/ledger/summary").json()["net_balance"] == 8.40


def test_concurrent_double_tap_commit_logs_once(api):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: api.post("/api/receipts/commit", json=_commit_payload()).status_code, range(2)))
    assert results == [200, 200]
    assert _ledger_rows(api) == (1, 1)


def test_different_receipt_or_payer_is_not_treated_as_duplicate(api):
    assert api.post("/api/receipts/commit", json=_commit_payload()).status_code == 200
    assert api.post("/api/receipts/commit", json=_commit_payload(paid_by="Mikush")).json().get("duplicate") is None
    other_items = [{"raw_name": "חלב 3%", "gross_price": 7.90, "net_price": 7.90, "quantity": 1}]
    assert api.post("/api/receipts/commit", json=_commit_payload(items=other_items)).json().get("duplicate") is None
    assert _ledger_rows(api) == (3, 3)


def test_recommit_after_deleting_ledger_entry_is_allowed(api):
    tx_id = api.post("/api/receipts/commit", json=_commit_payload()).json()["transaction_id"]
    assert api.delete(f"/api/ledger/transactions/{tx_id}").status_code == 200
    again = api.post("/api/receipts/commit", json=_commit_payload())
    assert again.status_code == 200 and again.json().get("duplicate") is None
    assert _ledger_rows(api)[0] == 1


@pytest.mark.parametrize("items", [[], [{"raw_name": "שקית", "gross_price": 0, "net_price": 0}]])
def test_commit_with_no_priced_items_is_refused(api, items):
    r = api.post("/api/receipts/commit", json=_commit_payload(items=items))
    assert r.status_code == 400
    assert _ledger_rows(api) == (0, 0)


def test_hub_guards_receipt_commit_and_expense_against_double_tap():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "if (!currentReceiptReview || isCommittingReceipt) return;" in html
    assert "if (isSubmittingLedgerExpense) return;" in html


# ---------- BUG-07: malformed AI JSON must fail over instead of erroring ----------
class _FakeGeminiResponse:
    def __init__(self, text):
        self.text = text
        self.parsed = None


def _fake_gemini_factory(replies, calls):
    class _Models:
        def generate_content(self, model, contents, config):
            calls.append(model)
            return _FakeGeminiResponse(replies[model])

    class _Client:
        models = _Models()

    return lambda: _Client()


def test_malformed_gemini_json_tries_gemini_fallback_model(monkeypatch):
    import services.ai_provider as ap
    from services.gemini_service import ParsedReceiptResponseSchema

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    ap.reset_provider_cooldowns()
    calls = []
    factory = _fake_gemini_factory(
        {
            "primary-model": "Sorry, the image is blurry {{ not json",
            "fallback-model": json.dumps({"merchant_name": "Shop", "items": [{"raw_name": "חלב", "normalized_name": "milk", "net_price": 6.9}]}),
        },
        calls,
    )
    data, provider, model = ap.generate_structured_multimodal(
        prompt="p",
        response_schema=ParsedReceiptResponseSchema,
        image_bytes=b"jpeg",
        gemini_client_factory=factory,
        gemini_models=["primary-model", "fallback-model"],
    )
    assert calls == ["primary-model", "fallback-model"]
    assert (provider, model) == ("gemini", "fallback-model")
    assert data["items"][0]["net_price"] == 6.9


def test_malformed_json_from_every_gemini_model_fails_over_to_mistral(monkeypatch):
    import services.ai_provider as ap
    from services.gemini_service import ParsedReceiptResponseSchema

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    ap.reset_provider_cooldowns()
    calls = []
    factory = _fake_gemini_factory({"g1": "not json", "g2": "{\"items\": \"oops\"]"}, calls)
    monkeypatch.setattr(
        ap, "_call_openai_compat_json",
        lambda provider, **kw: {"merchant_name": "Shop", "items": [], "receipt_type": "supermarket", "currency": "ILS", "printed_total": None, "receipt_date": None},
    )
    data, provider, _ = ap.generate_structured_multimodal(
        prompt="p",
        response_schema=ParsedReceiptResponseSchema,
        image_bytes=b"jpeg",
        gemini_client_factory=factory,
        gemini_models=["g1", "g2"],
    )
    assert calls == ["g1", "g2"]
    assert provider == "mistral"
