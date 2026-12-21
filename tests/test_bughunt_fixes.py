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


# ---------- BUG-08: AI payer names in other casing / Hebrew must not flip the payer ----------
@pytest.mark.parametrize("ai_payer,expected", [("tamir", "Tamir"), ("TAMIR", "Tamir"), ("תמיר", "Tamir"), ("mikush", "Mikush"), ("מיקוש", "Mikush"), ("someone", "Mikush")])
def test_brain_dump_normalizes_ai_payer_names(api, monkeypatch, ai_payer, expected):
    import routers.receipts as receipts_router

    def fake_ai(**kwargs):
        return {
            "transcript": "Tamir paid 320 for electricity",
            "items_to_add": [{"name": "Garlic", "category": "Produce", "for_member": ai_payer}],
            "items_to_check_off": [],
            "expenses_to_log": [{"description": "Electricity", "amount": 320, "category": "Electricity", "paid_by": ai_payer, "split_rule": "SHARED_50_50"}],
            "summary_message": "",
            "parser_mode": "gemini",
        }

    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", fake_ai)
    r = api.post("/api/brain-dump", json={"text": "x"}, headers={"X-Apartment-User": "Mikush"})
    assert r.status_code == 200
    assert r.json()["logged_expenses"][0]["paid_by"] == expected
    from models.groceries import GroceryItem

    db = api.Session()
    try:
        for_member = db.query(GroceryItem).filter(GroceryItem.name == "Garlic").one().for_member
    finally:
        db.close()
    assert for_member == (None if ai_payer == "someone" else expected)


# ---------- BUG-09: offline parser (used when AI is down) misread payers and amounts ----------
@pytest.mark.parametrize("text,payer,amount,category", [
    ("Mikush paid 50 for pizza", "Mikush", 50.0, None),
    ("מיקוש שילמה 50 על פיצה", "Mikush", 50.0, None),
    ("Tamir paid 320 for electricity", "Tamir", 320.0, "Electricity"),
    ("paid 1,200 for rent", "Mikush", 1200.0, "Rent"),
    ("rent 4,500", "Mikush", 4500.0, "Rent"),
    ("חשמל 320 ש\"ח", "Mikush", 320.0, "Electricity"),
    ("שילמתי 45 שקל על פיצה", "Mikush", 45.0, None),
    ("log 320 for electricity paid by Tamir", "Tamir", 320.0, "Electricity"),
])
def test_local_brain_dump_parser_reads_payer_and_amount(text, payer, amount, category):
    from services.gemini_service import parse_brain_dump_locally

    out = parse_brain_dump_locally(text, "Mikush", [])
    assert out["items_to_add"] == [], f"expense text was turned into grocery items: {out['items_to_add']}"
    assert len(out["expenses_to_log"]) == 1
    exp = out["expenses_to_log"][0]
    assert (exp["paid_by"], exp["amount"]) == (payer, amount)
    assert "שקל" not in exp["description"]
    if category:
        assert exp["category"] == category


@pytest.mark.parametrize("text,item", [("water 6", "Water 6"), ("we're out of milk", "Milk"), ("2 kg tomatoes", "Tomatoes")])
def test_local_brain_dump_parser_keeps_grocery_lines_as_items(text, item):
    from services.gemini_service import parse_brain_dump_locally

    out = parse_brain_dump_locally(text, "Tamir", [])
    assert out["expenses_to_log"] == []
    assert [i["name"].lower() for i in out["items_to_add"]] == [item.lower()]


# ---------- BUG-10: upload size / type / base64 checks ----------
@pytest.fixture()
def ai_spy(monkeypatch):
    import services.gemini_service as gemini_service
    import routers.receipts as receipts_router

    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        return ({"items": [], "merchant_name": "Shop"}, "gemini", "fake-model")

    def fake_brain_dump(**kwargs):
        calls.append(kwargs)
        return {"items_to_add": [], "items_to_check_off": [], "expenses_to_log": [], "transcript": "x", "summary_message": "ok", "parser_mode": "gemini"}

    monkeypatch.setattr(gemini_service, "generate_structured_multimodal", fake_generate)
    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", fake_brain_dump)
    return calls


