"""Backend integration tests for Wave C Maritime x-sidecar, +995 GE geo, and Cold Email off-by-default routing."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import sqlite3
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.x_dm_worker as x_dm_worker  # noqa: E402
from app.db import as_dict, connect, init_db, utc_now  # noqa: E402
from app.main import create_app  # noqa: E402
from app.outreach import (  # noqa: E402
    TG_PAID_STARS_REROUTED_ERROR,
    _enqueue_paid_stars_multichannel_fallback,
    create_campaign,
    is_cold_email_enabled,
)
from app.tg_outreach_guards import (  # noqa: E402
    classify_account_sim_geo,
    is_account_geo_allowed_for_campaign,
)
from app.warmbly_bridge import (  # noqa: E402
    ensure_warmbly_tables,
    is_lead_globally_stopped,
)
from app.x_dm_worker import (  # noqa: E402
    XDMDriverError,
    XDMSessionExpiredError,
    ensure_x_dm_tables,
    run_x_dm_wave,
    send_x_dm_via_maritime_sidecar,
)


def _seed_account(
    conn: sqlite3.Connection,
    *,
    phone: str,
    provider: str = "telegram",
    username: str = "sender_acc",
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_username, telegram_name,
            health, provider, daily_limit, sent_today, sent_date, created_at, updated_at
        ) VALUES (?, ?, 'connected', ?, ?, 'active', ?, 20, 0, ?, ?, ?)
        """,
        (
            phone,
            f"data/sessions/{provider}_{phone.lstrip('+')}.session",
            username,
            username,
            provider,
            now[:10],
            now,
            now,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _seed_lead(
    conn: sqlite3.Connection,
    *,
    name: str,
    company: str,
    email: str | None = None,
    username: str | None = None,
    phone: str | None = None,
    status: str = "waiting",
    manual_action_url: str | None = None,
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO leads (
            name, company, email, username, phone, status, segment,
            manual_action_url, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'whale', ?, ?, ?)
        """,
        (name, company, email, username, phone, status, manual_action_url, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 1. +995 GE SIM Geo Classification & EN/GCC Routing
# ---------------------------------------------------------------------------


def test_georgia_995_sim_geo_classification_and_en_gcc_routing() -> None:
    assert classify_account_sim_geo("+995599123456") == "GE"
    assert classify_account_sim_geo("995599123456") == "GE"
    assert classify_account_sim_geo("00995 599 12 34 56") == "GE"
    assert classify_account_sim_geo("+79161234567") == "CIS"
    assert classify_account_sim_geo("+375291234567") == "CIS"

    en_campaign = {"name": "Whales EN — TG", "language": "en", "segment": "whale"}
    gcc_campaign = {"name": "GCC Founders — TG", "language": "en", "segment": "gcc"}

    # GE (+995) allowed for both Whales EN and GCC campaigns (via phone and explicit sim_geo)
    ok_en_phone, reason_en_phone = is_account_geo_allowed_for_campaign(
        {"phone": "+995599123456"}, en_campaign
    )
    assert ok_en_phone is True
    assert reason_en_phone == "geo_ok:GE"

    ok_en_geo, reason_en_geo = is_account_geo_allowed_for_campaign(
        {"sim_geo": "GE"}, en_campaign
    )
    assert ok_en_geo is True
    assert reason_en_geo == "geo_ok:GE"

    ok_gcc_phone, reason_gcc_phone = is_account_geo_allowed_for_campaign(
        {"phone": "+995599123456"}, gcc_campaign
    )
    assert ok_gcc_phone is True
    assert reason_gcc_phone == "geo_ok:GE"

    ok_gcc_geo, reason_gcc_geo = is_account_geo_allowed_for_campaign(
        {"sim_geo": "GE"}, gcc_campaign
    )
    assert ok_gcc_geo is True
    assert reason_gcc_geo == "geo_ok:GE"

    # CIS (+7 / +375) remains strictly blocked on EN and GCC campaigns
    ok_cis_en, reason_cis_en = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, en_campaign
    )
    assert ok_cis_en is False
    assert reason_cis_en == "cis_sim_blocked_for_en_gcc"

    ok_cis_gcc, reason_cis_gcc = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, gcc_campaign
    )
    assert ok_cis_gcc is False
    assert reason_cis_gcc == "cis_sim_blocked_for_en_gcc"


# ---------------------------------------------------------------------------
# 2. Cold Email Off-by-Default & Paid Stars Multichannel Fallback
# ---------------------------------------------------------------------------


def test_cold_email_disabled_by_default_and_paid_stars_multichannel_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    assert is_cold_email_enabled() is False

    for raw_off in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", raw_off)
        assert is_cold_email_enabled() is False
    for raw_on in ("1", "true", "YES", "on"):
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", raw_on)
        assert is_cold_email_enabled() is True

    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)

    conn = connect(tmp_path / "cold_email_fallback.db")
    init_db(conn)
    try:
        warmbly_calls: list[dict[str, Any]] = []
        fake_warmbly = types.ModuleType("app.warmbly_bridge")

        def _spy_enqueue(c, leads, *, campaign_id, dry_run=True, http_post_fn=None):
            warmbly_calls.append(
                {"leads": list(leads), "campaign_id": campaign_id, "dry_run": dry_run}
            )
            return {"ok": True, "enqueued": len(leads), "dry_run": dry_run}

        fake_warmbly.enqueue_leads_to_warmbly = _spy_enqueue
        monkeypatch.setitem(sys.modules, "app.warmbly_bridge", fake_warmbly)

        # Case A: Disabled + phone + x_handle + email -> WA + X + email_backlog, 0 Warmbly calls
        lead_multi = _seed_lead(
            conn,
            name="Nadia Founder",
            company="NovaSkin",
            email="nadia@novaskin.io",
            phone="+971501112233",
        )
        res_multi = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 101,
                "lead_id": lead_multi,
                "username": "nadia_tg",
                "name": "Nadia Founder",
                "company": "NovaSkin",
                "phone": "+971501112233",
                "email": "nadia@novaskin.io",
                "extra_json": json.dumps({"x_handle": "nadia_nova"}),
            },
            stars_amount=50,
        )
        assert res_multi["rerouted"] is True
        assert res_multi["fallback_channels"] == ["whatsapp", "x_dm", "email_backlog"]
        assert res_multi["warmbly"] == {
            "skipped": True,
            "reason": "cold_email_disabled",
            "backlog": "email_backlog",
        }
        assert len(warmbly_calls) == 0

        # Case B: Disabled + email-only (no phone, no x_handle) -> messenger_bridge_enrichment + email_backlog, 0 Warmbly calls
        lead_email_only = _seed_lead(
            conn,
            name="Liam CEO",
            company="EchoApp",
            email="liam@echoapp.co",
        )
        res_email_only = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 102,
                "lead_id": lead_email_only,
                "username": "liam_tg",
                "name": "Liam CEO",
                "company": "EchoApp",
                "email": "liam@echoapp.co",
            },
            stars_amount=25,
        )
        assert res_email_only["rerouted"] is True
        assert res_email_only["fallback_channels"] == [
            "messenger_bridge_enrichment",
            "email_backlog",
        ]
        assert res_email_only["warmbly"] == {
            "skipped": True,
            "reason": "cold_email_disabled",
            "backlog": "email_backlog",
        }
        assert len(warmbly_calls) == 0

        # Verify reroute queue & lead_events persisted cleanly
        kv_row = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'wave_c_paid_stars_reroute_queue'"
        ).fetchone()
        assert kv_row is not None
        queue_items = json.loads(kv_row["value"])
        assert len(queue_items) == 2
        assert queue_items[0]["fallback_channels"] == ["whatsapp", "x_dm", "email_backlog"]
        assert queue_items[1]["fallback_channels"] == [
            "messenger_bridge_enrichment",
            "email_backlog",
        ]
        ev_row = conn.execute(
            "SELECT event_type FROM lead_events WHERE lead_id = ? AND event_type = ?",
            (lead_email_only, TG_PAID_STARS_REROUTED_ERROR),
        ).fetchone()
        assert ev_row is not None

        # Case C: CRMTG_COLD_EMAIL_ENABLED=1 -> invokes Warmbly bridge
        monkeypatch.setenv("CRMTG_COLD_EMAIL_ENABLED", "1")
        assert is_cold_email_enabled() is True
        res_enabled = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 103,
                "lead_id": lead_email_only,
                "username": "liam_tg",
                "name": "Liam CEO",
                "company": "EchoApp",
                "email": "liam@echoapp.co",
                "website": "https://echoapp.co",
            },
            stars_amount=100,
        )
        assert res_enabled["rerouted"] is True
        assert "warmbly_email" in res_enabled["fallback_channels"]
        assert "email_backlog" not in res_enabled["fallback_channels"]
        assert len(warmbly_calls) == 1
        assert warmbly_calls[0]["campaign_id"] == "tg_paid_stars_fallback"
        assert warmbly_calls[0]["dry_run"] is True
        assert warmbly_calls[0]["leads"][0]["email"] == "liam@echoapp.co"
        assert warmbly_calls[0]["leads"][0]["reason"] == TG_PAID_STARS_REROUTED_ERROR
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Maritime x-sidecar HTTP Adapter (`send_x_dm_via_maritime_sidecar`)
# ---------------------------------------------------------------------------


def test_send_x_dm_via_maritime_sidecar_validation_payload_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("X_SIDECAR_URL", raising=False)
    monkeypatch.delenv("MARITIME_X_SIDECAR_URL", raising=False)
    monkeypatch.delenv("X_SIDECAR_TOKEN", raising=False)

    account = {
        "id": "x_maritime_1",
        "proxy_url": "socks5://user1:pass1@res1.nodemaven.example:1080",
    }
    candidate = {"x_handle": "@founder_glow", "name": "Elena", "company": "GlowLab"}
    clean_dm = "hey Elena — saw GlowLab scaling reels, put together a SoftUGC sample if helpful?"

    # 1. Missing X_SIDECAR_URL fails closed
    with pytest.raises(XDMDriverError, match="X_SIDECAR_URL is not configured"):
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)

    # 2. Invalid URL scheme rejected
    with pytest.raises(XDMDriverError, match="valid http:// or https://"):
        send_x_dm_via_maritime_sidecar(
            account, candidate, clean_dm, base_url="ftp://127.0.0.1:8821"
        )

    # 3. Sacred Rule 1: legacy brand rejected BEFORE any HTTP call
    monkeypatch.setenv("X_SIDECAR_URL", "http://127.0.0.1:8821/")
    monkeypatch.setenv("X_SIDECAR_TOKEN", "maritime-tok-secret")
    posted: list[tuple[str, dict[str, Any], dict[str, str], float]] = []

    def _spy_post(
        endpoint: str, payload: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> dict[str, Any]:
        posted.append((endpoint, payload, headers, timeout))
        return {
            "ok": True,
            "delivered": True,
            "message_id": "xsidecar_msg_77",
            "pre_warm_liked": True,
        }

    legacy_dm = "hey Elena — try Creator" + "OS for your UGC reels"
    with pytest.raises(XDMDriverError, match="Sacred Rule 1"):
        send_x_dm_via_maritime_sidecar(
            account, candidate, legacy_dm, http_post_fn=_spy_post
        )
    assert posted == []

    # 4. Valid send transmits Bearer header, pre_warm.like_latest_post=True, x_blue=True
    res = send_x_dm_via_maritime_sidecar(
        account, candidate, clean_dm, http_post_fn=_spy_post
    )
    assert len(posted) == 1
    endpoint, payload, headers, timeout = posted[0]
    assert endpoint == "http://127.0.0.1:8821/v1/dm/send"
    assert headers["Authorization"] == "Bearer maritime-tok-secret"
    assert headers["Content-Type"] == "application/json"
    assert payload["account_id"] == "x_maritime_1"
    assert payload["x_handle"] == "founder_glow"
    assert payload["dm_text"] == clean_dm
    assert payload["proxy_url"] == account["proxy_url"]
    assert payload["x_blue"] is True
    assert payload["pre_warm"] == {"enabled": True, "like_latest_post": True}
    assert timeout == 45.0
    assert res == {
        "ok": True,
        "delivered": True,
        "x_handle": "founder_glow",
        "message_id": "xsidecar_msg_77",
        "pre_warm_liked": True,
        "transport": "maritime_x_sidecar",
    }

    # 5. Response body session_expired / challenge_blocked -> XDMSessionExpiredError
    with pytest.raises(XDMSessionExpiredError, match="session_expired"):
        send_x_dm_via_maritime_sidecar(
            account,
            candidate,
            clean_dm,
            http_post_fn=lambda *_: {
                "ok": False,
                "error_kind": "session_expired",
                "detail": "redirected to /i/flow/login",
            },
        )

    with pytest.raises(XDMSessionExpiredError, match="challenge_blocked"):
        send_x_dm_via_maritime_sidecar(
            account,
            candidate,
            clean_dm,
            http_post_fn=lambda *_: {
                "ok": False,
                "session_status": "challenge_blocked",
                "detail": "arkose challenge detected",
            },
        )

    # 6. HTTP 409 / challenge_blocked HTTPError via urllib -> XDMSessionExpiredError
    def _raise_http_409(req, timeout=45.0):
        body = json.dumps(
            {"error_kind": "session_expired", "detail": "re-login via noVNC"}
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_409)
    with pytest.raises(XDMSessionExpiredError, match="re-login via noVNC"):
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)

    def _raise_http_403_challenge(req, timeout=45.0):
        body = json.dumps(
            {"error_kind": "challenge_blocked", "detail": "turnstile gate"}
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_403_challenge)
    with pytest.raises(XDMSessionExpiredError, match="turnstile gate"):
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)

    # Non-session HTTP 500 -> generic XDMDriverError (NOT XDMSessionExpiredError)
    def _raise_http_500(req, timeout=45.0):
        body = json.dumps({"detail": "internal error"}).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 500, "Internal Server Error", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_500)
    with pytest.raises(XDMDriverError) as exc_info:
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)
    assert not isinstance(exc_info.value, XDMSessionExpiredError)


# ---------------------------------------------------------------------------
# 4. `run_x_dm_wave`: Fail-Closed Default, Maritime Dispatch & Account Isolation
# ---------------------------------------------------------------------------


def test_run_x_dm_wave_fail_closed_maritime_dispatch_and_account_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.delenv("X_SIDECAR_URL", raising=False)
    monkeypatch.delenv("MARITIME_X_SIDECAR_URL", raising=False)
    monkeypatch.delenv("CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT", raising=False)

    conn = connect(tmp_path / "x_dm_wave_maritime.db")
    init_db(conn)
    try:
        acc1 = {
            "id": "x_blue_acc1",
            "proxy_url": "socks5://u1:p1@res1.example:1080",
        }
        acc2 = {
            "id": "x_blue_acc2",
            "proxy_url": "socks5://u2:p2@res2.example:1080",
        }

        # Part A: With send_fn=None and no X_SIDECAR_URL, local headless Playwright fails closed
        c_fail = {
            "lead_id": _seed_lead(conn, name="Sam", company="ClosedCo"),
            "x_handle": "sam_closed",
            "name": "Sam",
            "company": "ClosedCo",
        }
        res_closed = run_x_dm_wave(
            conn,
            [acc1],
            [c_fail],
            dry_run=False,
            send_fn=None,
            sleep_fn=lambda _: None,
        )
        assert res_closed["ok"] is False
        assert res_closed["sent"] == 0
        assert res_closed["failed"] == 1
        assert any(
            "Local headless Playwright for X DM is disabled by default" in err
            for err in res_closed["errors"]
        )

        # Part B: When X_SIDECAR_URL is set, run_x_dm_wave dispatches via send_x_dm_via_maritime_sidecar
        monkeypatch.setenv("X_SIDECAR_URL", "http://127.0.0.1:8821")
        dispatched: list[tuple[str, str]] = []

        def _fake_maritime_send(
            acc: dict[str, Any], cand: dict[str, Any], dm_text: str
        ) -> dict[str, Any]:
            acc_key = str(acc.get("id"))
            handle = str(cand.get("x_handle"))
            dispatched.append((acc_key, handle))
            return {
                "ok": True,
                "delivered": True,
                "x_handle": handle,
                "message_id": f"xsidecar:{acc_key}:{handle}",
                "transport": "maritime_x_sidecar",
            }

        monkeypatch.setattr(
            x_dm_worker, "send_x_dm_via_maritime_sidecar", _fake_maritime_send
        )

        lead_ok_1 = _seed_lead(conn, name="Maya", company="SolarSkin")
        lead_ok_2 = _seed_lead(conn, name="Theo", company="PulseFit")
        res_ok = run_x_dm_wave(
            conn,
            [acc1, acc2],
            [
                {"lead_id": lead_ok_1, "x_handle": "maya_solar", "name": "Maya", "company": "SolarSkin"},
                {"lead_id": lead_ok_2, "x_handle": "theo_pulse", "name": "Theo", "company": "PulseFit"},
            ],
            dry_run=False,
            send_fn=None,
            sleep_fn=lambda _: None,
        )
        assert res_ok["ok"] is True
        assert res_ok["sent"] == 2
        assert res_ok["failed"] == 0
        assert res_ok["session_expired_accounts"] == []
        assert res_ok["skipped_session_expired"] == 0
        assert dispatched == [("x_blue_acc1", "maya_solar"), ("x_blue_acc2", "theo_pulse")]

        ev_row = conn.execute(
            "SELECT meta_json FROM lead_events WHERE lead_id = ? AND event_type = 'x_dm_sent'",
            (lead_ok_1,),
        ).fetchone()
        assert ev_row is not None
        assert json.loads(ev_row["meta_json"])["transport"] == "maritime_x_sidecar"

        # Part C: When acc1 raises XDMSessionExpiredError, acc1's remaining tasks are skipped
        # while acc2 continues sending cleanly!
        iso_calls: list[tuple[str, str]] = []

        def _fake_maritime_with_expiry(
            acc: dict[str, Any], cand: dict[str, Any], dm_text: str
        ) -> dict[str, Any]:
            acc_key = str(acc.get("id"))
            handle = str(cand.get("x_handle"))
            iso_calls.append((acc_key, handle))
            if acc_key == "x_blue_acc1":
                raise XDMSessionExpiredError("session_expired: redirected to login")
            return {
                "ok": True,
                "delivered": True,
                "x_handle": handle,
                "message_id": f"xsidecar:{acc_key}:{handle}",
                "transport": "maritime_x_sidecar",
            }

        monkeypatch.setattr(
            x_dm_worker, "send_x_dm_via_maritime_sidecar", _fake_maritime_with_expiry
        )

        # 5 fresh candidates -> round-robin assigns 3 to acc1 (c1, c3, c5) and 2 to acc2 (c2, c4)
        iso_candidates = [
            {
                "lead_id": _seed_lead(conn, name=f"Founder{i}", company=f"Brand{i}"),
                "x_handle": f"founder_iso_{i}",
                "name": f"Founder{i}",
                "company": f"Brand{i}",
            }
            for i in range(1, 6)
        ]
        res_iso = run_x_dm_wave(
            conn,
            [acc1, acc2],
            iso_candidates,
            dry_run=False,
            send_fn=None,
            sleep_fn=lambda _: None,
        )
        assert res_iso["planned"] == 5
        assert res_iso["session_expired_accounts"] == ["x_blue_acc1"]
        assert res_iso["skipped_session_expired"] == 2
        assert res_iso["failed"] == 1
        assert res_iso["sent"] == 2
        assert res_iso["per_account_counts"]["x_blue_acc1"] == 0
        assert res_iso["per_account_counts"]["x_blue_acc2"] == 2
        # acc1 called only ONCE (remaining 2 tasks skipped); acc2 called TWICE
        assert [c[0] for c in iso_calls].count("x_blue_acc1") == 1
        assert [c[0] for c in iso_calls].count("x_blue_acc2") == 2

        failed_row = as_dict(
            conn.execute(
                "SELECT status, error_text FROM x_dm_dispatches WHERE account_id = 'x_blue_acc1' AND x_handle = 'founder_iso_1'"
            ).fetchone()
        )
        assert failed_row["status"] == "failed"
        assert str(failed_row["error_text"]).startswith("session_expired:")

        acc2_sent = conn.execute(
            "SELECT COUNT(*) FROM x_dm_dispatches WHERE account_id = 'x_blue_acc2' AND x_handle LIKE 'founder_iso_%' AND status = 'sent'"
        ).fetchone()[0]
        assert acc2_sent == 2
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. FastAPI `POST /api/x-dm/report`: Auth, HMAC + httpx UA, Persistence, Global Stop
# ---------------------------------------------------------------------------


def test_api_x_dm_report_auth_hmac_httpx_ua_persistence_and_global_reply_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    monkeypatch.delenv("X_SIDECAR_TOKEN", raising=False)

    conn = connect(tmp_path / "x_dm_report_api.db")
    init_db(conn)
    ensure_warmbly_tables(conn)
    ensure_x_dm_tables(conn)
    try:
        tg_acc = _seed_account(conn, phone="+995599123456", provider="telegram", username="ge_tg_sender")
        wa_acc = _seed_account(conn, phone="+971501112233", provider="whatsapp", username="uae_wa_sender")
        tg_camp = create_campaign(conn, name="Whales EN — TG", account_ids=[tg_acc], status="running")
        wa_camp = create_campaign(conn, name="Whales GCC — WA", account_ids=[wa_acc], status="running")

        lead_id = _seed_lead(
            conn,
            name="Alice Whale",
            company="LuminSkin",
            email="alice@luminskin.io",
            username="alice_tg",
            phone="+971509998877",
            status="waiting",
            manual_action_url="https://x.com/alice_whale",
        )
        now = utc_now()
        tg_rec_id = int(
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, assigned_account_id, username,
                    status, current_step, created_at, updated_at
                ) VALUES (?, ?, ?, 'alice_tg', 'pending', 0, ?, ?)
                """,
                (tg_camp["id"], lead_id, tg_acc, now, now),
            ).lastrowid
        )
        wa_rec_id = int(
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, assigned_account_id, sent_account_id, phone,
                    status, current_step, created_at, updated_at
                ) VALUES (?, ?, ?, ?, '+971509998877', 'in_progress', 1, ?, ?)
                """,
                (wa_camp["id"], lead_id, wa_acc, wa_acc, now, now),
            ).lastrowid
        )
        queued_x_id = int(
            conn.execute(
                """
                INSERT INTO x_dm_dispatches (
                    account_id, lead_id, x_handle, dm_text, status, sent_date, created_at, updated_at
                ) VALUES ('x_blue_2', ?, 'alice_whale', 'follow-up', 'queued', ?, ?, ?)
                """,
                (lead_id, now[:10], now, now),
            ).lastrowid
        )
        conn.commit()

        app_obj = create_app(conn=conn)
        client = TestClient(app_obj)

        sent_payload = {
            "event": "sent",
            "account_id": "x_blue_1",
            "lead_id": lead_id,
            "x_handle": "@alice_whale",
            "dm_text": "hey Alice — quick SoftUGC reels idea for LuminSkin",
            "message_id": "xmsg_001",
            "pre_warm_liked": True,
        }
        sent_bytes = json.dumps(sent_payload).encode("utf-8")
        httpx_ua = {"content-type": "application/json", "user-agent": "python-httpx/0.27"}

        # 1. Unset X_SIDECAR_TOKEN -> 503 fail-closed
        r_503 = client.post("/api/x-dm/report", content=sent_bytes, headers=httpx_ua)
        assert r_503.status_code == 503

        # 2. Configure secret token -> 401 on missing / wrong Bearer / wrong HMAC / raw secret in signature
        secret = "sidecar-report-secret-2026"
        monkeypatch.setenv("X_SIDECAR_TOKEN", secret)

        assert client.post("/api/x-dm/report", content=sent_bytes, headers=httpx_ua).status_code == 401
        assert (
            client.post(
                "/api/x-dm/report",
                content=sent_bytes,
                headers={**httpx_ua, "authorization": "Bearer wrong-secret"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/x-dm/report",
                content=sent_bytes,
                headers={**httpx_ua, "x-sidecar-signature": "sha256=" + ("0" * 64)},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/x-dm/report",
                content=sent_bytes,
                headers={**httpx_ua, "x-sidecar-signature": secret},
            ).status_code
            == 401
        )

        # 3. Valid Bearer with User-Agent: python-httpx/0.27 -> 200 & persists x_dm_dispatches
        r_bearer = client.post(
            "/api/x-dm/report",
            content=sent_bytes,
            headers={**httpx_ua, "authorization": f"Bearer {secret}"},
        )
        assert r_bearer.status_code == 200
        body_b = r_bearer.json()
        assert body_b["ok"] is True
        assert body_b["event"] == "sent"
        assert body_b["x_handle"] == "alice_whale"
        assert body_b["lead_id"] == lead_id

        sent_row = as_dict(
            conn.execute(
                "SELECT * FROM x_dm_dispatches WHERE external_id = 'xmsg_001'"
            ).fetchone()
        )
        assert sent_row["status"] == "sent"
        assert sent_row["account_id"] == "x_blue_1"
        assert sent_row["x_handle"] == "alice_whale"
        assert sent_row["lead_id"] == lead_id

        # 4. Valid HMAC (X-Sidecar-Signature: sha256=...) with User-Agent: python-httpx/0.27 (NO Authorization header)
        #    and event="replied" -> 200, persists replied row, and calls global_stop_all_channels_for_lead across TG/WA/X!
        replied_payload = {
            "event": "replied",
            "account_id": "x_blue_1",
            "lead_id": lead_id,
            "x_handle": "alice_whale",
            "dm_text": "Sure, send over the SoftUGC sample!",
            "message_id": "xmsg_reply_002",
        }
        replied_bytes = json.dumps(replied_payload).encode("utf-8")
        replied_sig = hmac.new(
            secret.encode("utf-8"), replied_bytes, hashlib.sha256
        ).hexdigest()

        r_hmac = client.post(
            "/api/x-dm/report",
            content=replied_bytes,
            headers={**httpx_ua, "x-sidecar-signature": f"sha256={replied_sig}"},
        )
        assert r_hmac.status_code == 200
        body_r = r_hmac.json()
        assert body_r["ok"] is True
        assert body_r["event"] == "replied"
        assert body_r["global_stop"] is not None
        assert body_r["global_stop"]["ok"] is True

        # Replied dispatch row persisted
        rep_row = as_dict(
            conn.execute(
                "SELECT * FROM x_dm_dispatches WHERE external_id = 'xmsg_reply_002'"
            ).fetchone()
        )
        assert rep_row["status"] == "replied"

        # Lead is globally stopped across TG, WA, and X!
        assert (
            conn.execute(
                "SELECT status FROM campaign_recipients WHERE id = ?", (tg_rec_id,)
            ).fetchone()["status"]
            == "replied"
        )
        assert (
            conn.execute(
                "SELECT status FROM campaign_recipients WHERE id = ?", (wa_rec_id,)
            ).fetchone()["status"]
            == "replied"
        )
        assert (
            conn.execute(
                "SELECT status FROM x_dm_dispatches WHERE id = ?", (queued_x_id,)
            ).fetchone()["status"]
            == "stopped"
        )
        assert (
            conn.execute("SELECT status FROM leads WHERE id = ?", (lead_id,)).fetchone()[
                "status"
            ]
            == "talking"
        )
        stopped, stop_reason = is_lead_globally_stopped(
            conn, lead_id=lead_id, x_handle="alice_whale"
        )
        assert stopped is True
        assert "x_dm_replied" in stop_reason or "reply" in stop_reason.lower()
    finally:
        conn.close()


def test_api_x_dm_report_replied_without_lead_id_resolves_or_inserts_handle_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify reply_poller payloads (x_handle only, no lead_id) resolve lead_id or insert handle-only stop."""
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    secret = "sidecar-poller-secret-77"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret)

    conn = connect(tmp_path / "x_dm_report_handle_only.db")
    init_db(conn)
    ensure_warmbly_tables(conn)
    ensure_x_dm_tables(conn)
    try:
        tg_acc = _seed_account(conn, phone="+995599222333", provider="telegram", username="ge_sender_2")
        tg_camp = create_campaign(conn, name="Whales EN — TG", account_ids=[tg_acc], status="running")
        now = utc_now()

        # Case 1: Lead resolved via prior x_dm_dispatches row (no lead_id in webhook payload)
        lead_via_disp = _seed_lead(
            conn,
            name="Marcus",
            company="Kinetix",
            username="marcus_tg",
            status="waiting",
        )
        tg_rec_1 = int(
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, assigned_account_id, username,
                    status, current_step, created_at, updated_at
                ) VALUES (?, ?, ?, 'marcus_tg', 'pending', 0, ?, ?)
                """,
                (tg_camp["id"], lead_via_disp, tg_acc, now, now),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO x_dm_dispatches (
                account_id, lead_id, x_handle, dm_text, status, sent_date, created_at, updated_at
            ) VALUES ('x_blue_1', ?, 'marcus_kin', 'initial dm', 'sent', ?, ?, ?)
            """,
            (lead_via_disp, now[:10], now, now),
        )

        # Case 2: Lead resolved via leads.manual_action_url (no prior x_dm_dispatches row)
        lead_via_leads = _seed_lead(
            conn,
            name="Zara",
            company="VelvetAI",
            username="zara_tg",
            status="waiting",
            manual_action_url="https://x.com/zara_velvet",
        )
        tg_rec_2 = int(
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, assigned_account_id, username,
                    status, current_step, created_at, updated_at
                ) VALUES (?, ?, ?, 'zara_tg', 'pending', 0, ?, ?)
                """,
                (tg_camp["id"], lead_via_leads, tg_acc, now, now),
            ).lastrowid
        )
        conn.commit()

        client = TestClient(create_app(conn=conn))
        headers = {
            "content-type": "application/json",
            "user-agent": "python-httpx/0.27",
            "authorization": f"Bearer {secret}",
        }

        # Case 1: resolve via x_dm_dispatches
        r1 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "marcus_kin",
                    "snippet": "Sounds interesting, let's chat",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["lead_id"] == lead_via_disp
        assert b1["global_stop"]["ok"] is True
        assert (
            conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (tg_rec_1,)).fetchone()["status"]
            == "replied"
        )
        # Handle-level check must also work even though leads.manual_action_url was empty!
        assert is_lead_globally_stopped(conn, x_handle="marcus_kin")[0] is True

        # Case 2: resolve via leads.manual_action_url
        r2 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "@zara_velvet",
                    "snippet": "Send pricing",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["lead_id"] == lead_via_leads
        assert b2["global_stop"]["ok"] is True
        assert (
            conn.execute("SELECT status FROM campaign_recipients WHERE id = ?", (tg_rec_2,)).fetchone()["status"]
            == "replied"
        )

        # Case 3: Unknown handle (no lead in DB) -> handle-only global stop recorded
        r3 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "mystery_founder",
                    "snippet": "Yes please",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["ok"] is True
        assert b3["lead_id"] is None
        assert b3["global_stop"]["ok"] is True
        assert b3["global_stop"]["x_handle"] == "mystery_founder"
        stopped_unk, reason_unk = is_lead_globally_stopped(
            conn, x_handle="mystery_founder"
        )
        assert stopped_unk is True
        assert reason_unk == "global_stop:x_dm:x_dm_replied"
    finally:
        conn.close()
