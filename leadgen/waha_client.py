#!/usr/bin/env python3
"""Self-hosted WAHA Core ($0) client for WhatsApp phone existence verification.

Calls local WAHA Core (`GET /api/contacts/check-exists`) with E.164 normalization,
in-memory batch deduplication, and strict fail-open semantics (`checked=False`,
`exists=None`) whenever `WAHA_BASE_URL` is unset or unreachable. Never fabricates
positive WhatsApp verification results.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

import requests

logger = logging.getLogger(__name__)

__all__ = [
    "batch_check_whatsapp_exists",
    "check_whatsapp_exists",
    "inspect_whatsapp_contact_waha",
    "is_us_phone",
    "normalize_phone_e164",
]

_ISO_DATE_RE = re.compile(r"^\d{4}[-/]\d{2}[-/]\d{2}(?:[T\s].*)?$")
_WA_URL_DIGITS_RE = re.compile(
    r"(?:wa\.me/|api\.whatsapp\.com/send\?[^#\s]*?phone=)(\+?\d{7,15})",
    re.I,
)
_EXISTS_KEYS = ("numberExists", "exists", "isRegistered", "is_on_whatsapp", "found")
_JID_KEYS = ("chatId", "jid", "wa_jid", "id")
_MAX_CONSECUTIVE_CONN_ERRORS = 3


def normalize_phone_e164(phone: Any) -> str:
    """Normalize a raw phone number or wa.me URL to E.164 ('+<7..15 digits>'), else ''."""
    text = str(phone or "").strip()
    if not text or _ISO_DATE_RE.fullmatch(text):
        return ""
    wa_match = _WA_URL_DIGITS_RE.search(text)
    if wa_match:
        digits = re.sub(r"\D", "", wa_match.group(1))
        if 7 <= len(digits) <= 15 and len(set(digits)) > 1:
            return f"+{digits}"
        return ""

    if text.startswith("00"):
        digits = re.sub(r"\D", "", text[2:])
    else:
        digits = re.sub(r"\D", "", text)
    if not digits or len(set(digits)) == 1:
        return ""
    if 7 <= len(digits) <= 15:
        return f"+{digits}"
    return ""


def is_us_phone(phone: Any) -> bool:
    """Return True if the normalized E.164 phone belongs to NANP (+1, US/Canada)."""
    e164 = normalize_phone_e164(phone)
    return bool(e164.startswith("+1"))


def _fail_open(phone: str, error: str) -> dict[str, Any]:
    return {
        "phone": phone,
        "exists": None,
        "jid": "",
        "checked": False,
        "error": error,
    }


def _invoke_http_get(
    http_get_fn: Callable[..., Any],
    url: str,
    *,
    params: dict[str, str],
    headers: dict[str, str],
    timeout: float,
) -> Any:
    """Call http_get_fn cleanly whether it accepts requests-style kwargs or a single URL."""
    try:
        sig = inspect.signature(http_get_fn)
        p_map = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in p_map.values())
        if has_var_kw:
            return http_get_fn(url, params=params, headers=headers, timeout=timeout)
        call_kwargs: dict[str, Any] = {}
        target_url = url
        if "params" in p_map:
            call_kwargs["params"] = params
        else:
            target_url = f"{url}?{urlencode(params)}"
        if "headers" in p_map:
            call_kwargs["headers"] = headers
        if "timeout" in p_map:
            call_kwargs["timeout"] = timeout
        return http_get_fn(target_url, **call_kwargs)
    except (TypeError, ValueError):
        return http_get_fn(url, params=params, headers=headers, timeout=timeout)


def _coerce_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no"}:
            return False
    return None


def _parse_waha_payload(e164: str, resp: Any) -> dict[str, Any]:
    """Parse WAHA `/api/contacts/check-exists` response into canonical result dict."""
    payload: Any = None
    if isinstance(resp, Mapping):
        payload = resp
    else:
        status_code = getattr(resp, "status_code", 200)
        try:
            status_int = int(status_code)
        except (TypeError, ValueError):
            status_int = 200
        if status_int >= 400:
            return _fail_open(e164, f"http_{status_int}")

        json_fn = getattr(resp, "json", None)
        if callable(json_fn):
            try:
                payload = json_fn()
            except Exception:
                payload = None
        if payload is None:
            raw_text = getattr(resp, "text", None)
            if isinstance(raw_text, str) and raw_text.strip():
                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError:
                    return _fail_open(e164, "invalid_json")

    if not isinstance(payload, Mapping):
        return _fail_open(e164, "invalid_json")

    container: Mapping[str, Any] = payload
    nested = payload.get("data")
    if isinstance(nested, Mapping) and not any(k in payload for k in _EXISTS_KEYS):
        container = nested

    exists_val: bool | None = None
    for key in _EXISTS_KEYS:
        if key in container and container[key] is not None:
            parsed_bool = _coerce_bool(container[key])
            if parsed_bool is not None:
                exists_val = parsed_bool
                break

    if exists_val is None:
        return _fail_open(e164, "missing_exists_field")

    jid = ""
    if exists_val:
        for jkey in _JID_KEYS:
            raw_jid = container.get(jkey)
            if isinstance(raw_jid, str) and raw_jid.strip():
                jid = raw_jid.strip()
                break
        if not jid:
            jid = f"{e164.lstrip('+')}@c.us"

    return {
        "phone": e164,
        "exists": exists_val,
        "jid": jid,
        "checked": True,
        "error": "",
    }


def check_whatsapp_exists(
    phone: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    session: str = "default",
    http_get_fn: Callable[..., Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Check whether a single phone exists on WhatsApp via self-hosted WAHA Core.

    Returns `{"phone": e164, "exists": bool | None, "jid": str, "checked": bool, "error": str}`.
    Fails open (`checked=False`, `exists=None`) when `WAHA_BASE_URL` is unset or unreachable.
    """
    e164 = normalize_phone_e164(phone)
    if not e164:
        return _fail_open("", "invalid_phone")

    resolved_base = (
        str(base_url).strip()
        if base_url is not None
        else str(os.getenv("WAHA_BASE_URL") or "").strip()
    ).rstrip("/")
    if not resolved_base:
        return _fail_open(e164, "waha_base_url_unset")

    resolved_key = (
        str(api_key).strip()
        if api_key is not None
        else str(os.getenv("WAHA_API_KEY") or "").strip()
    )
    resolved_session = (
        str(session or "").strip()
        or str(os.getenv("WAHA_SESSION") or "").strip()
        or "default"
    )

    url = f"{resolved_base}/api/contacts/check-exists"
    params = {
        "phone": e164.lstrip("+"),
        "session": resolved_session,
    }
    headers: dict[str, str] = {"Accept": "application/json"}
    if resolved_key:
        headers["X-Api-Key"] = resolved_key

    getter = requests.get if http_get_fn is None else http_get_fn
    eff_timeout = max(0.5, float(timeout or 5.0))
    try:
        resp = _invoke_http_get(
            getter,
            url,
            params=params,
            headers=headers,
            timeout=eff_timeout,
        )
    except Exception as exc:
        logger.debug("WAHA check-exists failed for %s: %s", e164, exc)
        return _fail_open(e164, f"request_error:{type(exc).__name__}")

    return _parse_waha_payload(e164, resp)


