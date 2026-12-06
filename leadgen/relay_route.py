"""Model order & multi-gateway routing for Relay Fast (primary) and optional Kie.ai.

Defaults to Relay Fast (`RELAYFAST_API_KEY` / `LLM_API_KEY` at `https://relay.fast/v1`)
with a cross-family fallback ladder across all live Relay Fast text-chat models.
Kie.ai is disabled unless explicitly enabled via `LLM_PROVIDER=kie`. Billing/quota
errors (HTTP 401/402 or quota-exhausted 400/403/429) fail fast without wasting retries.
"""
from __future__ import annotations

from collections.abc import Mapping
import http.client
import json
import os
import ssl
import threading
import time
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlparse

KIE_DEFAULT_BASE_URL = "https://api.kie.ai"
KIE_PRIMARY = "gemini-3-8-flash-openai"
KIE_FALLBACKS = ("gemini-4-neon-openai",)
RELAYFAST_DEFAULT_BASE_URL = "https://relay.fast/v1"

PRIMARY = "claude-sonnet-5"
# Cross-family curated priority ladder across all live Relay Fast text-chat tiers;
# any additional live text-chat models discovered via /v1/models are appended automatically.
FALLBACKS = (
    # Tier 1: fast/strong workhorses spread across different upstream vendors
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "gemini-3.8-flash",
    "gpt-6.2-sol",
    "deepseek-v4.1-flash",
    "qwen3.8-flash",
    "grok-4.7",
    "glm-5.3-flash",
    # Tier 2: secondary models across every family
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-5.6-sol",
    "gpt-6-luna",
    "gpt-5.6-luna",
    "gpt-5.5",
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "grok-4.6",
    "grok-4.5",
    "qwen3.8-max",
    "qwen3.8-27b",
    "qwen3.7-plus",
    "qwen4-max",
    "glm-5.4",
    "glm-5.3",
    "glm-5.3-prime",
    "glm-5.2",
    "minimax-m3.1-flash",
    "mimo-v2.6-pro",
    "hy4-flash",
    "kimi-k3.1-pro",
    "kimi-k3",
    # Tier 3: heavier frontier fallbacks
    "gpt-6.2-astra",
    "gpt-6-astra",
    "gpt-6.1-terra",
    "gpt-5.6-terra",
    "gemini-4-neon",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
)

_NON_CHAT_MODEL_MARKERS = (
    "image",
    "video",
    "voice",
    "audio",
    "tts",
    "whisper",
    "transcrib",
    "embed",
    "rerank",
    "moderation",
    "seedance",
    "veo-",
    "veo2",
    "veo3",
    "vidu",
    "wan-",
    "wan2",
    "kling",
    "chirp",
    "nano-banana",
    "imagine",
    "minimax-h",
    "omni-",
    "-omni",
    "-vision-exp",
    "abliterated",
    "claude-fable",
    "flux",
    "dall-e",
    "midjourney",
    "sora",
    "suno",
    "udio-",
    "luma",
    "runway",
    "pika",
    "hailuo",
    "realtime",
)

_QUOTA_OR_BILLING_MARKERS = (
    "insufficient_user_quota",
    "insufficient_quota",
    "insufficient_balance",
    "credit wallet quota",
    "quota insufficient",
    "credits insufficient",
    "insufficient credits",
    "exceeded your current quota",
    "quota exceeded",
    "invalid_api_key",
    "incorrect api key",
    "api key not valid",
    "balance isn't enough",
    "balance isn’t enough",
    "balance is not enough",
    "please top up",
    "negative balance",
    "account balance",
    "out of credits",
    "payment required",
)

_down: set[str] = set()
_strikes: dict[str, int] = {}
_catalog: set[str] | None = None
_loaded = False
_lock = threading.RLock()


def kie_api_key() -> str:
    return (os.getenv("KIE_API_KEY") or os.getenv("KIE_AI_API") or "").strip()


