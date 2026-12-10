import json as json_mod
import os
import sys

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.verify_supabase import analyze_supabase_url
from services import ai_provider, gemini_service


@pytest.fixture(autouse=True)
def clean_ai_env_and_cooldowns(monkeypatch):
    ai_provider.reset_provider_cooldowns()
    for var in (
        "GEMINI_API_KEY",
        "MISTRAL_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "AI_PROVIDER_ORDER",
        "GEMINI_MODEL",
        "GEMINI_FALLBACK_MODEL",
        "GEMINI_FALLBACK_MODELS",
        "GEMINI_THINKING_LEVEL",
        "AI_TOTAL_TIMEOUT_SECONDS",
        "GROQ_WHISPER_PROMPT",
        "GROQ_WHISPER_LANGUAGE",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    ai_provider.reset_provider_cooldowns()


class _FakeHTTPXResponse:
    def __init__(self, status_code: int, json_body=None, text: str = "", headers=None):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text or (json_mod.dumps(json_body) if json_body is not None else "")
        self.headers = headers or {}

    def json(self):
        return self._json_body


def test_gemini_429_fails_over_to_mistral_and_enriches_receipt(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-key")
    monkeypatch.setenv("MISTRAL_API_KEY", "mis-secret-key")

    gemini_calls = []

    class _RateLimitedGeminiModels:
        def generate_content(self, model, contents, config):
            gemini_calls.append(model)
            raise genai_errors.ClientError(
                429,
                {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
            )

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _RateLimitedGeminiModels()})(),
    )

    mistral_calls = []

    class _FakeHTTPXClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            mistral_calls.append({"url": url, "model": (json or {}).get("model")})
            receipt_payload = {
                "merchant_name": "Shufersal",
                "receipt_type": "supermarket",
                "currency": "ILS",
                "items": [
                    {
                        "raw_name": "עגבניות שרי",
                        "normalized_name": "cherry tomatoes",
                        "quantity": 1.0,
                        "unit": "pcs",
                        "unit_price": 14.90,
                        "gross_price": 14.90,
                        "discount_amount": 0.0,
                        "net_price": 14.90,
                        "category": "Produce",
                        "is_produce": True,
                    },
                    {
                        "raw_name": "מבצע זוגות",
                        "normalized_name": "מבצע זוגות",
                        "gross_price": -2.90,
                        "net_price": -2.90,
                        "is_discount_row": True,
                    },
                ],
            }
            return _FakeHTTPXResponse(
                200,
                json_body={"choices": [{"message": {"content": f"```json\n{json_mod.dumps(receipt_payload)}\n```"}}]},
            )

    monkeypatch.setattr(httpx, "Client", _FakeHTTPXClient)

    result = gemini_service.parse_receipt_with_gemini(b"jpg-bytes", "image/jpeg", {}, [])
    assert gemini_calls == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert len(mistral_calls) == 1
    assert mistral_calls[0]["url"] == "https://api.mistral.ai/v1/chat/completions"
    assert mistral_calls[0]["model"] == "ministral-14b-2512"
    assert result["provider_used"] == "mistral"
    assert result["model_used"] == "ministral-14b-2512"
    assert result["parser_mode"] == "mistral"
    assert len(result["items"]) == 1
    assert result["items"][0]["split_rule"] == "MIKUSH_100"
    assert result["items"][0]["discount_amount"] == 2.90
    assert result["items"][0]["net_price"] == 12.00


def test_gemini_and_mistral_429_fail_over_to_groq_vision(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("MISTRAL_API_KEY", "mis-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")

    class _RateLimitedGeminiModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _RateLimitedGeminiModels()})(),
    )

    called_urls = []

    class _FakeHTTPXClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            called_urls.append(url)
            if "mistral.ai" in url:
                return _FakeHTTPXResponse(429, text="Rate limit exceeded", headers={"Retry-After": "45"})
            return _FakeHTTPXResponse(
                200,
                json_body={
                    "choices": [
                        {
                            "message": {
                                "content": json_dumps_receipt("Rami Levy", "חלב 3%", 6.90),
                            }
                        }
                    ]
                },
            )

    monkeypatch.setattr(httpx, "Client", _FakeHTTPXClient)

    result = gemini_service.parse_receipt_with_gemini(b"jpg-bytes", "image/jpeg", {}, [])
    assert called_urls == [
        "https://api.mistral.ai/v1/chat/completions",
        "https://api.groq.com/openai/v1/chat/completions",
    ]
    assert result["provider_used"] == "groq"
    assert result["model_used"] == ai_provider.DEFAULT_GROQ_VISION_MODEL
    assert result["items"][0]["split_rule"] == "SHARED_50_50"