def batch_check_whatsapp_exists(
    phones: list[str],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    session: str = "default",
    http_get_fn: Callable[..., Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, dict[str, Any]]:
    """Verify a batch of phones via WAHA Core with E.164 normalization and in-memory dedup.

    Returns a mapping `{e164_phone: check_result}` containing each valid unique E.164 phone.
    Gracefully fails open (`checked=False`) when `WAHA_BASE_URL` is unset or unreachable.
    """
    unique_phones: list[str] = []
    seen: set[str] = set()
    for raw in phones or []:
        e164 = normalize_phone_e164(raw)
        if e164 and e164 not in seen:
            seen.add(e164)
            unique_phones.append(e164)

    if not unique_phones:
        return {}

    resolved_base = (
        str(base_url).strip()
        if base_url is not None
        else str(os.getenv("WAHA_BASE_URL") or "").strip()
    ).rstrip("/")
    if not resolved_base:
        return {e164: _fail_open(e164, "waha_base_url_unset") for e164 in unique_phones}

    results: dict[str, dict[str, Any]] = {}
    consecutive_conn_errors = 0
    for e164 in unique_phones:
        if consecutive_conn_errors >= _MAX_CONSECUTIVE_CONN_ERRORS:
            results[e164] = _fail_open(e164, "waha_unreachable")
            continue
        item = check_whatsapp_exists(
            e164,
            base_url=resolved_base,
            api_key=api_key,
            session=session,
            http_get_fn=http_get_fn,
            timeout=timeout,
        )
        results[e164] = item
        if not item["checked"] and str(item.get("error") or "").startswith("request_error:"):
            consecutive_conn_errors += 1
        else:
            consecutive_conn_errors = 0
    return results


def _parse_waha_json_response(resp: Any) -> Mapping[str, Any] | None:
    if isinstance(resp, Mapping):
        return resp
    status_code = getattr(resp, "status_code", 200)
    try:
        status_int = int(status_code)
    except (TypeError, ValueError):
        status_int = 200
    if status_int >= 400:
        return None
    payload: Any = None
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        try:
            payload = json_fn()
        except Exception:
            payload = None
    if payload is None:
        raw_text = getattr(resp, "text", None)
        if isinstance(raw_text, str) and raw_text.strip():
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError:
                return None
    return payload if isinstance(payload, Mapping) else None


def inspect_whatsapp_contact_waha(
    phone: str,
    *,
    base_url: str | None = None,
    session: str | None = None,
    api_key: str | None = None,
    http_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Inspect WA registration, business status, avatar, and bio via WAHA Core without presence polling."""
    e164 = normalize_phone_e164(phone)
    resolved_session = (
        str(session or "").strip()
        or str(os.getenv("WAHA_SESSION") or "").strip()
        or "default"
    )
    exists_res = check_whatsapp_exists(
        phone,
        base_url=base_url,
        api_key=api_key,
        session=resolved_session,
        http_get_fn=http_get_fn,
        timeout=5.0,
    )
    exists_val = exists_res.get("exists")
    if exists_val is None:
        return {
            "phone": exists_res.get("phone") or e164,
            "registered": None,
            "jid": str(exists_res.get("jid") or ""),
            "tier": "unknown",
            "is_business": False,
            "has_avatar": False,
            "about": "",
            "checked": False,
            "error": str(exists_res.get("error") or ""),
        }
    if exists_val is False:
        return {
            "phone": exists_res.get("phone") or e164,
            "registered": False,
            "jid": "",
            "tier": "unregistered",
            "is_business": False,
            "has_avatar": False,
            "about": "",
            "checked": True,
            "error": "",
        }

    resolved_base = (
        str(base_url).strip()
        if base_url is not None
        else str(os.getenv("WAHA_BASE_URL") or "").strip()
    ).rstrip("/")
    resolved_key = (
        str(api_key).strip()
        if api_key is not None
        else str(os.getenv("WAHA_API_KEY") or "").strip()
    )
    headers: dict[str, str] = {"Accept": "application/json"}
    if resolved_key:
        headers["X-Api-Key"] = resolved_key

    jid = str(exists_res.get("jid") or f"{e164.lstrip('+')}@c.us")
    getter = requests.get if http_get_fn is None else http_get_fn
    common_params = {"contactId": jid, "session": resolved_session}

    def _safe_waha_get(endpoint: str) -> Mapping[str, Any] | None:
        if not resolved_base:
            return None
        try:
            resp = _invoke_http_get(
                getter,
                f"{resolved_base}{endpoint}",
                params=common_params,
                headers=headers,
                timeout=5.0,
            )
            return _parse_waha_json_response(resp)
        except Exception as exc:
            logger.debug("WAHA %s failed for %s: %s", endpoint, jid, exc)
            return None

    about = ""
    about_payload = _safe_waha_get("/api/contacts/about")
    if about_payload is not None:
        inner_about = about_payload.get("data")
        src_about = inner_about if isinstance(inner_about, Mapping) else about_payload
        about = str(src_about.get("about") or src_about.get("status") or "").strip()

    has_avatar = False
    pic_payload = _safe_waha_get("/api/contacts/profile-picture")
    if pic_payload is not None:
        inner_pic = pic_payload.get("data")
        src_pic = inner_pic if isinstance(inner_pic, Mapping) else pic_payload
        pic_url = (
            src_pic.get("profilePictureURL")
            or src_pic.get("profilePictureUrl")
            or src_pic.get("url")
            or src_pic.get("pictureUrl")
            or ""
        )
        has_avatar = bool(str(pic_url).strip())

    is_business = False
    contact_payload = _safe_waha_get("/api/contacts")
    if contact_payload is not None:
        inner_contact = contact_payload.get("data")
        src_contact = inner_contact if isinstance(inner_contact, Mapping) else contact_payload
        is_business = bool(
            _coerce_bool(src_contact.get("isBusiness"))
            or _coerce_bool(src_contact.get("is_business"))
            or _coerce_bool(src_contact.get("isEnterprise"))
            or str(src_contact.get("verifiedName") or "").strip()
            or src_contact.get("businessProfile")
        )

    if is_business:
        tier = "business_verified"
    elif has_avatar or bool(about):
        tier = "active_profile"
    else:
        tier = "minimal_registered"

    return {
        "phone": exists_res.get("phone") or e164,
        "registered": True,
        "jid": jid,
        "tier": tier,
        "is_business": is_business,
        "has_avatar": has_avatar,
        "about": about,
        "checked": True,
        "error": "",
    }