def test_receipt_upload_over_limit_is_rejected_before_ai(api, ai_spy, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    big = b"\xff\xd8\xff" + b"0" * (1024 * 1024 + 10)
    r = api.post("/api/receipts/parse", files={"file": ("r.jpg", big, "image/jpeg")})
    assert r.status_code == 413
    assert "too large" in r.json()["detail"]
    assert ai_spy == []


def test_receipt_base64_over_limit_is_rejected(api, ai_spy, monkeypatch):
    import base64

    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    payload = base64.b64encode(b"0" * (1024 * 1024 + 10)).decode()
    r = api.post("/api/receipts/parse", json={"image_base64": payload})
    assert r.status_code == 413
    assert ai_spy == []


@pytest.mark.parametrize("name,mime", [("notes.txt", "text/plain"), ("bill.pdf", "application/pdf"), ("clip.mp4", "video/mp4")])
def test_receipt_non_image_upload_is_rejected_before_ai(api, ai_spy, name, mime):
    r = api.post("/api/receipts/parse", files={"file": (name, b"not an image", mime)})
    assert r.status_code == 415
    assert ai_spy == []


def test_receipt_image_upload_still_reaches_ai(api, ai_spy):
    r = api.post("/api/receipts/parse", files={"file": ("receipt.jpg", b"\xff\xd8\xff fake", "image/jpeg")})
    assert r.status_code == 200
    assert ai_spy and ai_spy[0]["image_mime_type"] == "image/jpeg"


def test_receipt_unknown_type_with_jpg_name_still_reaches_ai(api, ai_spy):
    r = api.post("/api/receipts/parse", files={"file": ("IMG_1.jpg", b"\xff\xd8\xff", "application/octet-stream")})
    assert r.status_code == 200 and len(ai_spy) == 1


@pytest.mark.parametrize("endpoint,field", [("/api/receipts/parse", "image_base64"), ("/api/brain-dump", "image_base64"), ("/api/brain-dump", "audio_base64")])
def test_broken_base64_returns_400_not_500(api, ai_spy, endpoint, field):
    r = api.post(endpoint, json={field: "!!!not-base64***"})
    assert r.status_code == 400
    assert ai_spy == []


@pytest.mark.parametrize("endpoint", ["/api/receipts/parse", "/api/brain-dump"])
def test_json_body_that_is_not_an_object_returns_400(api, ai_spy, endpoint):
    r = api.post(endpoint, json=["not", "an", "object"])
    assert r.status_code == 400


def test_brain_dump_pdf_base64_is_rejected(api, ai_spy):
    import base64

    r = api.post("/api/brain-dump", json={"image_base64": base64.b64encode(b"%PDF-1.4").decode(), "mime_type": "application/pdf"})
    assert r.status_code == 415
    assert ai_spy == []


def test_brain_dump_audio_over_limit_is_rejected(api, ai_spy, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    r = api.post("/api/brain-dump", files={"file": ("v.webm", b"0" * (1024 * 1024 + 10), "audio/webm")})
    assert r.status_code == 413
    assert ai_spy == []


# ---------- BUG-11: receipt review warns about misread totals, foreign currency and non-receipts ----------
def test_local_text_parser_reads_hebrew_printed_total():
    from services.gemini_service import parse_receipt_text_locally

    parsed = parse_receipt_text_locally("שופרסל\nחלב 3% 6.90\nלחם 9.90\nסה\"כ 16.80")
    assert parsed["printed_total"] == 16.80


def test_text_receipt_with_missing_line_warns_about_printed_total(api):
    r = api.post("/api/receipts/parse", json={"receipt_text": "שופרסל\nחלב 3% 6.90\nלחם 9.90\nסה\"כ 26.80"})
    assert r.status_code == 200
    warnings = r.json()["warnings"]
    assert len(warnings) == 1 and "26.80" in warnings[0] and "16.80" in warnings[0]


def test_text_receipt_matching_printed_total_has_no_warnings(api):
    r = api.post("/api/receipts/parse", json={"receipt_text": "שופרסל\nחלב 3% 6.90\nלחם 9.90\nסה\"כ 16.80"})
    assert r.json()["warnings"] == []


def test_ai_receipt_in_foreign_currency_and_non_receipt_are_flagged(api, monkeypatch):
    import services.gemini_service as gemini_service

    replies = iter([
        ({"merchant_name": "Duty Free", "currency": "USD", "printed_total": 12.0,
          "items": [{"raw_name": "Chocolate", "normalized_name": "chocolate", "net_price": 12.0}]}, "gemini", "m"),
        ({"merchant_name": "Supermarket Receipt", "items": []}, "gemini", "m"),
    ])
    monkeypatch.setattr(gemini_service, "generate_structured_multimodal", lambda **kw: next(replies))

    usd = api.post("/api/receipts/parse", files={"file": ("r.jpg", b"\xff\xd8\xff", "image/jpeg")}).json()
    assert any("USD" in w for w in usd["warnings"])
    assert not any("printed total" in w for w in usd["warnings"])

    cat_photo = api.post("/api/receipts/parse", files={"file": ("cat.jpg", b"\xff\xd8\xff", "image/jpeg")}).json()
    assert any("No items were found" in w for w in cat_photo["warnings"])


def test_hub_renders_receipt_warnings_and_hides_commit_for_empty_receipt():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert 'id="receipt-warnings-banner"' in html
    assert "currentReceiptReview.warnings" in html
    assert "commitBtn.style.display = (currentReceiptReview.items || []).length ? 'inline-block' : 'none';" in html


# ---------- BUG-12: ledger amounts must be finite and CUSTOM shares must add up ----------
def _tx(api, **fields):
    body = {"description": "Groceries", "total_amount": 100, "paid_by": "Tamir"}
    body.update(fields)
    return api.post("/api/ledger/transactions", json=body)


@pytest.mark.parametrize("shares", [{"tamir_share": 30, "mikush_share": 30}, {"tamir_share": 150, "mikush_share": -50}, {"tamir_share": 120}])
def test_custom_split_shares_must_add_up_to_total(api, shares):
    r = _tx(api, split_rule="CUSTOM", **shares)
    assert r.status_code == 422
    assert api.get("/api/ledger/summary").json()["unsettled_count"] == 0


def test_custom_split_with_one_share_fills_in_the_other(api):
    r = _tx(api, split_rule="CUSTOM", tamir_share=30)
    assert r.status_code == 200
    tx = r.json()["transaction"]
    assert (tx["tamir_share"], tx["mikush_share"]) == (30.0, 70.0)
    assert api.get("/api/ledger/summary").json()["net_balance"] == 70.0


def test_valid_custom_split_is_accepted(api):
    r = _tx(api, split_rule="CUSTOM", tamir_share=33.33, mikush_share=66.67)
    assert r.status_code == 200


@pytest.mark.parametrize("raw", ["Infinity", "NaN", "-Infinity"])
def test_non_finite_amounts_are_rejected_and_summary_keeps_working(api, raw):
    body = '{"description":"x","paid_by":"Tamir","total_amount":%s}' % raw
    r = api.post("/api/ledger/transactions", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422
    settle = api.post("/api/ledger/settle", content='{"amount":%s}' % raw, headers={"content-type": "application/json"})
    assert settle.status_code in (400, 422)
    assert api.get("/api/ledger/summary").status_code == 200


def test_settled_by_must_be_a_household_member_and_texts_fit_columns(api):
    assert _tx(api).status_code == 200
    assert api.post("/api/ledger/settle", json={"settled_by": "Mallory"}).status_code == 422
    assert _tx(api, description="x" * 256).status_code == 422
    assert api.post("/api/ledger/settle", json={"settled_by": "Mikush"}).status_code == 200


# ---------- BUG-13: stored text must be escaped before it is put into the page ----------
def test_recipe_units_and_category_headers_are_escaped():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "${i.amount || ''} ${i.unit || ''}" not in html
    assert "${escapeHtml(i.amount || '')} ${escapeHtml(i.unit || '')}" in html
    assert "${escapeHtml(aisleLabels[cat] || cat)}" in html


# ---------- BUG-14: voice fallback language and temporary rate-limit fallback ----------
def test_voice_fallback_defaults_to_hebrew_on_hebrew_phone_and_rate_limit_is_temporary():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "let brainDumpLang = localStorage.getItem('brain_dump_lang') || 'en-US';" not in html
    assert "startsWith('he')" in html and "? 'he-IL' : 'en-US'" in html
    assert "brainDumpSpeechFallbackUntil = Date.now() + waitSec * 1000;" in html
    assert "if (Date.now() < brainDumpSpeechFallbackUntil)" in html


# ---------- OPEN-02 (partial): session cookie is Secure behind HTTPS ----------
@pytest.mark.parametrize("headers,secure", [({"X-Forwarded-Proto": "https"}, True), ({}, False)])
def test_login_cookie_secure_flag_follows_https(headers, secure):
    from fastapi.testclient import TestClient
    from plants_app import app
    from routers.auth import reset_login_throttle
    from security import APP_PASSCODE

    reset_login_throttle()
    r = TestClient(app).post("/api/auth/login", json={"passcode": APP_PASSCODE}, headers=headers)
    assert r.status_code == 200
    cookie_header = r.headers["set-cookie"].lower()
    assert ("secure" in cookie_header) is secure
    assert "httponly" in cookie_header and "samesite=lax" in cookie_header


# ---------- OPEN-05: Splitwise import skips non-shekel rows instead of importing them as ILS ----------
def test_splitwise_import_skips_foreign_currency_rows(api):
    csv_text = (
        "Date,Description,Category,Cost,Currency,Tamir,Mikush\n"
        "2026-11-02,Groceries,Groceries,100.00,ILS,50.00,-50.00\n"
        "2026-11-03,Hotel abroad,Travel,200.00,USD,100.00,-100.00\n"
        "2026-11-04,Pizza,Dining out,60.00,,-30.00,30.00\n"
    )
    r = api.post("/api/ledger/import-splitwise", json={"csv_content": csv_text})
    assert r.status_code == 200
    body = r.json()
    assert body["imported_count"] == 2
    assert body["skipped_foreign_currency"] == ["Hotel abroad (USD)"]
    assert "non-shekel" in body["message"]
    assert api.get("/api/ledger/summary").json()["net_balance"] == 20.0


# ---------- OPEN-06: AI text longer than the Postgres columns is clipped, not a 500 ----------
def test_brain_dump_clips_long_ai_text_to_column_sizes(api, monkeypatch):
    import routers.receipts as receipts_router
    from models.groceries import GroceryItem, GroceryPurchaseHistory
    from models.ledger import LedgerTransaction

    long = "א" * 400
    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", lambda **kw: {
        "items_to_add": [{"name": long, "unit": "חבילה משפחתית גדולה במיוחד של שש יחידות", "category": "Produce"}],
        "items_to_check_off": [{"name": long}],
        "expenses_to_log": [{"description": long, "amount": 10, "category": "Date Night / Takeout and dinner and drinks and more", "paid_by": "Tamir"}],
        "summary_message": "", "parser_mode": "gemini",
    })
    assert api.post("/api/brain-dump", json={"text": "x"}).status_code == 200
    db = api.Session()
    try:
        g = db.query(GroceryItem).one()
        assert len(g.name) <= 255 and len(g.unit) <= 30
        tx = db.query(LedgerTransaction).one()
        assert len(tx.description) <= 255 and len(tx.category) <= 50
        assert all(len(h.item_name) <= 255 for h in db.query(GroceryPurchaseHistory).all())
    finally:
        db.close()


# ---------- OPEN-04: re-scanning an already committed receipt is flagged ----------
def test_rescanning_committed_receipt_shows_warning(api):
    text = "שופרסל\nחלב 3% 6.90\nלחם 9.90\nסה\"כ 16.80"
    first = api.post("/api/receipts/parse", json={"receipt_text": text}).json()
    assert first["warnings"] == []
    commit = api.post("/api/receipts/commit", json={"merchant_name": first["merchant_name"], "paid_by": "Tamir", "items": first["items"]})
    assert commit.status_code == 200
    again = api.post("/api/receipts/parse", json={"receipt_text": text}).json()
    assert any("already added" in w for w in again["warnings"])
    other = api.post("/api/receipts/parse", json={"receipt_text": "שופרסל\nחלב 3% 6.90\nלחם 8.90\nסה\"כ 15.80"}).json()
    assert not any("already added" in w for w in other["warnings"])


# ---------- BUG-17: double-tap on a partial Settle Up recorded the payment twice ----------
def test_partial_settle_double_tap_records_payment_once(api):
    from concurrent.futures import ThreadPoolExecutor

    api.post("/api/ledger/transactions", json={"description": "x", "total_amount": 100, "paid_by": "Tamir"})  # Mikush owes 50
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: api.post("/api/ledger/settle", json={"amount": 10}).json(), range(2)))
    assert sorted(bool(r.get("duplicate")) for r in results) == [False, True]
    s = api.get("/api/ledger/summary").json()
    assert s["net_balance"] == 40.0
    assert len(s["settlement_history"]) == 1