def json_dumps_receipt(merchant: str, item_name: str, price: float) -> str:
    return json_mod.dumps(
        {
            "merchant_name": merchant,
            "receipt_type": "supermarket",
            "currency": "ILS",
            "items": [{"raw_name": item_name, "gross_price": price, "net_price": price}],
        }
    )


def test_cooldown_circuit_breaker_skips_rate_limited_provider(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("MISTRAL_API_KEY", "mis-key")

    gemini_calls = []

    class _RateLimitedGeminiModels:
        def generate_content(self, model, contents, config):
            gemini_calls.append(model)
            raise genai_errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _RateLimitedGeminiModels()})(),
    )

    class _FakeHTTPXClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            return _FakeHTTPXResponse(
                200,
                json_body={"choices": [{"message": {"content": json_dumps_receipt("AM:PM", "לחם", 11.0)}}]},
            )

    monkeypatch.setattr(httpx, "Client", _FakeHTTPXClient)

    # First call hits Gemini -> 429 -> fails over to Mistral
    res1 = gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert res1["provider_used"] == "mistral"
    assert len(gemini_calls) == 2

    # Second call immediately skips Gemini while in cooldown (0 new Gemini calls)
    gemini_calls.clear()
    res2 = gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert res2["provider_used"] == "mistral"
    assert gemini_calls == []

    # After cooldown reset, Gemini is tried again
    ai_provider.reset_provider_cooldowns()
    res3 = gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert res3["provider_used"] == "mistral"
    assert len(gemini_calls) == 2


def test_voice_brain_dump_fails_over_to_groq_whisper_and_local_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")

    class _RateLimitedGeminiModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _RateLimitedGeminiModels()})(),
    )

    class _WhisperAndTextClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            if "/audio/transcriptions" in url:
                return _FakeHTTPXResponse(200, json_body={"text": "קניתי חלב ב-12 ונגמר עגבניות שרי"})
            bd_payload = {
                "transcript": "קניתי חלב ב-12 ונגמר עגבניות שרי",
                "items_to_add": [{"name": "עגבניות שרי", "category": "Produce"}],
                "items_to_check_off": [{"name": "חלב"}],
                "expenses_to_log": [{"description": "חלב", "amount": 12.0, "category": "Groceries"}],
                "summary_message": "Checked חלב · Added עגבניות שרי · Logged ₪12",
            }
            return _FakeHTTPXResponse(200, json_body={"choices": [{"message": {"content": json_dumps_raw(bd_payload)}}]})

    def json_dumps_raw(obj):
        return json_mod.dumps(obj, ensure_ascii=False)

    monkeypatch.setattr(httpx, "Client", _WhisperAndTextClient)

    res = gemini_service.parse_brain_dump_with_gemini(
        text_input=None,
        image_bytes=None,
        mime_type=None,
        active_profile="Tamir",
        active_grocery_items=[{"id": 7, "name": "חלב", "category": "Dairy/Eggs"}],
        audio_bytes=b"webm-bytes",
        audio_mime_type="audio/webm;codecs=opus",
    )
    assert res["provider_used"] == "groq"
    assert res["transcript"] == "קניתי חלב ב-12 ונגמר עגבניות שרי"
    assert res["items_to_add"][0]["default_split"] == "MIKUSH_100"
    assert res["expenses_to_log"][0]["amount"] == 12.0

    # Now simulate Whisper succeeding while text LLM returns 429 -> uses deterministic local parser on transcript!
    ai_provider.reset_provider_cooldowns()

    class _WhisperOnlyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            if "/audio/transcriptions" in url:
                return _FakeHTTPXResponse(200, json_body={"text": "out of avocados"})
            return _FakeHTTPXResponse(429, text="Text model rate limited")

    monkeypatch.setattr(httpx, "Client", _WhisperOnlyClient)

    res_local = gemini_service.parse_brain_dump_with_gemini(
        text_input=None,
        image_bytes=None,
        mime_type=None,
        active_profile="Mikush",
        active_grocery_items=[],
        audio_bytes=b"m4a-bytes",
        audio_mime_type="audio/mp4",
    )
    assert res_local["provider_used"] == "groq"
    assert res_local["model_used"] == ai_provider.DEFAULT_GROQ_WHISPER_MODEL
    assert res_local["parser_mode"] == "local_fallback"
    assert res_local["items_to_add"][0]["name"] == "Avocados"
    assert res_local["items_to_add"][0]["default_split"] == "MIKUSH_100"


