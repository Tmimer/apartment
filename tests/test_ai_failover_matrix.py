"""AI failover matrix with mocked HTTP providers (no real network calls)."""
import json

import httpx
import pytest

import services.ai_provider as ap
from services.gemini_service import BrainDumpResponseSchema, ParsedReceiptResponseSchema

GOOD_RECEIPT = {"merchant_name": "Shop", "items": [{"raw_name": "חלב", "normalized_name": "milk", "net_price": 6.9}]}


class _Resp:
    def __init__(self, status=200, body=None, text=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            return json.loads(self.text)  # raises like httpx does for non-JSON bodies
        return self._body


def _chat(content):
    return _Resp(200, {"choices": [{"message": {"content": content}}]})


def _install_fake_http(monkeypatch, plan, calls):
    """plan maps a host substring to a callable returning _Resp or raising."""

    class _Client:
        def __init__(self, *a, timeout=None, **kw):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            for host, handler in plan.items():
                if host in url:
                    calls.append(host)
                    return handler()
            raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(httpx, "Client", _Client)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key in ("GEMINI_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "AI_PROVIDER_ORDER", "AI_TOTAL_TIMEOUT_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "test-mistral")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.setenv("AI_PROVIDER_ORDER", "mistral,groq,openrouter")
    ap.reset_provider_cooldowns()
    yield
    ap.reset_provider_cooldowns()


def _raise(exc):
    def _f():
        raise exc
    return _f


def _scan():
    return ap.generate_structured_multimodal(prompt="p", response_schema=ParsedReceiptResponseSchema, image_bytes=b"jpeg")


@pytest.mark.parametrize("failure", [
    _raise(httpx.ReadTimeout("read timed out")),
    _raise(httpx.ConnectError("connection refused")),
    lambda: _Resp(500, text="internal error"),
    lambda: _Resp(503, text="overloaded"),
    lambda: _Resp(200, text="<html>Bad gateway</html>"),
    lambda: _chat("Sorry, I cannot read this receipt."),
    lambda: _chat("{\"items\": \"not a list\"]"),
    lambda: _Resp(200, {"choices": []}),
])
def test_backup_provider_takes_over_when_primary_fails(monkeypatch, failure):
    calls = []
    _install_fake_http(monkeypatch, {"mistral.ai": failure, "groq.com": lambda: _chat(json.dumps(GOOD_RECEIPT))}, calls)
    data, provider, _ = _scan()
    assert provider == "groq"
    assert calls == ["mistral.ai", "groq.com"]
    assert data["items"][0]["net_price"] == 6.9


def test_json_inside_markdown_fence_and_prose_is_accepted(monkeypatch):
    calls = []
    content = "Here you go:\n```json\n" + json.dumps(GOOD_RECEIPT) + "\n```"
    _install_fake_http(monkeypatch, {"mistral.ai": lambda: _chat(content)}, calls)
    data, provider, _ = _scan()
    assert provider == "mistral" and data["merchant_name"] == "Shop"


def test_rate_limit_puts_provider_in_cooldown_for_next_request(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {
        "mistral.ai": lambda: _Resp(429, text="rate limited", headers={"retry-after": "90"}),
        "groq.com": lambda: _chat(json.dumps(GOOD_RECEIPT)),
    }, calls)
    assert _scan()[1] == "groq"
    assert ap.get_cooldown_remaining(f"mistral:{ap.get_mistral_vision_model()}") > 60
    calls.clear()
    assert _scan()[1] == "groq"
    assert calls == ["groq.com"], "provider in cooldown must be skipped"


def test_all_providers_rate_limited_gives_retry_hint(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {
        "mistral.ai": lambda: _Resp(429, text="slow down", headers={"retry-after": "42"}),
        "groq.com": lambda: _Resp(429, text="slow down"),
    }, calls)
    with pytest.raises(ap.AIRateLimitError) as err:
        _scan()
    assert err.value.retry_after_seconds == 42
    assert err.value.providers_tried == ["mistral", "groq"]


def test_all_providers_timing_out_is_reported_as_busy_not_crash(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {
        "mistral.ai": _raise(httpx.ReadTimeout("t")),
        "groq.com": _raise(httpx.ReadTimeout("t")),
    }, calls)
    with pytest.raises(ap.AIRateLimitError):
        _scan()


def test_rejected_keys_do_not_leak_key_values(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {
        "mistral.ai": lambda: _Resp(401, text="Unauthorized"),
        "groq.com": lambda: _Resp(401, text="Invalid API Key"),
    }, calls)
    with pytest.raises(Exception) as err:
        _scan()
    assert "test-mistral" not in str(err.value) and "test-groq" not in str(err.value)


def test_receipt_endpoint_maps_failures_to_clear_json(monkeypatch):
    from fastapi.testclient import TestClient
    from plants_app import app
    from security import COOKIE_NAME, create_session_token

    calls = []
    _install_fake_http(monkeypatch, {
        "mistral.ai": lambda: _Resp(429, text="slow down", headers={"retry-after": "30"}),
        "groq.com": lambda: _Resp(503, text="down"),
    }, calls)
    with TestClient(app) as c:  # lifespan creates the tables in the session's temp SQLite DB
        c.cookies.set(COOKIE_NAME, create_session_token())
        r = c.post("/api/receipts/parse", files={"file": ("r.jpg", b"\xff\xd8\xff", "image/jpeg")})
    assert r.status_code == 429
    body = r.json()
    assert body["error_code"] == "AI_RATE_LIMITED" and body["retry_after_seconds"] >= 20
    assert "Retry" in body["detail"]


def test_voice_whisper_transcript_parsed_by_text_provider(monkeypatch):
    calls = []
    good = {"transcript": "", "items_to_add": [{"name": "חלב"}], "items_to_check_off": [], "expenses_to_log": [], "summary_message": "ok"}
    _install_fake_http(monkeypatch, {
        "audio/transcriptions": lambda: _Resp(200, {"text": "נגמר החלב"}),
        "groq.com/openai/v1/chat": lambda: _chat(json.dumps(good)),
    }, calls)
    data, provider, _ = ap.generate_structured_multimodal(
        prompt="p", response_schema=BrainDumpResponseSchema, audio_bytes=b"webm", audio_mime_type="audio/webm",
    )
    assert provider == "groq"
    assert data["transcript"] == "נגמר החלב"
    assert data["items_to_add"][0]["name"] == "חלב"


def test_voice_whisper_ok_but_text_providers_down_uses_local_parser(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {
        "audio/transcriptions": lambda: _Resp(200, {"text": "we're out of milk"}),
        "groq.com/openai/v1/chat": lambda: _Resp(500, text="down"),
        "mistral.ai": lambda: _Resp(500, text="down"),
    }, calls)
    data, _, _ = ap.generate_structured_multimodal(
        prompt="p", response_schema=BrainDumpResponseSchema, audio_bytes=b"webm", audio_mime_type="audio/webm",
        local_text_fallback_fn=lambda tr: {"items_to_add": [{"name": "milk"}], "items_to_check_off": [], "expenses_to_log": [], "summary_message": "local"},
    )
    assert data["transcript"] == "we're out of milk"
    assert data["items_to_add"] == [{"name": "milk"}]


def test_silent_audio_reports_no_speech(monkeypatch):
    calls = []
    _install_fake_http(monkeypatch, {"audio/transcriptions": lambda: _Resp(200, {"text": "   "})}, calls)
    with pytest.raises(ap.AINoSpeechDetectedError):
        ap.generate_structured_multimodal(prompt="p", response_schema=BrainDumpResponseSchema, audio_bytes=b"webm", audio_mime_type="audio/webm")