def test_hub_guards_settle_up_and_reports_delete_errors():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "if (isSubmittingSettleUp) return;" in html
    assert "Could not delete (HTTP ${res.status})" in html


# ---------- OPEN-06: any over-long text is clipped to its column size before it reaches the database ----------
def test_all_models_clip_long_strings_on_insert_and_update(api):
    from models.dates import DateSpot
    from models.ledger import LedgerTransaction

    db = api.Session()
    try:
        tx = LedgerTransaction(description="d" * 400, category="c" * 80, paid_by="Tamir", total_amount=1.0,
                               tamir_share=0.5, mikush_share=0.5, source_type="s" * 40)
        db.add(tx)
        db.commit()
        db.refresh(tx)
        assert (len(tx.description), len(tx.category), len(tx.source_type)) == (255, 50, 30)
        tx.category = "x" * 70
        db.commit()
        db.refresh(tx)
        assert len(tx.category) == 50

        spot = DateSpot(name="n" * 300, location_area="a" * 200)
        db.add(spot)
        db.commit()
        db.refresh(spot)
        assert len(spot.location_area) == 150
    finally:
        db.query(DateSpot).delete()
        db.commit()
        db.close()


# ---------- BUG-17: a grocery deleted on one phone stayed on the other phone's list ----------
def test_grocery_sync_reports_deletions(api):
    a = api.post("/groceries/api/items", json={"name": "Milk"}).json()
    api.post("/groceries/api/items", json={"name": "Bread"})
    listing = api.get("/groceries/api/items").json()
    since, shown = listing["last_updated_at"], len(listing["items"])
    assert api.get("/groceries/api/sync", params={"since": since, "count": shown}).json()["changed"] is False

    item_id = (a.get("item") or a)["id"]
    assert api.delete(f"/groceries/api/items/{item_id}").status_code == 200
    synced = api.get("/groceries/api/sync", params={"since": since, "count": shown}).json()
    assert synced["changed"] is True
    assert "Milk" not in [i["name"] for i in synced["items"]]