def test_backward_compatible_gemini_monkeypatch_and_503_and_401(monkeypatch):
    # Even with GEMINI_API_KEY unset, monkeypatching _get_gemini_client still runs Gemini
    calls = []

    class _OverloadedPrimaryModels:
        def generate_content(self, model, contents, config):
            calls.append((model, config.thinking_config.thinking_level))
            if model == "gemini-3.8-flash":
                raise genai_errors.ServerError(
                    503,
                    {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}},
                )
            return type(
                "Resp",
                (),
                {"parsed": None, "text": json_dumps_receipt("Shufersal", "חלב 3%", 6.90)},
            )()

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _OverloadedPrimaryModels()})(),
    )
    res = gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert res["model_used"] == "gemini-3.5-flash-lite"
    assert res["parser_mode"] == "gemini"
    assert calls == [
        ("gemini-3.8-flash", types.ThinkingLevel.LOW),
        ("gemini-3.5-flash-lite", types.ThinkingLevel.LOW),
    ]

    # 401 fails fast without trying fallback when Gemini is only provider
    auth_calls = []

    class _InvalidKeyModels:
        def generate_content(self, model, contents, config):
            auth_calls.append(model)
            raise genai_errors.ClientError(401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}})

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _InvalidKeyModels()})(),
    )
    with pytest.raises(genai_errors.ClientError):
        gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert auth_calls == ["gemini-3.8-flash"]


def test_all_providers_rate_limited_raises_clean_error_without_secrets(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "MISTRAL_SUPER_SECRET_123")
    monkeypatch.setenv("GROQ_API_KEY", "GROQ_SUPER_SECRET_456")

    class _Always429Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            return _FakeHTTPXResponse(
                429,
                text="Too many requests for MISTRAL_SUPER_SECRET_123 GROQ_SUPER_SECRET_456",
                headers={"Retry-After": "15"},
            )

    monkeypatch.setattr(httpx, "Client", _Always429Client)

    with pytest.raises(ai_provider.AIRateLimitError) as exc_info:
        gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])

    err = exc_info.value
    assert err.providers_tried == ["mistral", "groq"]
    assert err.retry_after_seconds == 15
    assert "MISTRAL_SUPER_SECRET_123" not in str(err)
    assert "GROQ_SUPER_SECRET_456" not in str(err)


def test_missing_all_provider_keys_raises_compatible_error():
    with pytest.raises(gemini_service.GeminiAPIKeyMissingError):
        gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])


def test_get_ai_providers_status_never_leaks_keys(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "secret-mistral-xyz")
    monkeypatch.setenv("GROQ_API_KEY", "secret-groq-abc")
    monkeypatch.setenv("AI_PROVIDER_ORDER", "mistral,groq,gemini")

    status = gemini_service.get_ai_providers_status()
    assert status["provider_order"] == ["mistral", "groq", "gemini"]
    assert status["configured_providers"] == ["mistral", "groq"]
    assert status["providers"]["mistral"]["configured"] is True
    assert status["providers"]["gemini"]["configured"] is False
    serialized = json_mod.dumps(status)
    assert "secret-mistral" not in serialized
    assert "secret-groq" not in serialized