def is_kie_configured() -> bool:
    provider = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    return provider in {"kie", "kie.ai"}


def is_text_chat_model(model_id: str) -> bool:
    """Return True when a Relay Fast catalog model ID is a text-chat completion model."""
    m = (model_id or "").strip().lower()
    if not m:
        return False
    return not any(marker in m for marker in _NON_CHAT_MODEL_MARKERS)


def _kie_root_origin(raw_base: str) -> str:
    cleaned = (raw_base or "").strip().rstrip("/")
    if not cleaned:
        return KIE_DEFAULT_BASE_URL
    parsed = urlparse(cleaned if "://" in cleaned else f"https://{cleaned}")
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return KIE_DEFAULT_BASE_URL


def preferred() -> str:
    # Deliberately does NOT read LLM_MODEL: that var belongs to the bot
    # (kimi-k3). Lead-gen scripts get their own override.
    if is_kie_configured():
        return (
            os.getenv("KIE_LLM_MODEL")
            or os.getenv("LEADGEN_LLM_MODEL")
            or KIE_PRIMARY
        ).strip() or KIE_PRIMARY
    return (os.getenv("LEADGEN_LLM_MODEL") or PRIMARY).strip() or PRIMARY


def reset(catalog: set[str] | None = None, *, loaded: bool = True) -> None:
    """Test hook. Production loads the live catalog on the first chain()."""
    global _catalog, _loaded
    with _lock:
        _down.clear()
        _strikes.clear()
        _catalog = catalog
        _loaded = loaded


def _model_missing(body: str) -> bool:
    text = (body or "").lower()
    if "model" not in text:
        return False
    return any(word in text for word in (
        "not found", "no such", "does not exist", "unknown", "not available",
    ))


def _model_unsupported(body: str) -> bool:
    text = (body or "").lower()
    return any(
        marker in text
        for marker in ("unsupported", "not supported", "disabled", "deprecated", "invalid model")
    )


def is_billing_or_quota_error(status: int, body: str = "") -> bool:
    if status in {401, 402}:
        return True
    if status in {400, 403, 429}:
        low = (body or "").lower()
        if any(marker in low for marker in _QUOTA_OR_BILLING_MARKERS):
            return True
        if "credits" in low and "insufficient" in low:
            return True
    return False


def note_failure(model: str, status: int, body: str = "") -> bool:
    """Remember a failed call. True means the caller should try the next model.

    Auth and billing errors stop the ladder: another model cannot fix them.
    A missing/unsupported model is retired immediately. A timeout or a 5xx
    gets one more chance on the next batch before it is retired.
    """
    if is_billing_or_quota_error(status, body):
        return False
    permanent = (
        status in {403, 404}
        or _model_missing(body)
        or (status in {400, 422} and _model_unsupported(body))
    )
    transient = status in {0, 408, 409, 429, 500, 502, 503, 504, 520, 522, 524, 529}
    if status in {400, 422} and not permanent:
        return False
    if not permanent and not transient:
        return False
    with _lock:
        if permanent:
            _down.add(model)
        else:
            _strikes[model] = _strikes.get(model, 0) + 1
            if _strikes[model] >= 2:
                _down.add(model)
    return True


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


class GatewayResponseError(RuntimeError):
    """Structured gateway/API error returned inside an HTTP-200 JSON envelope."""

    def __init__(self, status_code: int, body: str = "", *, model: str = "") -> None:
        self.status_code = int(status_code)
        self.body = str(body or "")
        self.model = str(model or "")
        prefix = f"{self.model} " if self.model else ""
        super().__init__(f"{prefix}{self.status_code}: {self.body[:200]}")


