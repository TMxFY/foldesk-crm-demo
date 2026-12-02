"""Model order & multi-gateway routing for Relay Fast and Kie.ai.

Supports Kie.ai OpenAI-compatible endpoints (`KIE_API_KEY` / `KIE_AI_API`) with
`gemini-3-8-flash-openai` primary and `gemini-4-neon-openai` fallback, as well as
legacy Relay Fast (`RELAYFAST_API_KEY` / `LLM_API_KEY`). Billing/quota errors
(HTTP 401/402 or 403 quota exhausted) fail fast without wasting retries.
"""
from __future__ import annotations

import json
import os
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse

KIE_DEFAULT_BASE_URL = "https://api.kie.ai"
KIE_PRIMARY = "gemini-3-8-flash-openai"
KIE_FALLBACKS = ("gemini-4-neon-openai",)

PRIMARY = "claude-sonnet-5"
# claude-haiku-5-5 is the in-family backup; grok and the flash models cover a
# full Claude outage on the gateway. kimi-k3 is deliberately not in the ladder.
FALLBACKS = (
    "claude-haiku-5-5",
    "grok-4.7",
    "grok-4.6",
    "grok-4.5",
    "gemini-3.8-flash",
    "deepseek-v4-flash",
    "glm-5.3-flash",
)

_QUOTA_OR_BILLING_MARKERS = (
    "insufficient_user_quota",
    "insufficient_quota",
    "insufficient_balance",
    "credit wallet quota",
    "quota insufficient",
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
    if provider == "relayfast":
        return False
    if kie_api_key():
        return True
    raw_base = (os.getenv("LLM_BASE_URL") or "").strip().lower()
    return "api.kie.ai" in raw_base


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


def is_billing_or_quota_error(status: int, body: str = "") -> bool:
    if status in {401, 402}:
        return True
    if status == 403:
        low = (body or "").lower()
        if any(marker in low for marker in _QUOTA_OR_BILLING_MARKERS):
            return True
        if "credits" in low and "insufficient" in low:
            return True
    return False


def note_failure(model: str, status: int, body: str = "") -> bool:
    """Remember a failed call. True means the caller should try the next model.

    Auth and billing errors stop the ladder: another model cannot fix them.
    A missing model is retired immediately. A timeout or a 5xx gets one more
    chance on the next batch before it is retired.
    """
    if is_billing_or_quota_error(status, body):
        return False
    permanent = status in {403, 404} or _model_missing(body)
    transient = status in {0, 408, 409, 429, 500, 502, 503, 529}
    if status in {400, 422} and not _model_missing(body):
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


def extract_completion_text(payload: Any, *, model: str = "") -> str:
    """Extract assistant content from OpenAI/Kie payloads; raise GatewayResponseError on JSON error envelopes."""
    if isinstance(payload, dict) and not payload.get("choices") and isinstance(payload.get("code"), int):
        err_code = int(payload["code"])
        err_msg = str(payload.get("msg") or payload.get("message") or "")
        if err_code >= 400:
            raise GatewayResponseError(err_code, err_msg, model=model)
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content") if isinstance(msg, dict) else ""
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
    base = (os.getenv("LLM_BASE_URL") or "https://relay.fast/v1").rstrip("/")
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


def chat(messages: list[dict], *, max_tokens: int = 400, temperature: float = 0.4,
         timeout: int = 45) -> str:
    """One completion. Walks the model ladder when the current model is down."""
    key, base = endpoint()
    if not key:
        raise RuntimeError("LLM API key (KIE_API_KEY / KIE_AI_API / RELAYFAST_API_KEY) not set")
    ctx = _ssl_context()
    last = "LLM failed"
    for model in chain():
        req_model = resolve_model(model, base) if _kie_mode_for_base(base) else model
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
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode())
            content = extract_completion_text(payload, model=req_model)
            if not (isinstance(content, str) and content.strip()):
                last = f"{req_model} empty content"
                if note_failure(model, 0, ""):
                    continue
                raise RuntimeError(last)
            return content
        except GatewayResponseError as exc:
            last = f"{req_model} {exc.status_code}"
            if note_failure(model, exc.status_code, exc.body):
                continue
            raise
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            last = f"{req_model} {exc.code}"
            if note_failure(model, exc.code, detail):
                continue
            raise
        except (OSError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as exc:
            last = f"{req_model} {exc.__class__.__name__}"
            if note_failure(model, 0, ""):
                continue
            raise
    raise RuntimeError(last)


def probe_llm_health(timeout: int = 12) -> tuple[bool, str]:
    """Verify live LLM credentials & wallet quota before paid discovery/enrichment."""
    key, base = endpoint()
    if not key:
        return False, "missing_llm_api_key"
    models = chain()
    raw_first = models[0] if models else (KIE_PRIMARY if is_kie_configured() else PRIMARY)
    model = resolve_model(raw_first, base) if _kie_mode_for_base(base) else raw_first
    url = completions_url(model, base)
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ok"}],
        "max_tokens": 4,
        "temperature": 0,
        "stream": False,
    }, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
        if isinstance(payload, dict) and payload.get("choices"):
            return True, f"ok:{model}"
        if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] >= 400:
            code = int(payload["code"])
            msg = str(payload.get("msg") or payload.get("message") or "")
            if is_billing_or_quota_error(code, msg):
                return False, f"llm_quota_or_auth:{code}:{msg[:140]}"
            return True, f"probe_transient:{code}:{msg[:120]}"
        return True, f"ok:{model}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        if is_billing_or_quota_error(exc.code, detail):
            return False, f"llm_quota_or_auth:{exc.code}:{detail[:140]}"
        return True, f"probe_transient:{exc.code}"
    except (OSError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError) as exc:
        return True, f"probe_transient:{type(exc).__name__}"


def _ensure_catalog() -> set[str] | None:
    global _catalog, _loaded
    with _lock:
        if _loaded:
            return _catalog
        _loaded = True
    key, base = endpoint()
    if not key:
        with _lock:
            _catalog = None
        return None
    try:
        req = urllib.request.Request(
            base + "/models",
            headers={"Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=15, context=_ssl_context()) as resp:
            payload = json.loads(resp.read().decode())
        ids = {
            str(item.get("id") or "")
            for item in (payload.get("data") or [])
            if isinstance(item, dict)
        }
        parsed = {item for item in ids if item} or None
    except (OSError, ValueError, json.JSONDecodeError):
        parsed = None
    with _lock:
        _catalog = parsed
        return _catalog


def chain() -> list[str]:
    if is_kie_configured():
        kie_pref = (
            os.getenv("KIE_LLM_MODEL")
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
        for name in (preferred(), *FALLBACKS):
            if name and name not in names and name not in _down:
                names.append(name)
        if not live:
            return names
        listed = [name for name in names if name in live]
        return listed or names