def test_analyze_supabase_url_warns_on_direct_ipv6_and_masks_password():
    direct = analyze_supabase_url("postgresql://postgres:MY_SECRET_PW@db.abcdefg.supabase.co:5432/postgres")
    assert direct["is_direct_ipv6_host"] is True
    assert direct["is_pooler_host"] is False
    assert "MY_SECRET_PW" not in direct["masked_url"]
    assert len(direct["warnings"]) == 1

    pooler = analyze_supabase_url(
        "postgresql://postgres.abcdefg:MY_SECRET_PW@aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    assert pooler["is_direct_ipv6_host"] is False
    assert pooler["is_pooler_host"] is True
    assert pooler["warnings"] == []
    assert "MY_SECRET_PW" not in pooler["masked_url"]


# ===================== Claude Code Round 1 review additions =====================

def test_openai_compat_quirks_are_coerced_for_hebrew_receipts():
    raw = {
        "merchant_name": None,
        "receipt_type": "Supermarket",
        "printed_total": "₪123.40",
        "items": [
            {
                "name": "חלב תנובה 3%",
                "quantity": "2",
                "unit": None,
                "category": None,
                "unit_price": "6,90",
                "gross_price": "13.80",
                "discount_amount": "2.00-",
                "net_price": "11.80",
                "matched_grocery_id": "null",
                "split_rule": None,
            }
        ],
    }
    data = ai_provider._validate_schema_dict(raw, gemini_service.ParsedReceiptResponseSchema)
    item = data["items"][0]
    assert data["merchant_name"] == "Supermarket Receipt"
    assert data["receipt_type"] == "supermarket"
    assert data["printed_total"] == 123.4
    assert item["raw_name"] == "חלב תנובה 3%"
    assert item["quantity"] == 2.0
    assert item["unit_price"] == 6.9
    assert item["discount_amount"] == 2.0  # trailing-minus discount stored positive
    assert item["category"] == "Pantry/Dry"
    assert item["matched_grocery_id"] is None
    assert item["split_rule"] == "SHARED_50_50"


def test_brain_dump_expense_amount_with_currency_text_is_coerced():
    raw = {
        "transcript": None,
        "items_to_add": None,
        "expenses_to_log": [{"description": "פיצה", "amount": "80 ₪", "category": None}],
        "summary_message": None,
    }
    data = ai_provider._validate_schema_dict(raw, gemini_service.BrainDumpResponseSchema)
    assert data["items_to_add"] == []
    assert data["expenses_to_log"][0]["amount"] == 80.0
    assert data["expenses_to_log"][0]["category"] == "Groceries"
    assert data["summary_message"] == ""


def test_failover_budget_stops_cascade_instead_of_hanging(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "mis-secret-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret-key")
    monkeypatch.setattr(ai_provider, "MIN_CALL_BUDGET_SECONDS", 10_000.0)

    calls = []

    class _NeverCalledClient:
        def __init__(self, *args, **kwargs):
            calls.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise AssertionError("no HTTP call should be made once the budget is spent")

    monkeypatch.setattr(httpx, "Client", _NeverCalledClient)
    with pytest.raises(ai_provider.AIRateLimitError) as exc_info:
        ai_provider.generate_structured_multimodal(
            prompt="parse",
            response_schema=gemini_service.BrainDumpResponseSchema,
        )
    assert "too long" in str(exc_info.value)
    assert calls == []


def test_per_call_timeout_is_capped_by_remaining_budget(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "mis-secret-key")
    monkeypatch.setenv("AI_TOTAL_TIMEOUT_SECONDS", "20")
    seen_timeouts = []

    class _OkClient:
        def __init__(self, *args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, data=None, files=None):
            return _FakeHTTPXResponse(
                200,
                json_body={"choices": [{"message": {"content": '{"summary_message": "ok"}'}}]},
            )

    monkeypatch.setattr(httpx, "Client", _OkClient)
    data, provider, _model = ai_provider.generate_structured_multimodal(
        prompt="parse",
        response_schema=gemini_service.BrainDumpResponseSchema,
    )
    assert provider == "mistral"
    assert data["summary_message"] == "ok"
    assert seen_timeouts and seen_timeouts[0] <= 20.0


def test_groq_whisper_filename_for_ios_m4a_mime(monkeypatch):
    captured = {}

    class _CaptureClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, data=None, files=None, json=None):
            captured["filename"], _bytes, captured["mime"] = files["file"]
            return _FakeHTTPXResponse(200, json_body={"text": "שלום"})

    monkeypatch.setattr(httpx, "Client", _CaptureClient)
    text, _model = ai_provider._transcribe_audio_with_groq("k", b"abc", "audio/x-m4a")
    assert text == "שלום"
    assert captured["filename"].endswith(".m4a")


