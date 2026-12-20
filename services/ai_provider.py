import base64
import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

import httpx
from pydantic import BaseModel

DEFAULT_PROVIDER_ORDER: Tuple[str, ...] = ("gemini", "mistral", "groq", "openrouter")
_VALID_PROVIDERS = set(DEFAULT_PROVIDER_ORDER)

DEFAULT_MISTRAL_VISION_MODEL = "ministral-14b-2512"
DEFAULT_MISTRAL_TEXT_MODEL = "mistral-small-latest"
DEFAULT_GROQ_VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"
DEFAULT_GROQ_TEXT_MODEL = "llama-3.3-70b-versatile"
DEFAULT_GROQ_WHISPER_MODEL = "whisper-large-v3-turbo"
DEFAULT_GROQ_WHISPER_PROMPT = (
    "חלב, ביצים, לחם, קוטג', גבינה, עגבניות שרי, מלפפון, אבוקדו, בצל, שום, "
    "שמן זית, חזה עוף, סלמון, פסטה, אורז, נייר טואלט, שקיות אשפה, סבון כלים, "
    "מבצע, הנחה, פיקדון, שופרסל, רמי לוי, וולט, קניתי, נגמר, שילמתי, שקל, Tamir, Mikush."
)
DEFAULT_OPENROUTER_MODEL = "google/gemini-2.5-flash"

_RETRYABLE_STATUS_CODES = {404, 429, 500, 502, 503, 504}
_NON_RETRYABLE_STATUS_CODES = {400, 401, 403}
_RETRYABLE_ERROR_MARKERS = (
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "HIGH DEMAND",
    "OVERLOADED",
    "TRY AGAIN LATER",
    "RATE LIMIT",
    "TOO MANY REQUESTS",
    "NOT_FOUND",
    "TIMEOUT",
    "TIMED OUT",
)
_RATE_LIMIT_MARKERS = (
    "RESOURCE_EXHAUSTED",
    "RATE LIMIT",
    "TOO MANY REQUESTS",
    "QUOTA EXCEEDED",
)
_NON_RETRYABLE_ERROR_MARKERS = (
    "API_KEY_INVALID",
    "API KEY NOT VALID",
    "PERMISSION_DENIED",
    "UNAUTHENTICATED",
    "INVALID_API_KEY",
)

_AUDIO_EXT_BY_MIME = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/mp4a-latm": "m4a",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mp3": "mp3",
    "video/mp4": "mp4",
    "video/webm": "webm",
}

_cooldown_lock = threading.Lock()
_cooldowns: Dict[str, float] = {}
_consecutive_429s: Dict[str, int] = {}

BASE_COOLDOWN_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 300.0

# Per-HTTP-call cap and total budget across the whole failover cascade, so a phone
# never waits minutes while 3-4 providers time out one after another.
PER_CALL_TIMEOUT_SECONDS = 45.0
DEFAULT_TOTAL_BUDGET_SECONDS = 80.0
MIN_CALL_BUDGET_SECONDS = 6.0