def extract_gateway_error(payload: Any) -> tuple[int, str] | None:
    """Extract (status_code, message) from HTTP-200 error envelopes (Kie or OpenAI style)."""
    if not isinstance(payload, Mapping) or payload.get("choices"):
        return None
    raw_code = payload.get("code")
    if isinstance(raw_code, int) and raw_code >= 400:
        return int(raw_code), str(payload.get("msg") or payload.get("message") or "")
    err = payload.get("error")
    if isinstance(err, Mapping):
        msg = str(err.get("message") or err.get("msg") or err.get("type") or "")
        err_blob = " ".join(
            str(part).strip()
            for part in (err.get("message"), err.get("msg"), err.get("type"), err.get("code"))
            if part is not None and str(part).strip()
        )
        cand_code = err.get("code") if err.get("code") is not None else err.get("status")
        parsed_code = 0
        if isinstance(cand_code, int):
            parsed_code = cand_code
        elif isinstance(cand_code, str) and cand_code.strip().isdigit():
            parsed_code = int(cand_code.strip())
        if parsed_code < 400:
            low_blob = err_blob.lower()
            if any(k in low_blob for k in ("invalid_api_key", "incorrect api key", "api key not valid")):
                parsed_code = 401
            elif is_billing_or_quota_error(403, err_blob):
                parsed_code = 402
            else:
                parsed_code = 400
        return parsed_code, err_blob or msg
    if isinstance(err, str) and err.strip():
        msg = err.strip()
        return (402 if is_billing_or_quota_error(403, msg) else 400), msg
    return None


def is_billing_exception(exc: BaseException) -> bool:
    """Return True when an exception represents an account-wide auth/billing/quota error."""
    if isinstance(exc, GatewayResponseError):
        return is_billing_or_quota_error(exc.status_code, exc.body)
    if isinstance(exc, urllib.error.HTTPError):
        body = getattr(exc, "_cached_body", None)
        if body is None:
            try:
                body = exc.read().decode("utf-8", "replace")[:400]
                setattr(exc, "_cached_body", body)
            except Exception:
                body = str(exc)
        return is_billing_or_quota_error(exc.code, str(body or ""))
    resp = getattr(exc, "response", None)
    if resp is not None:
        status = int(getattr(resp, "status_code", 0) or 0)
        body = str(getattr(resp, "text", "") or "")[:400]
        if status and is_billing_or_quota_error(status, body):
            return True
    return False


def extract_completion_text(payload: Any, *, model: str = "") -> str:
    """Extract assistant content from OpenAI/Kie payloads; raise GatewayResponseError on JSON error envelopes."""
    gw_err = extract_gateway_error(payload)
    if gw_err is not None:
        raise GatewayResponseError(gw_err[0], gw_err[1], model=model)
    if not isinstance(payload, Mapping):
        return ""
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], Mapping):
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content") if isinstance(msg, Mapping) else ""
    return content if isinstance(content, str) else str(content or "")


def _kie_mode_for_base(base: str | None) -> bool:
    eff = (base or "").strip().lower()
    if "api.kie.ai" in eff:
        return True
    if "relay.fast" in eff:
        return False
    return is_kie_configured()