def test_receipt_and_brain_dump_endpoints_run_ai_in_threadpool():
    src = open(os.path.join(ROOT_DIR, "routers", "receipts.py"), encoding="utf-8").read()
    assert "await run_in_threadpool(\n            parse_receipt_with_gemini," in src
    assert "await run_in_threadpool(\n            parse_brain_dump_with_gemini," in src


# ===================== Antigravity Round 2 additions =====================

def test_gemini_receives_per_call_http_timeout_and_skips_when_budget_spent(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-key")
    monkeypatch.setenv("AI_TOTAL_TIMEOUT_SECONDS", "20")

    seen_timeouts = []

    class _OkGeminiModels:
        def generate_content(self, model, contents, config):
            seen_timeouts.append(config.http_options.timeout if config.http_options else None)
            return type(
                "Resp",
                (),
                {"parsed": None, "text": json_dumps_receipt("Shufersal", "חלב", 6.90)},
            )()

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _OkGeminiModels()})(),
    )
    res = gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert res["provider_used"] == "gemini"
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] is not None and 1000 <= seen_timeouts[0] <= 20000

    # When budget is already spent, Gemini is skipped with 0 calls
    monkeypatch.setattr(ai_provider, "MIN_CALL_BUDGET_SECONDS", 10_000.0)
    called_when_spent = []

    class _NeverCalledGeminiModels:
        def generate_content(self, model, contents, config):
            called_when_spent.append(model)
            raise AssertionError("Gemini should not be called when budget is already spent")

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _NeverCalledGeminiModels()})(),
    )
    with pytest.raises(ai_provider.AIRateLimitError) as exc_info:
        gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert "too long" in str(exc_info.value)
    assert called_when_spent == []


def test_gemini_skips_fallback_model_when_budget_expires_mid_cascade(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-key")
    monkeypatch.setenv("AI_TOTAL_TIMEOUT_SECONDS", "20")
    attempts = []

    # First call succeeds in checking budget; after first 503 failure, simulate clock jump past deadline
    real_monotonic = ai_provider.time.monotonic
    base = real_monotonic()
    clock_state = {"calls": 0}

    def _advancing_monotonic():
        clock_state["calls"] += 1
        # Initial deadline & _run_gemini check + first model timeout check stay at base;
        # once the first model fails and second model checks timeout, jump past deadline.
        if len(attempts) >= 1:
            return base + 25.0
        return base

    monkeypatch.setattr(ai_provider.time, "monotonic", _advancing_monotonic)

    class _SlowPrimaryModels:
        def generate_content(self, model, contents, config):
            attempts.append(model)
            raise genai_errors.ServerError(
                503,
                {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}},
            )

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _SlowPrimaryModels()})(),
    )
    with pytest.raises(ai_provider.AIRateLimitError) as exc_info:
        gemini_service.parse_receipt_with_gemini(b"jpg", "image/jpeg", {}, [])
    assert attempts == ["gemini-3.8-flash"]
    assert "too long" in str(exc_info.value)


def test_groq_whisper_sends_hebrew_prompt_and_optional_language(monkeypatch):
    captured_data = []

    class _CaptureClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, data=None, files=None, json=None):
            captured_data.append(dict(data or {}))
            return _FakeHTTPXResponse(200, json_body={"text": "קניתי חלב"})

    monkeypatch.setattr(httpx, "Client", _CaptureClient)

    # Default: includes Hebrew grocery prompt and omits language for mixed Hebrew/English auto-detect
    text, _ = ai_provider._transcribe_audio_with_groq("k", b"abc", "audio/webm")
    assert text == "קניתי חלב"
    assert "חלב" in captured_data[-1]["prompt"]
    assert "language" not in captured_data[-1]

    # Explicit GROQ_WHISPER_LANGUAGE and disabled prompt
    monkeypatch.setenv("GROQ_WHISPER_LANGUAGE", "he")
    monkeypatch.setenv("GROQ_WHISPER_PROMPT", "off")
    ai_provider._transcribe_audio_with_groq("k", b"abc", "audio/mp4")
    assert captured_data[-1]["language"] == "he"
    assert "prompt" not in captured_data[-1]