def test_grocery_sync_clears_list_when_everything_was_deleted(api):
    created = api.post("/groceries/api/items", json={"name": "Eggs"}).json()
    listing = api.get("/groceries/api/items").json()
    api.delete(f"/groceries/api/items/{(created.get('item') or created)['id']}")
    synced = api.get("/groceries/api/sync", params={"since": listing["last_updated_at"], "count": len(listing["items"])}).json()
    assert synced["changed"] is True and synced["items"] == []


def test_grocery_sync_without_count_keeps_old_behaviour(api):
    api.post("/groceries/api/items", json={"name": "Rice"})
    since = api.get("/groceries/api/items").json()["last_updated_at"]
    assert api.get("/groceries/api/sync", params={"since": since}).json()["changed"] is False


def test_login_throttle_table_forgets_stale_clients():
    import routers.auth as auth

    auth.reset_login_throttle()
    try:
        old = 0.0
        for i in range(1005):
            auth._login_failures[f"10.0.{i // 256}.{i % 256}"] = auth.deque([old])
        auth._recent_failures("203.0.113.1", old + auth.LOGIN_WINDOW_SECONDS + 5)
        assert len(auth._login_failures) == 1
    finally:
        auth.reset_login_throttle()


def test_hub_guards_meal_to_cart_against_double_tap():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "if (isPushingMealToCart) return;" in html