def endpoint() -> tuple[str, str]:
    if is_kie_configured():
        key = kie_api_key() or (
            os.getenv("LLM_API_KEY") or os.getenv("RELAYFAST_API_KEY") or ""
        ).strip()
        raw_root = (os.getenv("KIE_API_URL") or os.getenv("KIE_BASE_URL") or "").strip()
        if not raw_root:
            llm_base = (os.getenv("LLM_BASE_URL") or "").strip()
            if "api.kie.ai" in llm_base.lower():
                raw_root = llm_base
        root = _kie_root_origin(raw_root or KIE_DEFAULT_BASE_URL)
        slug = (
            os.getenv("KIE_LLM_MODEL")
            or os.getenv("LEADGEN_LLM_MODEL")
            or KIE_PRIMARY
        ).strip() or KIE_PRIMARY
        return key, f"{root}/{slug}/v1"
    key = (os.getenv("RELAYFAST_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
    raw_base = (os.getenv("LLM_BASE_URL") or "").strip()
    if not raw_base or "api.kie.ai" in raw_base.lower():
        base = RELAYFAST_DEFAULT_BASE_URL
    else:
        base = raw_base.rstrip("/")
    return key, base


def has_llm_api_key() -> bool:
    return bool(endpoint()[0])


def resolve_model(model: str = "", base: str | None = None) -> str:
    eff_base = (base or endpoint()[1]).rstrip("/")
    clean = (model or "").strip()
    if _kie_mode_for_base(eff_base):
        if not clean or clean in {PRIMARY, "claude-haiku-5-5"} or not (
            clean.endswith("-openai") or clean.startswith("gpt-")
        ):
            return (
                os.getenv("KIE_LLM_MODEL")
                or os.getenv("LEADGEN_LLM_MODEL")
                or KIE_PRIMARY
            ).strip() or KIE_PRIMARY
        return clean
    return clean or preferred()


def completions_url(model: str, base: str | None = None) -> str:
    eff_base = (base or endpoint()[1]).rstrip("/")
    if _kie_mode_for_base(eff_base):
        origin = _kie_root_origin(eff_base)
        slug = (model or KIE_PRIMARY).strip() or KIE_PRIMARY
        return f"{origin}/{slug}/v1/chat/completions"
    return f"{eff_base}/chat/completions"


def chat_with_model(
    messages: list[dict],
    *,
    max_tokens: int = 400,
    temperature: float = 0.4,
    timeout: int = 45,
    preferred_model: str | None = None,
    deadline_cap: float | None = None,
) -> tuple[str, str]:
    """One completion returning `(content, model_used)` across the model ladder."""
    key, base = endpoint()
    if not key:
        raise RuntimeError("LLM API key (RELAYFAST_API_KEY / LLM_API_KEY) not set")
    ctx = _ssl_context()
    last = "LLM failed"
    total_cap = (
        max(float(timeout), 90.0)
        if deadline_cap is None
        else max(float(timeout), float(deadline_cap))
    )
    deadline = time.monotonic() + total_cap
    kie_mode = _kie_mode_for_base(base)
    for idx, model in enumerate(chain(preferred_model)):
        rem = deadline - time.monotonic()
        if idx > 0 and rem <= 1.5:
            break
        req_timeout = max(3.0, min(float(timeout), rem))
        req_model = resolve_model(model, base) if kie_mode else model
        url = completions_url(req_model, base)
        body = json.dumps({
            "model": req_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }, ensure_ascii=False).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "SoftUGC-Leadgen/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=req_timeout) as resp:
                payload = json.loads(resp.read().decode())
            content = extract_completion_text(payload, model=req_model)
            if not (isinstance(content, str) and content.strip()):
                last = f"{req_model} empty content"
                if note_failure(model, 0, ""):
                    continue
                raise RuntimeError(last)
            return content, req_model
        except GatewayResponseError as exc:
            last = f"{req_model} {exc.status_code}"
            if note_failure(model, exc.status_code, exc.body):
                continue
            raise
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            setattr(exc, "_cached_body", detail)
            last = f"{req_model} {exc.code}"
            if note_failure(model, exc.code, detail):
                continue
            raise
        except (OSError, http.client.HTTPException, TimeoutError, ValueError, json.JSONDecodeError, KeyError, IndexError) as exc:
            last = f"{req_model} {exc.__class__.__name__}"
            if note_failure(model, 0, ""):
                continue
            raise
    raise RuntimeError(last)


def chat(messages: list[dict], *, max_tokens: int = 400, temperature: float = 0.4,
         timeout: int = 45) -> str:
    """One completion. Walks the model ladder when the current model is down."""
    content, _model = chat_with_model(
        messages,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout,
    )
    return content


def probe_llm_health(timeout: int = 12, *, max_models: int = 8) -> tuple[bool, str]:
    """Verify live LLM credentials, wallet quota & model availability across fallback chain."""
    key, base = endpoint()
    if not key:
        return False, "missing_llm_api_key"
    models = chain()[:max(1, int(max_models))]
    if not models:
        models = [KIE_PRIMARY if is_kie_configured() else PRIMARY]
    deadline = time.monotonic() + max(20.0, float(timeout) * 2.5)
    ctx = _ssl_context()
    kie_mode = _kie_mode_for_base(base)
    last = "no_models_tried"
    for cand_model in models:
        rem = deadline - time.monotonic()
        if rem <= 1.0:
            break
        req_timeout = max(2.0, min(float(timeout), rem))
        req_model = resolve_model(cand_model, base) if kie_mode else cand_model
        url = completions_url(req_model, base)
        body = json.dumps({
            "model": req_model,
            "messages": [{"role": "user", "content": "ok"}],
            "max_tokens": 4,
            "temperature": 0,
            "stream": False,
        }, ensure_ascii=False).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "SoftUGC-Leadgen/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=req_timeout) as resp:
                payload = json.loads(resp.read().decode())
            gw_err = extract_gateway_error(payload)
            if gw_err is not None:
                code, msg = gw_err
                if is_billing_or_quota_error(code, msg):
                    return False, f"llm_quota_or_auth:{code}:{msg[:140]}"
                last = f"{req_model}:{code}:{msg[:80]}"
                note_failure(cand_model, code, msg)
                continue
            content = extract_completion_text(payload, model=req_model).strip()
            if content:
                return True, f"ok:{req_model}"
            last = f"{req_model}:empty_content"
            note_failure(cand_model, 0, "")
            continue
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            if is_billing_or_quota_error(exc.code, detail):
                return False, f"llm_quota_or_auth:{exc.code}:{detail[:140]}"
            last = f"{req_model}:http_{exc.code}"
            note_failure(cand_model, exc.code, detail)
            continue
        except (OSError, http.client.HTTPException, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError) as exc:
            last = f"{req_model}:{type(exc).__name__}"
            note_failure(cand_model, 0, "")
            continue
    return False, f"llm_all_models_failed:{last[:140]}"


def _ensure_catalog() -> set[str] | None:
    global _catalog, _loaded
    with _lock:
        if _loaded:
            return _catalog
    key, base = endpoint()
    if not key:
        return None
    try:
        req = urllib.request.Request(
            base + "/models",
            headers={
                "Authorization": f"Bearer {key}",
                "User-Agent": "SoftUGC-Leadgen/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=15, context=_ssl_context()) as resp:
            payload = json.loads(resp.read().decode())
        if not isinstance(payload, Mapping):
            parsed = None
        else:
            ids = {
                str(item.get("id") or "")
                for item in (payload.get("data") or [])
                if isinstance(item, dict)
            }
            parsed = {item for item in ids if item} or None
    except (OSError, http.client.HTTPException, ValueError, TypeError, json.JSONDecodeError):
        parsed = None
    with _lock:
        if parsed:
            _catalog = parsed
            _loaded = True
            return _catalog
        return _catalog


def chain(preferred_model: str | None = None) -> list[str]:
    pref_clean = (preferred_model or "").strip()
    if is_kie_configured():
        kie_pref = (
            pref_clean
            or os.getenv("KIE_LLM_MODEL")
            or os.getenv("LEADGEN_LLM_MODEL")
            or KIE_PRIMARY
        ).strip() or KIE_PRIMARY
        with _lock:
            names: list[str] = []
            for name in (kie_pref, *KIE_FALLBACKS):
                if name and name not in names and name not in _down:
                    names.append(name)
            return names
    live = _ensure_catalog()
    with _lock:
        names = []
        for name in (pref_clean, preferred(), *FALLBACKS):
            if name and name not in names and name not in _down:
                names.append(name)
        if not live:
            return names
        listed = [name for name in names if name in live]
        extra_live = sorted(
            name
            for name in live
            if name not in listed and name not in _down and is_text_chat_model(name)
        )
        combined = listed + extra_live
        return combined or names