def get_total_budget_seconds() -> float:
    raw = (os.getenv("AI_TOTAL_TIMEOUT_SECONDS") or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_TOTAL_BUDGET_SECONDS
    except ValueError:
        val = DEFAULT_TOTAL_BUDGET_SECONDS
    return max(MIN_CALL_BUDGET_SECONDS, val)


class GeminiAPIKeyMissingError(Exception):
    """Raised when no AI provider API key is configured."""


class AIProviderNotConfiguredError(GeminiAPIKeyMissingError):
    """Raised when zero configured AI providers are available for the request."""


class AIRateLimitError(Exception):
    """Raised when all attempted AI providers fail due to rate limits or overload."""

    def __init__(self, message: str, providers_tried: Optional[List[str]] = None, retry_after_seconds: int = 30):
        super().__init__(message)
        self.providers_tried = providers_tried or []
        self.retry_after_seconds = retry_after_seconds


class AINoSpeechDetectedError(ValueError):
    """Raised when voice audio contains no recognizable speech (empty or prompt-echo transcript)."""


class _ProviderHTTPError(Exception):
    def __init__(self, provider: str, status_code: int, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.code = status_code
        self.retry_after = retry_after


def _clean_api_key(env_name: str) -> str:
    val = (os.getenv(env_name) or "").strip().strip('"').strip("'")
    if not val:
        return ""
    lower = val.lower()
    if lower.startswith("your-") and lower.endswith("-here"):
        return ""
    return val


def get_provider_order() -> List[str]:
    raw = (os.getenv("AI_PROVIDER_ORDER") or "").strip()
    if not raw:
        return list(DEFAULT_PROVIDER_ORDER)
    order: List[str] = []
    for part in raw.split(","):
        p = part.strip().lower()
        if p in _VALID_PROVIDERS and p not in order:
            order.append(p)
    return order or list(DEFAULT_PROVIDER_ORDER)


def get_mistral_vision_model() -> str:
    return (os.getenv("MISTRAL_VISION_MODEL") or DEFAULT_MISTRAL_VISION_MODEL).strip() or DEFAULT_MISTRAL_VISION_MODEL


def get_mistral_text_model() -> str:
    return (os.getenv("MISTRAL_TEXT_MODEL") or DEFAULT_MISTRAL_TEXT_MODEL).strip() or DEFAULT_MISTRAL_TEXT_MODEL


def get_groq_vision_model() -> str:
    return (os.getenv("GROQ_VISION_MODEL") or DEFAULT_GROQ_VISION_MODEL).strip() or DEFAULT_GROQ_VISION_MODEL


def get_groq_text_model() -> str:
    return (os.getenv("GROQ_TEXT_MODEL") or DEFAULT_GROQ_TEXT_MODEL).strip() or DEFAULT_GROQ_TEXT_MODEL


def get_groq_whisper_model() -> str:
    return (os.getenv("GROQ_WHISPER_MODEL") or DEFAULT_GROQ_WHISPER_MODEL).strip() or DEFAULT_GROQ_WHISPER_MODEL


def get_groq_whisper_prompt() -> str:
    raw = os.getenv("GROQ_WHISPER_PROMPT")
    if raw is None:
        return DEFAULT_GROQ_WHISPER_PROMPT
    cleaned = raw.strip()
    if cleaned.lower() in ("", "none", "off", "false", "disabled"):
        return ""
    return cleaned


def get_groq_whisper_language() -> str:
    cleaned = (os.getenv("GROQ_WHISPER_LANGUAGE") or "").strip()
    if cleaned.lower() in ("", "auto", "none", "off", "false", "disabled"):
        return ""
    return cleaned


def get_openrouter_model() -> str:
    return (os.getenv("OPENROUTER_MODEL") or DEFAULT_OPENROUTER_MODEL).strip() or DEFAULT_OPENROUTER_MODEL


def reset_provider_cooldowns() -> None:
    """Clears all active provider/model cooldown timers (useful in tests)."""
    with _cooldown_lock:
        _cooldowns.clear()
        _consecutive_429s.clear()


def get_cooldown_remaining(key: str) -> float:
    now = time.monotonic()
    with _cooldown_lock:
        expiry = _cooldowns.get(key, 0.0)
        if expiry <= now:
            _cooldowns.pop(key, None)
            return 0.0
        return round(expiry - now, 2)


def is_in_cooldown(key: str) -> bool:
    return get_cooldown_remaining(key) > 0.0


def record_rate_limit(key: str, retry_after: Optional[float] = None) -> float:
    now = time.monotonic()
    with _cooldown_lock:
        count = _consecutive_429s.get(key, 0) + 1
        _consecutive_429s[key] = count
        base = BASE_COOLDOWN_SECONDS if count == 1 else MAX_COOLDOWN_SECONDS
        duration = min(MAX_COOLDOWN_SECONDS, max(base, float(retry_after or 0.0)))
        _cooldowns[key] = now + duration
        return duration


def record_success(key: str) -> None:
    with _cooldown_lock:
        _cooldowns.pop(key, None)
        _consecutive_429s.pop(key, None)


def _is_auth_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    status_text = str(getattr(exc, "status", "") or "").upper()
    combined = f"{status_text} {str(exc).upper()}"
    if code in (401, 403):
        return True
    return any(m in combined for m in _NON_RETRYABLE_ERROR_MARKERS)


def _is_rate_limit_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code == 429:
        return True
    status_text = str(getattr(exc, "status", "") or "").upper()
    combined = f"{status_text} {str(exc).upper()}"
    return any(m in combined for m in _RATE_LIMIT_MARKERS)


def should_fallback_model(exc: Exception) -> bool:
    """Returns True when an API failure reflects overload, high demand, rate limits, or unavailable model."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    status_text = str(getattr(exc, "status", "") or "").upper()
    combined = f"{status_text} {str(exc).upper()}"

    if any(marker in combined for marker in _NON_RETRYABLE_ERROR_MARKERS):
        return False
    if code in _NON_RETRYABLE_STATUS_CODES:
        return False
    if code in _RETRYABLE_STATUS_CODES:
        return True
    if any(marker in combined for marker in _RETRYABLE_ERROR_MARKERS):
        return True
    return isinstance(exc, (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.TransportError))


def _is_malformed_ai_output(exc: Exception) -> bool:
    """True when the model answered but its output was not usable JSON for the schema.

    Such a glitch is specific to one model's reply, so the next model in the chain deserves a try.
    (pydantic's ValidationError and json.JSONDecodeError are both ValueError subclasses.)
    """
    return isinstance(exc, ValueError) and not isinstance(exc, AINoSpeechDetectedError)


def get_ai_providers_status() -> dict:
    """Returns configured AI providers, capabilities, and cooldown status without leaking secrets."""
    order = get_provider_order()
    configured = {
        "gemini": bool(_clean_api_key("GEMINI_API_KEY")),
        "mistral": bool(_clean_api_key("MISTRAL_API_KEY")),
        "groq": bool(_clean_api_key("GROQ_API_KEY")),
        "openrouter": bool(_clean_api_key("OPENROUTER_API_KEY")),
    }
    capabilities = {
        "gemini": ["vision", "audio", "text"],
        "mistral": ["vision", "text"],
        "groq": ["vision", "audio_whisper", "text"],
        "openrouter": ["vision", "text"],
    }
    now = time.monotonic()
    with _cooldown_lock:
        active_cooldowns = {
            k: round(exp - now, 1)
            for k, exp in _cooldowns.items()
            if exp > now
        }
    return {
        "provider_order": order,
        "configured_providers": [p for p in order if configured.get(p)],
        "providers": {
            p: {
                "configured": configured[p],
                "capabilities": capabilities[p],
            }
            for p in order
        },
        "active_cooldowns_seconds": active_cooldowns,
    }


def _extract_json_dict(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty AI response")

    # Strip ```json ... ``` or ``` ... ``` fences
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("AI response did not contain a valid JSON object")


_NUMBER_CLEAN_RE = re.compile(r"[^0-9.\-]")


def _coerce_number(value: Any) -> Any:
    """Turns '12.90', '₪12.90', '1,234.50', '3.00-' (Israeli trailing-minus discount) into floats."""
    if value is None or isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return value
    txt = value.strip()
    if not txt or txt.lower() in ("null", "none", "n/a", "-"):
        return None
    negative = txt.endswith("-") or txt.startswith("-") or (txt.startswith("(") and txt.endswith(")"))
    # Treat a lone comma as a decimal separator ("12,90"), otherwise as thousands ("1,234.50")
    if "," in txt and "." not in txt and re.search(r",\d{1,2}$", txt):
        txt = txt.replace(",", ".")
    else:
        txt = txt.replace(",", "")
    digits = _NUMBER_CLEAN_RE.sub("", txt).replace("-", "")
    if not digits or digits.count(".") > 1:
        return value
    try:
        num = float(digits)
    except ValueError:
        return value
    return -num if negative else num


def _annotation_info(annotation: Any) -> Tuple[Optional[Type[BaseModel]], bool, bool, Optional[tuple], bool]:
    """Returns (nested_model_for_list_items, is_list, is_number, literal_choices, is_optional)."""
    import typing

    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    is_optional = False
    if origin is typing.Union or origin is getattr(__import__("types"), "UnionType", None):
        non_none = [a for a in args if a is not type(None)]
        is_optional = len(non_none) != len(args)
        if len(non_none) == 1:
            annotation = non_none[0]
            origin = typing.get_origin(annotation)
            args = typing.get_args(annotation)
    if origin in (list, List):
        inner = args[0] if args else None
        nested = inner if isinstance(inner, type) and issubclass(inner, BaseModel) else None
        return nested, True, False, None, is_optional
    if origin is typing.Literal:
        return None, False, False, tuple(args), is_optional
    is_number = annotation in (int, float)
    return None, False, is_number, None, is_optional


def _coerce_to_model(raw_data: Any, model: Type[BaseModel]) -> dict:
    if not isinstance(raw_data, dict):
        return {}
    data = dict(raw_data)
    for fname, finfo in getattr(model, "model_fields", {}).items():
        if fname not in data:
            continue
        value = data[fname]
        nested, is_list, is_number, choices, is_optional = _annotation_info(finfo.annotation)
        has_default = not finfo.is_required()

        if is_list:
            if value is None:
                data[fname] = []
                continue
            if isinstance(value, dict):
                value = [value]
            if not isinstance(value, list):
                data[fname] = []
                continue
            if nested is not None:
                data[fname] = [_coerce_to_model(v, nested) for v in value if isinstance(v, dict)]
            continue

        if is_number:
            value = _coerce_number(value)
            if isinstance(value, str):
                value = None
        elif choices is not None and isinstance(value, str):
            match = next((c for c in choices if isinstance(c, str) and c.lower() == value.strip().lower()), None)
            value = match if match is not None else None
        elif isinstance(value, str) and value.strip().lower() in ("null", "none") and is_optional:
            value = None

        if value is None and not is_optional:
            if has_default:
                data.pop(fname, None)  # let the schema default apply
                continue
        data[fname] = value
    return data


def _coerce_common_schema_quirks(raw_data: dict, response_schema: Type[BaseModel]) -> dict:
    data = dict(raw_data or {})

    # Receipt line-item quirks from OpenAI-compat models (name aliases, missing raw/normalized names)
    if "items" in data and isinstance(data["items"], list):
        fixed_items = []
        for it in data["items"]:
            if not isinstance(it, dict):
                continue
            item = dict(it)
            if not item.get("raw_name") and item.get("name"):
                item["raw_name"] = str(item["name"])
            if not item.get("normalized_name"):
                item["normalized_name"] = str(item.get("raw_name") or item.get("name") or "Item")
            if item.get("raw_name") is None:
                item["raw_name"] = str(item["normalized_name"])
            if item.get("quantity") in (None, "", 0, "0"):
                item["quantity"] = 1.0
            if item.get("split_rule") not in ("SHARED_50_50", "MIKUSH_100", "TAMIR_100"):
                item["split_rule"] = "SHARED_50_50"
            fixed_items.append(item)
        data["items"] = fixed_items

    # Generic, schema-driven coercion: numeric strings, nulls on defaulted fields, Literal casing
    coerced = _coerce_to_model(data, response_schema)
    # Discounts are stored as positive amounts ("3.00-" on Israeli receipts parses as -3.0)
    for item in coerced.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("discount_amount"), (int, float)):
            item["discount_amount"] = abs(item["discount_amount"])
    return coerced


def _validate_schema_dict(raw_data: dict, response_schema: Type[BaseModel]) -> dict:
    cleaned = _coerce_common_schema_quirks(raw_data, response_schema)
    validated = response_schema.model_validate(cleaned)
    return validated.model_dump()


def _parse_retry_after(headers: Any) -> Optional[float]:
    if not headers:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


def _call_openai_compat_json(
    provider: str,
    endpoint_url: str,
    api_key: str,
    model_name: str,
    prompt: str,
    response_schema: Type[BaseModel],
    image_bytes: Optional[bytes] = None,
    image_mime_type: Optional[str] = None,
    temperature: float = 0.1,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: float = PER_CALL_TIMEOUT_SECONDS,
) -> dict:
    schema_json = json.dumps(response_schema.model_json_schema(), ensure_ascii=False)
    system_prompt = (
        "You must respond with ONLY a single valid JSON object matching this exact JSON Schema "
        "(no markdown fences, no commentary): "
        f"{schema_json}"
    )

    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        mime = image_mime_type or "image/jpeg"
        user_content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    else:
        user_content = prompt

    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(endpoint_url, headers=headers, json=payload)

    if resp.status_code >= 400:
        retry_after = _parse_retry_after(resp.headers)
        err_preview = (resp.text or "")[:240]
        raise _ProviderHTTPError(
            provider=provider,
            status_code=resp.status_code,
            message=f"{provider} HTTP {resp.status_code}: {err_preview}",
            retry_after=retry_after,
        )

    body = resp.json()
    choices = body.get("choices") or []
    if not choices:
        raise ValueError(f"{provider} returned empty choices")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    raw_dict = _extract_json_dict(str(content or ""))
    return _validate_schema_dict(raw_dict, response_schema)


_ECHO_WORD_RE = re.compile(r"[\w']+", re.UNICODE)


def _is_prompt_echo(transcript: str, prompt: str, min_words: int = 4) -> bool:
    """True when the transcript is a run of >= min_words consecutive words copied from the prompt."""
    t_words = [w.lower() for w in _ECHO_WORD_RE.findall(transcript or "")]
    p_words = [w.lower() for w in _ECHO_WORD_RE.findall(prompt or "")]
    if len(t_words) < min_words or not p_words:
        return False
    t_join = " " + " ".join(t_words) + " "
    p_join = " " + " ".join(p_words) + " "
    if t_join in p_join:
        return True
    # Mostly-echo: the longest run of prompt-order words covers most of the transcript
    best = 0
    for i in range(len(t_words)):
        for j in range(len(p_words)):
            k = 0
            while i + k < len(t_words) and j + k < len(p_words) and t_words[i + k] == p_words[j + k]:
                k += 1
            best = max(best, k)
    return best >= min_words and best >= 0.6 * len(t_words)


def _transcribe_audio_with_groq(
    api_key: str,
    audio_bytes: bytes,
    audio_mime_type: Optional[str] = None,
    timeout: float = PER_CALL_TIMEOUT_SECONDS,
) -> Tuple[str, str]:
    whisper_model = get_groq_whisper_model()
    mime = (audio_mime_type or "audio/webm").split(";")[0].strip().lower()
    ext = _AUDIO_EXT_BY_MIME.get(mime, "webm")
    filename = f"brain_dump.{ext}"

    form_data: Dict[str, str] = {"model": whisper_model, "response_format": "json"}
    whisper_prompt = get_groq_whisper_prompt()
    if whisper_prompt:
        form_data["prompt"] = whisper_prompt
    whisper_lang = get_groq_whisper_language()
    if whisper_lang:
        form_data["language"] = whisper_lang

    def _post(fields: Dict[str, str]):
        with httpx.Client(timeout=timeout) as client:
            return client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                data=fields,
                files={"file": (filename, audio_bytes, mime or "audio/webm")},
            )

    resp = _post(form_data)
    if resp.status_code in (400, 413, 422) and "prompt" in form_data:
        # A too-long/rejected vocabulary hint must never break voice input: retry once without it
        print(f"[!] Groq Whisper rejected request with prompt (HTTP {resp.status_code}); retrying without prompt.")
        form_data = {k: v for k, v in form_data.items() if k != "prompt"}
        resp = _post(form_data)

    if resp.status_code >= 400:
        retry_after = _parse_retry_after(resp.headers)
        raise _ProviderHTTPError(
            provider="groq_whisper",
            status_code=resp.status_code,
            message=f"groq_whisper HTTP {resp.status_code}: {(resp.text or '')[:200]}",
            retry_after=retry_after,
        )

    data = resp.json()
    transcript = (data.get("text") or "").strip()
    if not transcript:
        raise AINoSpeechDetectedError("Groq Whisper returned an empty transcript")
    if "prompt" in form_data and _is_prompt_echo(transcript, form_data["prompt"]):
        # Whisper hallucinates its prompt on silent/very short audio; never turn that into groceries
        raise AINoSpeechDetectedError("Groq Whisper echoed the vocabulary hint (likely silent audio)")
    return transcript, whisper_model


def _call_gemini_models(
    gemini_client_factory: Callable[[], Any],
    candidate_models: List[str],
    contents: Any,
    response_schema: Type[BaseModel],
    temperature: float,
    thinking_level: str,
    has_other_providers: bool,
    timeout_fn: Optional[Callable[[], Optional[float]]] = None,
) -> Optional[Tuple[dict, str]]:
    from google.genai import types

    def _build_config(timeout_seconds: float) -> Any:
        timeout_ms = max(1000, int(timeout_seconds * 1000))
        return types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=response_schema,
            temperature=temperature,
            thinking_config=types.ThinkingConfig(thinking_level=thinking_level),
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    client = None
    last_exc: Optional[Exception] = None
    for idx, model_name in enumerate(candidate_models):
        call_timeout = timeout_fn() if timeout_fn is not None else PER_CALL_TIMEOUT_SECONDS
        if call_timeout is None:
            break
        if client is None:
            client = gemini_client_factory()
        config = _build_config(call_timeout)
        has_more_gemini = idx < len(candidate_models) - 1
        cooldown_key = f"gemini:{model_name}"
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            if getattr(response, "parsed", None):
                parsed_obj = response.parsed
                data = parsed_obj.model_dump() if hasattr(parsed_obj, "model_dump") else dict(parsed_obj)
            else:
                data = _extract_json_dict(response.text)
            validated = _validate_schema_dict(data, response_schema)
            record_success(cooldown_key)
            return validated, model_name
        except Exception as exc:
            last_exc = exc
            if _is_auth_error(exc) and not has_other_providers:
                raise
            if _is_rate_limit_error(exc):
                record_rate_limit(cooldown_key)
            if has_more_gemini and (should_fallback_model(exc) or _is_malformed_ai_output(exc)):
                print(f"[!] Gemini '{model_name}' failed ({type(exc).__name__}); trying '{candidate_models[idx + 1]}'.")
                continue
            if has_other_providers and should_fallback_model(exc):
                raise
            if _is_rate_limit_error(exc) and not has_more_gemini and not has_other_providers:
                # Single transient retry with brief jitter if Gemini is the only provider
                time.sleep(1.2 + random.uniform(0.0, 0.8))
                retry_timeout = timeout_fn() if timeout_fn is not None else PER_CALL_TIMEOUT_SECONDS
                if retry_timeout is None:
                    raise
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=_build_config(retry_timeout),
                    )
                    if getattr(response, "parsed", None):
                        parsed_obj = response.parsed
                        data = parsed_obj.model_dump() if hasattr(parsed_obj, "model_dump") else dict(parsed_obj)
                    else:
                        data = _extract_json_dict(response.text)
                    validated = _validate_schema_dict(data, response_schema)
                    record_success(cooldown_key)
                    return validated, model_name
                except Exception as retry_exc:
                    last_exc = retry_exc
                    if _is_rate_limit_error(retry_exc):
                        record_rate_limit(cooldown_key)
                    raise retry_exc
            raise

    if last_exc is not None:
        raise last_exc
    return None


def generate_structured_multimodal(
    prompt: str,
    response_schema: Type[BaseModel],
    image_bytes: Optional[bytes] = None,
    image_mime_type: Optional[str] = None,
    audio_bytes: Optional[bytes] = None,
    audio_mime_type: Optional[str] = None,
    temperature: float = 0.1,
    gemini_client_factory: Optional[Callable[[], Any]] = None,
    default_gemini_client_factory: Optional[Callable[[], Any]] = None,
    gemini_models: Optional[List[str]] = None,
    gemini_thinking_level: str = "LOW",
    local_text_fallback_fn: Optional[Callable[[str], dict]] = None,
) -> Tuple[dict, str, str]:
    """
    Executes structured JSON extraction across configured providers:
    Gemini -> Mistral -> Groq -> OpenRouter (plus Groq Whisper for audio).
    Returns (validated_data_dict, provider_used, model_used).
    """
    order = get_provider_order()
    gemini_overridden = (
        gemini_client_factory is not None
        and default_gemini_client_factory is not None
        and gemini_client_factory is not default_gemini_client_factory
    )
    keys = {
        "gemini": _clean_api_key("GEMINI_API_KEY"),
        "mistral": _clean_api_key("MISTRAL_API_KEY"),
        "groq": _clean_api_key("GROQ_API_KEY"),
        "openrouter": _clean_api_key("OPENROUTER_API_KEY"),
    }

    configured_providers = [
        p for p in order
        if (keys.get(p) or (p == "gemini" and gemini_overridden))
    ]
    if not configured_providers:
        raise AIProviderNotConfiguredError(
            "No AI provider API key is configured. Set GEMINI_API_KEY, MISTRAL_API_KEY, "
            "GROQ_API_KEY, or OPENROUTER_API_KEY in .env or Render Environment."
        )

    # Determine modality-compatible candidates
    candidates: List[Tuple[str, str]] = []
    for p in configured_providers:
        if audio_bytes and p in ("mistral", "openrouter"):
            # Mistral / OpenRouter do not accept raw audio bytes directly; they can still
            # process transcripts produced by Groq Whisper below.
            continue
        if p == "gemini":
            g_models = [m for m in (gemini_models or ["gemini-3.8-flash", "gemini-3.5-flash-lite"]) if m]
            for gm in g_models:
                candidates.append(("gemini", gm))
        elif p == "mistral":
            m_model = get_mistral_vision_model() if image_bytes else get_mistral_text_model()
            candidates.append(("mistral", m_model))
        elif p == "groq":
            if audio_bytes:
                candidates.append(("groq_whisper", get_groq_whisper_model()))
            else:
                q_model = get_groq_vision_model() if image_bytes else get_groq_text_model()
                candidates.append(("groq", q_model))
        elif p == "openrouter":
            candidates.append(("openrouter", get_openrouter_model()))

    if not candidates:
        raise AIProviderNotConfiguredError(
            "No configured AI provider supports this input type. Configure GEMINI_API_KEY or GROQ_API_KEY for voice audio."
        )

    # Filter out cooled-down candidates unless EVERY candidate is in cooldown
    non_cooled = [c for c in candidates if not is_in_cooldown(f"{c[0]}:{c[1]}")]
    if non_cooled:
        active_candidates = non_cooled
    else:
        # Try the one whose cooldown expires earliest as best-effort
        active_candidates = sorted(
            candidates,
            key=lambda c: get_cooldown_remaining(f"{c[0]}:{c[1]}"),
        )[:1]

    # Group consecutive Gemini models so _call_gemini_models handles Gemini's waterfall cleanly
    gemini_active_models = [m for prov, m in active_candidates if prov == "gemini"]
    other_active_providers = [c for c in active_candidates if c[0] != "gemini"]
    has_non_gemini_fallback = bool(other_active_providers)

    providers_tried: List[str] = []
    last_exc: Optional[Exception] = None
    saw_rate_limit = False
    max_retry_after = 0
    whisper_transcript: Optional[str] = None
    whisper_model_used: Optional[str] = None
    deadline = time.monotonic() + get_total_budget_seconds()
    budget_exhausted = False

    def _call_timeout() -> Optional[float]:
        """Seconds the next HTTP call may take, or None if the cascade budget is spent."""
        nonlocal budget_exhausted
        remaining = deadline - time.monotonic()
        if remaining < MIN_CALL_BUDGET_SECONDS:
            budget_exhausted = True
            return None
        return min(PER_CALL_TIMEOUT_SECONDS, remaining)

    def _run_gemini() -> Optional[Tuple[dict, str, str]]:
        nonlocal last_exc, saw_rate_limit, budget_exhausted
        if not gemini_active_models or gemini_client_factory is None:
            return None
        if (deadline - time.monotonic()) < MIN_CALL_BUDGET_SECONDS:
            budget_exhausted = True
            return None
        from google.genai import types

        contents: List[Any] = []
        if audio_bytes:
            contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime_type or "audio/webm"))
        if image_bytes:
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type or "image/jpeg"))
        contents.append(prompt)

        providers_tried.append("gemini")
        try:
            gem_res = _call_gemini_models(
                gemini_client_factory=gemini_client_factory,
                candidate_models=gemini_active_models,
                contents=contents,
                response_schema=response_schema,
                temperature=temperature,
                thinking_level=gemini_thinking_level,
                has_other_providers=has_non_gemini_fallback,
                timeout_fn=_call_timeout,
            )
            if gem_res is None:
                return None
            data, model_used = gem_res
            return data, "gemini", model_used
        except Exception as exc:
            last_exc = exc
            if _is_rate_limit_error(exc):
                saw_rate_limit = True
            if not has_non_gemini_fallback:
                if budget_exhausted and not _is_auth_error(exc):
                    raise AIRateLimitError(
                        "AI scanner took too long across providers. Please tap Retry.",
                        providers_tried=providers_tried,
                        retry_after_seconds=10,
                    ) from exc
                if _is_rate_limit_error(exc):
                    raise AIRateLimitError(
                        "AI scanner is momentarily busy (rate limit reached). Please wait a few seconds and tap Retry.",
                        providers_tried=providers_tried,
                        retry_after_seconds=30,
                    ) from exc
                raise
            print(f"[!] Gemini provider exhausted ({type(exc).__name__}); failing over to backup provider.")
            return None

    def _run_openai_provider(prov: str, model_name: str, effective_prompt: str, img: Optional[bytes]) -> Optional[Tuple[dict, str, str]]:
        nonlocal last_exc, saw_rate_limit, max_retry_after
        cooldown_key = f"{prov}:{model_name}"
        call_timeout = _call_timeout()
        if call_timeout is None:
            return None
        providers_tried.append(prov)
        try:
            if prov == "mistral":
                data = _call_openai_compat_json(
                    provider="mistral",
                    endpoint_url="https://api.mistral.ai/v1/chat/completions",
                    api_key=keys["mistral"],
                    model_name=model_name,
                    prompt=effective_prompt,
                    response_schema=response_schema,
                    image_bytes=img,
                    image_mime_type=image_mime_type,
                    temperature=temperature,
                    timeout=call_timeout,
                )
            elif prov == "groq":
                data = _call_openai_compat_json(
                    provider="groq",
                    endpoint_url="https://api.groq.com/openai/v1/chat/completions",
                    api_key=keys["groq"],
                    model_name=model_name,
                    prompt=effective_prompt,
                    response_schema=response_schema,
                    image_bytes=img,
                    image_mime_type=image_mime_type,
                    temperature=temperature,
                    timeout=call_timeout,
                )
            elif prov == "openrouter":
                data = _call_openai_compat_json(
                    provider="openrouter",
                    endpoint_url="https://openrouter.ai/api/v1/chat/completions",
                    api_key=keys["openrouter"],
                    model_name=model_name,
                    prompt=effective_prompt,
                    response_schema=response_schema,
                    image_bytes=img,
                    image_mime_type=image_mime_type,
                    temperature=temperature,
                    timeout=call_timeout,
                    extra_headers={
                        "HTTP-Referer": (os.getenv("APP_BASE_URL") or "https://apartment-hub-2mke.onrender.com").strip().rstrip("/") or "https://apartment-hub-2mke.onrender.com",
                        "X-Title": "Shared Apartment Hub",
                    },
                )
            else:
                return None

            record_success(cooldown_key)
            return data, prov, model_name
        except Exception as exc:
            last_exc = exc
            if _is_rate_limit_error(exc):
                saw_rate_limit = True
                ra = getattr(exc, "retry_after", None)
                if ra:
                    max_retry_after = max(max_retry_after, int(ra))
                record_rate_limit(cooldown_key, retry_after=ra)
            print(f"[!] Provider '{prov}' ({model_name}) failed ({type(exc).__name__}); continuing failover.")
            return None

    gemini_attempted = False
    for prov, model_name in active_candidates:
        if prov == "gemini":
            if gemini_attempted:
                continue
            gemini_attempted = True
            res = _run_gemini()
            if res is not None:
                return res
        elif prov == "groq_whisper":
            whisper_timeout = _call_timeout()
            if whisper_timeout is None:
                break
            providers_tried.append("groq_whisper")
            cooldown_key = f"groq_whisper:{model_name}"
            try:
                whisper_transcript, whisper_model_used = _transcribe_audio_with_groq(
                    api_key=keys["groq"],
                    audio_bytes=audio_bytes or b"",
                    audio_mime_type=audio_mime_type,
                    timeout=whisper_timeout,
                )
                record_success(cooldown_key)
            except Exception as exc:
                last_exc = exc
                if _is_rate_limit_error(exc):
                    saw_rate_limit = True
                    record_rate_limit(cooldown_key, retry_after=getattr(exc, "retry_after", None))
                print(f"[!] Groq Whisper failed ({type(exc).__name__}).")
                continue

            # Now parse the transcript via text-capable providers (Groq -> Mistral -> OpenRouter)
            transcript_prompt = (
                f"{prompt}\n\n"
                f"Spoken voice recording transcript (preserve verbatim in `transcript`): {whisper_transcript}"
            )
            text_chain: List[Tuple[str, str]] = []
            for tp in order:
                if tp == "groq" and keys["groq"]:
                    text_chain.append(("groq", get_groq_text_model()))
                elif tp == "mistral" and keys["mistral"]:
                    text_chain.append(("mistral", get_mistral_text_model()))
                elif tp == "openrouter" and keys["openrouter"]:
                    text_chain.append(("openrouter", get_openrouter_model()))

            for tp, tm in text_chain:
                if is_in_cooldown(f"{tp}:{tm}"):
                    continue
                res = _run_openai_provider(tp, tm, transcript_prompt, image_bytes)
                if res is not None:
                    data, used_prov, used_mod = res
                    if not data.get("transcript"):
                        data["transcript"] = whisper_transcript
                    return data, used_prov, used_mod

            if local_text_fallback_fn is not None:
                local_data = local_text_fallback_fn(whisper_transcript)
                local_data["transcript"] = whisper_transcript
                return local_data, "groq", whisper_model_used or model_name
        else:
            res = _run_openai_provider(prov, model_name, prompt, image_bytes)
            if res is not None:
                return res
        if budget_exhausted:
            print("[!] AI failover budget exhausted; stopping cascade.")
            break

    if isinstance(last_exc, AINoSpeechDetectedError):
        raise last_exc

    if budget_exhausted and last_exc is None:
        raise AIRateLimitError(
            "AI scanner took too long across providers. Please tap Retry.",
            providers_tried=providers_tried,
            retry_after_seconds=10,
        )

    if saw_rate_limit or (last_exc is not None and should_fallback_model(last_exc)):
        wait_hint = max_retry_after or 20
        raise AIRateLimitError(
            "All configured AI providers are temporarily busy (rate limit / high demand). "
            f"Please tap Retry in ~{wait_hint}s, or paste receipt text directly.",
            providers_tried=providers_tried,
            retry_after_seconds=wait_hint,
        ) from last_exc

    if last_exc is not None:
        raise last_exc

    raise AIRateLimitError(
        "No AI provider could complete the request right now. Please try again shortly.",
        providers_tried=providers_tried,
        retry_after_seconds=30,
    )