# ---------- BUG-18: one plant with an extreme interval broke the whole Plants tab ----------
@pytest.mark.parametrize("interval", [1e9, 0, -24, 24 * 366])
def test_plant_interval_out_of_range_is_rejected_and_list_keeps_working(api, interval):
    r = api.post("/plants/api/plants", json={"name": "Basil", "initial_interval_hours": interval})
    assert r.status_code == 422
    assert api.get("/plants/api/list").status_code == 200


def test_plant_list_survives_a_bad_interval_already_in_the_database(api):
    from models.plants import Plant

    db = api.Session()
    try:
        db.add(Plant(name="Legacy", initial_interval_hours=1e9))
        db.commit()
        r = api.get("/plants/api/list")
        assert r.status_code == 200
        legacy = next(p for p in r.json()["plants"] if p["name"] == "Legacy")
        assert legacy["predicted_interval_hours"] <= 24 * 365
    finally:
        db.query(Plant).filter(Plant.name == "Legacy").delete()
        db.commit()
        db.close()


def test_watering_in_the_future_is_rejected(api):
    import datetime as dt

    plant_id = api.post("/plants/api/plants", json={"name": "Mint"}).json()["id"]
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)).isoformat()
    assert api.post(f"/plants/api/water/{plant_id}", json={"soil_state": "ideal", "watered_at": future}).status_code == 422
    ok = api.post(f"/plants/api/water/{plant_id}", json={"soil_state": "ideal", "watered_at": dt.datetime.now(dt.timezone.utc).isoformat()})
    assert ok.status_code == 200
    api.delete(f"/plants/api/plants/{plant_id}")