def test_verify_supabase_row_counts_recovers_after_missing_table(tmp_path):
    from sqlalchemy import create_engine, text as sa_text
    from scripts.verify_supabase import _fetch_table_row_counts

    db_file = tmp_path / "partial.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        with eng.begin() as conn:
            conn.execute(sa_text("CREATE TABLE plants (id INTEGER PRIMARY KEY, name TEXT)"))
            conn.execute(sa_text("INSERT INTO plants (name) VALUES ('Basil'), ('Mint')"))
            conn.execute(sa_text("CREATE TABLE app_config (key TEXT PRIMARY KEY, value TEXT)"))

        counts = _fetch_table_row_counts(eng, ["missing_table_xyz", "plants", "app_config"])
        assert counts["missing_table_xyz"].startswith("<unavailable:")
        assert counts["plants"] == "2"
        assert counts["app_config"] == "0"
    finally:
        eng.dispose()


def test_hub_html_uses_abort_timeout_on_ai_fetches():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "async function _fetchWithTimeout(" in html
    assert "new AbortController()" in html
    assert "95000" in html
    assert "err.name === 'AbortError'" in html
    assert "isScanningReceipt = false;" in html


# ===================== Claude Code Round 2 review additions =====================

def _whisper_client_factory(responses, calls):
    class _SeqClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, data=None, files=None, json=None):
            calls.append(dict(data or {}))
            return responses.pop(0)

    return _SeqClient


def test_whisper_retries_without_prompt_when_groq_rejects_it(monkeypatch):
    calls = []
    responses = [
        _FakeHTTPXResponse(400, text="prompt exceeds 224 tokens"),
        _FakeHTTPXResponse(200, json_body={"text": "נגמר החלב"}),
    ]
    monkeypatch.setattr(httpx, "Client", _whisper_client_factory(responses, calls))
    text, _model = ai_provider._transcribe_audio_with_groq("k", b"abc", "audio/webm")
    assert text == "נגמר החלב"
    assert "prompt" in calls[0] and "prompt" not in calls[1]


def test_whisper_prompt_echo_on_silent_audio_is_rejected(monkeypatch):
    calls = []
    responses = [_FakeHTTPXResponse(200, json_body={"text": "חלב, ביצים, לחם, קוטג', גבינה."})]
    monkeypatch.setattr(httpx, "Client", _whisper_client_factory(responses, calls))
    with pytest.raises(ValueError, match="echoed"):
        ai_provider._transcribe_audio_with_groq("k", b"abc", "audio/webm")


def test_prompt_echo_detector_keeps_real_speech():
    prompt = ai_provider.DEFAULT_GROQ_WHISPER_PROMPT
    assert not ai_provider._is_prompt_echo("קניתי חלב ב-12 ונגמר עגבניות שרי", prompt)
    assert not ai_provider._is_prompt_echo("צריך לקנות חלב ביצים לחם וקוטג' למחר", prompt)
    assert not ai_provider._is_prompt_echo("חלב ביצים", prompt)
    assert ai_provider._is_prompt_echo("שמן זית, חזה עוף, סלמון, פסטה, אורז", prompt)


# ===================== Antigravity Round 3 additions =====================

def test_no_speech_detected_raises_dedicated_error_after_gemini_failover(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")

    class _RateLimitedGeminiModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(
        gemini_service,
        "_get_gemini_client",
        lambda: type("Client", (), {"models": _RateLimitedGeminiModels()})(),
    )

    calls = []
    responses = [_FakeHTTPXResponse(200, json_body={"text": "   "})]
    monkeypatch.setattr(httpx, "Client", _whisper_client_factory(responses, calls))

    with pytest.raises(ai_provider.AINoSpeechDetectedError):
        gemini_service.parse_brain_dump_with_gemini(
            text_input=None,
            image_bytes=None,
            mime_type=None,
            active_profile="Tamir",
            active_grocery_items=[],
            audio_bytes=b"silent-webm",
            audio_mime_type="audio/webm",
        )


def test_hub_html_handles_422_no_speech_without_webspeech_fallback():
    html = open(os.path.join(ROOT_DIR, "templates", "hub.html"), encoding="utf-8").read()
    assert "data.error_code === 'NO_SPEECH_DETECTED'" in html
    assert "Didn't catch that — try again closer to the mic" in html