# ---------- BUG-19: validation errors (422) showed "[object Object]" instead of the reason ----------
def test_api_error_message_helper_reads_string_and_validation_details():
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    m = re.search(r"function apiErrorMessage\(data, fallback\) \{[\s\S]*?\r?\n    \}\r?\n", html)
    assert m, "apiErrorMessage() missing from hub.html"
    cases = [
        {"detail": "Too many wrong passcodes."},
        {"detail": [{"loc": ["body", "initial_interval_hours"], "msg": "Input should be less than or equal to 8760"}]},
        {"detail": [{"loc": ["body", "watered_at"], "msg": "Value error, Watering time can't be in the future."}]},
        {"detail": [{"loc": ["body"], "msg": "Value error, Custom shares must add up to the total"}]},
        {},
        None,
    ]
    script = m.group(0) + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(d => apiErrorMessage(d, 'fallback'))));"
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout)
    assert out == [
        "Too many wrong passcodes.",
        "initial interval hours: Input should be less than or equal to 8760",
        "watered at: Watering time can't be in the future.",
        "Custom shares must add up to the total",
        "fallback",
        "fallback",
    ]
    assert "new Error(data.detail ||" not in html
    assert 'throw new Error("Failed to save plant")' not in html


# ---------- BUG-20: absurd integers overflowed the database column with HTTP 500 ----------
@pytest.mark.parametrize("field,value", [("release_year", 10**20), ("release_year", 2**40), ("runtime_min", -5)])
def test_movie_numbers_out_of_range_are_rejected(api, field, value):
    r = api.post("/dates/api/movies", json={"title": "Movie", field: value})
    assert r.status_code == 422


def test_movie_with_normal_numbers_is_accepted(api):
    r = api.post("/dates/api/movies", json={"title": "Movie", "release_year": 2024, "runtime_min": 118})
    assert r.status_code == 200


def test_meal_prep_time_out_of_range_is_rejected(api):
    assert api.post("/meals/api/meals", json={"title": "Soup", "prep_time_min": 10**12}).status_code == 422


# ---------- BUG-22: receipts / Brain Dump crossed the wrong items off the grocery list ----------
_LIST = [{"id": 1, "name": "שום"}, {"id": 2, "name": "תה"}, {"id": 3, "name": "חלב"}, {"id": 4, "name": "Tea"},
         {"id": 5, "name": "עגבניות"}, {"id": 6, "name": "eggs"}, {"id": 7, "name": "מים"}]


@pytest.mark.parametrize("bought,expected", [
    ("שומשום מלא", None),          # sesame is not garlic
    ("שוקולד חלב", None),          # milk chocolate is not milk (and not tea)
    ("Steak", None),               # 'tea' is inside 'steak'
    ("חלב תנובה 3% 1 ליטר", "חלב"),
    ("עגבניות שרי", "עגבניות"),     # a variant still crosses off the listed product
    ("Cherry tomatoes", "עגבניות"),
    ("ביצים L 12", "eggs"),
    ("תה ירוק ויסוצקי", "תה"),
    ("מים מינרלים 1.5 ליטר", "מים"),
])
def test_receipt_item_to_grocery_matching(bought, expected):
    from services.gemini_service import _match_active_grocery_item, normalize_item_key

    match = _match_active_grocery_item(bought, normalize_item_key(bought), _LIST)
    assert (match["name"] if match else None) == expected


def test_committing_sesame_receipt_keeps_garlic_on_the_list(api):
    from models.groceries import GroceryItem

    api.post("/groceries/api/items", json={"name": "שום"})
    r = api.post("/api/receipts/commit", json={"merchant_name": "Shop", "paid_by": "Tamir",
                                               "items": [{"raw_name": "שומשום מלא", "gross_price": 12.0, "net_price": 12.0}]})
    assert r.status_code == 200 and r.json()["auto_checked_items"] == []
    db = api.Session()
    try:
        assert db.query(GroceryItem).filter(GroceryItem.name == "שום").one().is_checked is False
    finally:
        db.close()


def test_brain_dump_bought_steak_does_not_check_off_tea(api, monkeypatch):
    import routers.receipts as receipts_router
    from models.groceries import GroceryItem

    api.post("/groceries/api/items", json={"name": "Tea"})
    monkeypatch.setattr(receipts_router, "parse_brain_dump_with_gemini", lambda **kw: {
        "items_to_add": [], "expenses_to_log": [], "summary_message": "", "parser_mode": "gemini",
        "items_to_check_off": [{"name": "Steak"}],
    })
    assert api.post("/api/brain-dump", json={"text": "bought steak"}).status_code == 200
    db = api.Session()
    try:
        assert db.query(GroceryItem).filter(GroceryItem.name == "Tea").one().is_checked is False
    finally:
        db.close()


def test_meal_cart_preview_does_not_mark_sesame_as_already_on_list(api):
    api.post("/groceries/api/items", json={"name": "שום"})
    meal = api.post("/meals/api/meals", json={"title": "Salad", "ingredients": [
        {"ingredient_name": "שומשום", "amount": 1, "unit": "pack"},
        {"ingredient_name": "שום", "amount": 2, "unit": "pcs"},
    ]}).json()
    meal_id = (meal.get("meal") or meal)["id"]
    preview = api.get(f"/meals/api/meals/{meal_id}/cart-preview").json()["ingredients"]
    flags = {i["ingredient_name"]: i["already_on_grocery_list"] for i in preview}
    assert flags == {"שומשום": False, "שום": True}
