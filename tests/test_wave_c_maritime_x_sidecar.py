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

    # CIS (+7 / +375) allowed by default on EN and GCC campaigns unless block_cis_sim_for_en is opted in
    ok_cis_en, reason_cis_en = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, en_campaign
    )
    assert ok_cis_en is True
    assert reason_cis_en == "geo_ok:CIS"

    ok_cis_gcc, reason_cis_gcc = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, gcc_campaign
    )
    assert ok_cis_gcc is True
    assert reason_cis_gcc == "geo_ok:CIS"

    ok_cis_en_blk, reason_cis_en_blk = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, {**en_campaign, "block_cis_sim_for_en": True}
    )
    assert ok_cis_en_blk is False
    assert reason_cis_en_blk == "cis_sim_blocked_for_en_gcc"

    ok_cis_gcc_blk, reason_cis_gcc_blk = is_account_geo_allowed_for_campaign(
        {"phone": "+79161234567"}, {**gcc_campaign, "block_cis_sim_for_en": True}
    )
    assert ok_cis_gcc_blk is False
    assert reason_cis_gcc_blk == "cis_sim_blocked_for_en_gcc"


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


# ---------------------------------------------------------------------------
# 6. Audit Regressions (P1 #3, P2 #1, P2 #2, P2 #4, P2 #5)
# ---------------------------------------------------------------------------


def test_send_x_dm_via_maritime_sidecar_sends_lead_id_parses_nested_detail_and_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.setenv("X_SIDECAR_URL", "http://127.0.0.1:8821")
    secret_tok = "maritime-super-secret-token-2026"
    proxy_pass = "ResProxyPass99"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret_tok)

    account = {
        "id": "x_maritime_sec",
        "proxy_url": f"socks5://resuser:{proxy_pass}@res1.nodemaven.example:1080",
    }
    candidate = {
        "lead_id": 42,
        "x_handle": "@founder_sec",
        "name": "Dana",
        "company": "SecBrand",
    }
    clean_dm = "hey Dana — quick SoftUGC reels idea for SecBrand?"

    # 1. Payload carries lead_id to x-sidecar
    captured_payloads: list[dict[str, Any]] = []

    def _spy_ok(
        endpoint: str, payload: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> dict[str, Any]:
        captured_payloads.append(payload)
        return {"ok": True, "delivered": True, "message_id": "xsidecar_sec_1"}

    send_x_dm_via_maritime_sidecar(account, candidate, clean_dm, http_post_fn=_spy_ok)
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["lead_id"] == 42

    # 2. FastAPI nested HTTPException detail dict on HTTP 403 -> XDMSessionExpiredError + secret redaction
    def _raise_nested_403_challenge(req, timeout=45.0):
        body = json.dumps(
            {
                "detail": {
                    "error_kind": "challenge_blocked",
                    "session_status": "challenge_blocked",
                    "detail": (
                        f"turnstile gate via socks5://resuser:{proxy_pass}@res1.nodemaven.example:1080 "
                        f"auth Bearer {secret_tok}"
                    ),
                }
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_nested_403_challenge)
    with pytest.raises(XDMSessionExpiredError) as exc_chal:
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)
    msg_chal = str(exc_chal.value)
    assert "turnstile gate" in msg_chal
    assert secret_tok not in msg_chal
    assert proxy_pass not in msg_chal
    assert "Bearer [redacted]" in msg_chal
    assert "socks5://[redacted]@res1.nodemaven.example:1080" in msg_chal

    # 3. FastAPI nested session_expired via session_status only -> XDMSessionExpiredError
    def _raise_nested_403_session_status(req, timeout=45.0):
        body = json.dumps(
            {
                "detail": {
                    "session_status": "session_expired",
                    "detail": f"re-login needed Bearer {secret_tok}",
                }
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_nested_403_session_status)
    with pytest.raises(XDMSessionExpiredError) as exc_sess:
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)
    assert "re-login needed" in str(exc_sess.value)
    assert secret_tok not in str(exc_sess.value)

    # 4. HTTP 500 error redacts secrets before raising AND run_x_dm_wave redacts persisted error_text
    def _raise_http_500_leaking(req, timeout=45.0):
        body = json.dumps(
            {
                "detail": (
                    f"proxy dial failed http://admin:UltraSecret77@proxy.internal:8080 "
                    f"with Bearer {secret_tok}"
                )
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 500, "Internal Server Error", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_http_500_leaking)
    with pytest.raises(XDMDriverError) as exc_500:
        send_x_dm_via_maritime_sidecar(account, candidate, clean_dm)
    assert not isinstance(exc_500.value, XDMSessionExpiredError)
    assert "UltraSecret77" not in str(exc_500.value)
    assert secret_tok not in str(exc_500.value)
    assert "http://[redacted]@proxy.internal:8080" in str(exc_500.value)

    # 5. run_x_dm_wave also redacts secrets in error_text persisted to x_dm_dispatches
    conn = connect(tmp_path / "x_dm_redact.db")
    init_db(conn)
    try:
        lid = _seed_lead(conn, name="Dana", company="SecBrand")
        res = run_x_dm_wave(
            conn,
            [account],
            [{"lead_id": lid, "x_handle": "founder_sec", "name": "Dana", "company": "SecBrand"}],
            dry_run=False,
            send_fn=lambda a, c, t: (_ for _ in ()).throw(
                RuntimeError(
                    f"boom Bearer {secret_tok} socks5://resuser:{proxy_pass}@res1.nodemaven.example:1080"
                )
            ),
            sleep_fn=lambda _: None,
        )
        assert res["failed"] == 1
        assert all(secret_tok not in e and proxy_pass not in e for e in res["errors"])
        err_row = conn.execute(
            "SELECT error_text FROM x_dm_dispatches WHERE lead_id = ? AND status = 'failed'",
            (lid,),
        ).fetchone()
        assert err_row is not None
        assert secret_tok not in err_row["error_text"]
        assert proxy_pass not in err_row["error_text"]
        assert "Bearer [redacted]" in err_row["error_text"]
        assert "socks5://[redacted]@res1.nodemaven.example:1080" in err_row["error_text"]
    finally:
        conn.close()


def test_x_dm_sent_callback_plus_wave_deduplicates_external_id_and_preserves_15_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Callback + run_x_dm_wave sharing the same external_id must NOT double-count or halve the 15/acc cap."""
    monkeypatch.setenv("CRMTG_FORCE_NO_JITTER", "1")
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    secret = "sidecar-dedupe-secret-2026"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret)

    conn = connect(tmp_path / "x_dm_sent_dedupe.db")
    init_db(conn)
    ensure_x_dm_tables(conn)
    try:
        client = TestClient(create_app(conn=conn))
        headers = {
            "content-type": "application/json",
            "user-agent": "python-httpx/0.27",
            "authorization": f"Bearer {secret}",
        }
        account = {
            "id": "x_blue_cap_1",
            "proxy_url": "socks5://u1:p1@res-cap1.example:1080",
        }
        candidates = []
        for idx in range(1, 16):
            lid = _seed_lead(conn, name=f"Founder{idx}", company=f"CapBrand{idx}")
            candidates.append(
                {
                    "lead_id": lid,
                    "x_handle": f"cap_founder_{idx}",
                    "name": f"Founder{idx}",
                    "company": f"CapBrand{idx}",
                }
            )

        def _sidecar_send_with_callback(
            acc: dict[str, Any], cand: dict[str, Any], dm_text: str
        ) -> dict[str, Any]:
            handle = str(cand["x_handle"])
            ext_id = f"xsidecar_ext_{handle}"
            # Alternate omitting lead_id vs including lead_id to verify NULL backfill + dedupe
            cb_lead_id = None if handle.endswith(("2", "4", "6", "8", "0")) else cand["lead_id"]
            cb_resp = client.post(
                "/api/x-dm/report",
                content=json.dumps(
                    {
                        "event": "sent",
                        "account_id": acc["id"],
                        "lead_id": cb_lead_id,
                        "x_handle": handle,
                        "dm_text": dm_text,
                        "message_id": ext_id,
                        "pre_warm_liked": True,
                    }
                ).encode("utf-8"),
                headers=headers,
            )
            assert cb_resp.status_code == 200, cb_resp.text
            return {
                "ok": True,
                "delivered": True,
                "x_handle": handle,
                "message_id": ext_id,
                "transport": "maritime_x_sidecar",
            }

        res = run_x_dm_wave(
            conn,
            [account],
            candidates,
            dry_run=False,
            send_fn=_sidecar_send_with_callback,
            sleep_fn=lambda _: None,
        )
        assert res["ok"] is True
        assert res["planned"] == 15
        assert res["sent"] == 15
        assert res["skipped_cap"] == 0
        assert res["failed"] == 0
        assert res["per_account_counts"]["x_blue_cap_1"] == 15

        # Strictly 15 sent rows in DB (NOT 30!), every row has non-NULL backfilled lead_id
        rows = conn.execute(
            "SELECT lead_id, x_handle, external_id FROM x_dm_dispatches WHERE status = 'sent'"
        ).fetchall()
        assert len(rows) == 15
        assert all(r["lead_id"] is not None for r in rows)

        # Strictly 1 x_dm_sent lead_event per lead
        ev_count = conn.execute(
            "SELECT COUNT(*) FROM lead_events WHERE event_type = 'x_dm_sent'"
        ).fetchone()[0]
        assert ev_count == 15

        # Late duplicate callback with same external_id is idempotent (deduped=True, 0 extra rows)
        dup_cb = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "sent",
                    "account_id": "x_blue_cap_1",
                    "lead_id": candidates[0]["lead_id"],
                    "x_handle": candidates[0]["x_handle"],
                    "dm_text": "duplicate callback",
                    "message_id": f"xsidecar_ext_{candidates[0]['x_handle']}",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert dup_cb.status_code == 200
        assert dup_cb.json()["ok"] is True
        assert dup_cb.json()["deduped"] is True
        assert (
            conn.execute("SELECT COUNT(*) FROM x_dm_dispatches WHERE status = 'sent'").fetchone()[0]
            == 15
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM lead_events WHERE event_type = 'x_dm_sent'").fetchone()[0]
            == 15
        )
    finally:
        conn.close()


def test_api_x_dm_report_replied_polls_are_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated stateless poll-replies calls must not duplicate x_dm_dispatches, global_channel_stops, or lead_events."""
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    secret = "sidecar-reply-idem-2026"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret)

    conn = connect(tmp_path / "x_dm_reply_idem.db")
    init_db(conn)
    ensure_warmbly_tables(conn)
    ensure_x_dm_tables(conn)
    try:
        lead_id = _seed_lead(
            conn,
            name="Claire",
            company="LumaSkin",
            email="claire@lumaskin.io",
            username="claire_tg",
            manual_action_url="https://x.com/claire_luma",
        )
        client = TestClient(create_app(conn=conn))
        headers = {
            "content-type": "application/json",
            "user-agent": "python-httpx/0.27",
            "authorization": f"Bearer {secret}",
        }

        # Known lead: poll #1 creates rows; polls #2 (with lead_id) and #3 (handle only) are deduped
        p1 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "lead_id": lead_id,
                    "x_handle": "claire_luma",
                    "snippet": "Interested, send sample",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert p1.status_code == 200
        assert p1.json()["ok"] is True
        assert not p1.json().get("deduped")

        p2 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "lead_id": lead_id,
                    "x_handle": "claire_luma",
                    "snippet": "Interested, send sample",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert p2.status_code == 200
        assert p2.json()["ok"] is True
        assert p2.json()["deduped"] is True

        p3 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "@claire_luma",
                    "snippet": "Interested, send sample",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert p3.status_code == 200
        assert p3.json()["ok"] is True
        assert p3.json()["deduped"] is True

        assert (
            conn.execute(
                "SELECT COUNT(*) FROM x_dm_dispatches WHERE lead_id = ? AND status = 'replied'",
                (lead_id,),
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM global_channel_stops WHERE lead_id = ? AND reason = 'x_dm_replied'",
                (lead_id,),
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM lead_events WHERE lead_id = ? AND event_type = 'global_reply_stop'",
                (lead_id,),
            ).fetchone()[0]
            == 1
        )

        # Unknown handle-only lead: poll #1 creates 1 stop + 1 dispatch; poll #2 is deduped
        u1 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "unlinked_poll",
                    "snippet": "Sure thing",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert u1.status_code == 200
        assert u1.json()["ok"] is True
        assert not u1.json().get("deduped")

        u2 = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "x_handle": "unlinked_poll",
                    "snippet": "Sure thing",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert u2.status_code == 200
        assert u2.json()["ok"] is True
        assert u2.json()["deduped"] is True

        assert (
            conn.execute(
                "SELECT COUNT(*) FROM x_dm_dispatches WHERE lower(x_handle) = 'unlinked_poll' AND status = 'replied'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM global_channel_stops WHERE lower(x_handle) = 'unlinked_poll' AND reason = 'x_dm_replied'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


def test_api_x_dm_report_unknown_lead_id_with_fk_on_and_session_alerts_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown lead_id under PRAGMA foreign_keys=ON returns 200 + handle-only stop; session alerts persist to kv_settings."""
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "1")
    secret = "sidecar-edge-secret-2026"
    monkeypatch.setenv("X_SIDECAR_TOKEN", secret)

    conn = connect(tmp_path / "x_dm_edge_fk_alerts.db")
    init_db(conn)
    ensure_warmbly_tables(conn)
    ensure_x_dm_tables(conn)
    try:
        # Confirm PRAGMA foreign_keys = ON is active (same as production app/db.py)
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        client = TestClient(create_app(conn=conn))
        headers = {
            "content-type": "application/json",
            "user-agent": "python-httpx/0.27",
            "authorization": f"Bearer {secret}",
        }

        # 1. Unknown lead_id=999999 on event="replied" -> 200 (NOT 500 IntegrityError) + handle-only stop
        r_unk_reply = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "replied",
                    "account_id": "x_blue_1",
                    "lead_id": 999999,
                    "x_handle": "orphan_fk_ceo",
                    "snippet": "Let's talk",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r_unk_reply.status_code == 200, r_unk_reply.text
        b_rep = r_unk_reply.json()
        assert b_rep["ok"] is True
        assert b_rep["lead_id"] is None
        assert b_rep["global_stop"]["ok"] is True
        assert b_rep["global_stop"]["x_handle"] == "orphan_fk_ceo"
        stopped, stop_reason = is_lead_globally_stopped(conn, x_handle="orphan_fk_ceo")
        assert stopped is True
        assert stop_reason == "global_stop:x_dm:x_dm_replied"

        # 2. Unknown lead_id=888888 on event="sent" -> 200 (NOT 500) with NULL lead_id
        r_unk_sent = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "sent",
                    "account_id": "x_blue_1",
                    "lead_id": 888888,
                    "x_handle": "orphan_sent_ceo",
                    "dm_text": "hey quick SoftUGC note",
                    "message_id": "xmsg_orphan_sent_1",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r_unk_sent.status_code == 200, r_unk_sent.text
        assert r_unk_sent.json()["lead_id"] is None

        # 3. session_expired / challenge_blocked without x_handle or lead_id persists to kv_settings (capped at 100)
        r_exp = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "session_expired",
                    "account_id": "x_blue_poll_1",
                    "detail": f"redirected to /i/flow/login Bearer {secret}",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r_exp.status_code == 200, r_exp.text
        assert r_exp.json()["ok"] is True
        assert r_exp.json()["alert_persisted"] is True

        r_chal = client.post(
            "/api/x-dm/report",
            content=json.dumps(
                {
                    "event": "challenge_blocked",
                    "account_id": "x_blue_poll_2",
                    "detail": "arkose challenge via socks5://u:SuperPass99@proxy.example:1080",
                }
            ).encode("utf-8"),
            headers=headers,
        )
        assert r_chal.status_code == 200, r_chal.text
        assert r_chal.json()["alert_persisted"] is True

        kv_row = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'wave_c_x_sidecar_session_alerts'"
        ).fetchone()
        assert kv_row is not None
        alerts = json.loads(kv_row["value"])
        assert len(alerts) == 2
        assert alerts[0]["event"] == "session_expired"
        assert alerts[0]["account_id"] == "x_blue_poll_1"
        assert alerts[0]["x_handle"] is None
        assert alerts[0]["lead_id"] is None
        assert secret not in alerts[0]["detail"]
        assert "Bearer [redacted]" in alerts[0]["detail"]
        assert alerts[1]["event"] == "challenge_blocked"
        assert "SuperPass99" not in alerts[1]["detail"]
        assert "socks5://[redacted]@proxy.example:1080" in alerts[1]["detail"]

        # Push 103 more alerts (total 105) -> ring buffer caps strictly at last 100 entries
        for idx in range(103):
            r_more = client.post(
                "/api/x-dm/report",
                content=json.dumps(
                    {
                        "event": "session_expired",
                        "account_id": f"x_acc_ring_{idx}",
                        "detail": f"expired #{idx}",
                    }
                ).encode("utf-8"),
                headers=headers,
            )
            assert r_more.status_code == 200
        kv_after = conn.execute(
            "SELECT value FROM kv_settings WHERE key = 'wave_c_x_sidecar_session_alerts'"
        ).fetchone()
        alerts_after = json.loads(kv_after["value"])
        assert len(alerts_after) == 100
        assert alerts_after[-1]["account_id"] == "x_acc_ring_102"
        assert alerts_after[0]["account_id"] == "x_acc_ring_3"
    finally:
        conn.close()


def test_paid_stars_fallback_blocks_us_plus1_whatsapp_and_routes_to_bridge_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When CRMTG_BLOCK_US_COLD_WA=1, US +1 skips WA; in default WAHA mode, +1 IS eligible for whatsapp fallback."""
    monkeypatch.delenv("CRMTG_COLD_EMAIL_ENABLED", raising=False)
    monkeypatch.setenv("CRMTG_BLOCK_US_COLD_WA", "1")
    conn = connect(tmp_path / "paid_stars_us_wa_block.db")
    init_db(conn)
    try:
        # Case 1: US +1 phone + email (no x_handle) -> NO whatsapp, gets messenger_bridge_enrichment + email_backlog
        for idx, us_phone in enumerate(
            ("+14155550199", "+1 (212) 555-0144", "14155550198", "0014155550197"),
            start=1,
        ):
            lid = _seed_lead(
                conn,
                name=f"US Founder {idx}",
                company=f"USBrand{idx}",
                email=f"founder{idx}@usbrand.io",
                phone=us_phone,
            )
            res = _enqueue_paid_stars_multichannel_fallback(
                conn,
                {
                    "id": 200 + idx,
                    "lead_id": lid,
                    "username": f"us_tg_{idx}",
                    "name": f"US Founder {idx}",
                    "company": f"USBrand{idx}",
                    "phone": us_phone,
                    "email": f"founder{idx}@usbrand.io",
                },
                stars_amount=50,
            )
            assert res["rerouted"] is True
            assert "whatsapp" not in res["fallback_channels"]
            assert res["fallback_channels"] == [
                "messenger_bridge_enrichment",
                "email_backlog",
            ]
            assert res["warmbly"] == {
                "skipped": True,
                "reason": "cold_email_disabled",
                "backlog": "email_backlog",
            }

        # Case 2: US +1 phone + x_handle + email -> x_dm + email_backlog (never whatsapp)
        lid_us_x = _seed_lead(
            conn,
            name="US X Founder",
            company="USXBrand",
            email="ceo@usxbrand.io",
            phone="+14155550100",
        )
        res_us_x = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 210,
                "lead_id": lid_us_x,
                "username": "us_x_tg",
                "phone": "+14155550100",
                "email": "ceo@usxbrand.io",
                "extra_json": json.dumps({"x_handle": "us_x_founder"}),
            },
            stars_amount=25,
        )
        assert "whatsapp" not in res_us_x["fallback_channels"]
        assert res_us_x["fallback_channels"] == ["x_dm", "email_backlog"]

        # Case 3: US +1 phone only (no email, no x_handle) -> multichannel_research (never whatsapp)
        lid_us_only = _seed_lead(
            conn,
            name="US Phone Only",
            company="USPhoneCo",
            phone="+13105550199",
        )
        res_us_only = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 211,
                "lead_id": lid_us_only,
                "username": "us_only_tg",
                "phone": "+13105550199",
            },
            stars_amount=25,
        )
        assert "whatsapp" not in res_us_only["fallback_channels"]
        assert res_us_only["fallback_channels"] == ["multichannel_research"]

        # Case 4: Non-US UK phone + email -> whatsapp + email_backlog
        lid_uk = _seed_lead(
            conn,
            name="UK Founder",
            company="UKBrand",
            email="founder@ukbrand.co.uk",
            phone="+447700900111",
        )
        res_uk = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 212,
                "lead_id": lid_uk,
                "username": "uk_tg",
                "phone": "+447700900111",
                "email": "founder@ukbrand.co.uk",
            },
            stars_amount=25,
        )
        assert res_uk["fallback_channels"] == ["whatsapp", "email_backlog"]

        # Case 5: Default unblocked WAHA mode (CRMTG_BLOCK_US_COLD_WA unset) allows US +1 whatsapp fallback
        monkeypatch.delenv("CRMTG_BLOCK_US_COLD_WA", raising=False)
        lid_us_open = _seed_lead(
            conn,
            name="US Open Founder",
            company="USOpenCo",
            email="open@usopenco.io",
            phone="+14155550191",
        )
        res_us_open = _enqueue_paid_stars_multichannel_fallback(
            conn,
            {
                "id": 213,
                "lead_id": lid_us_open,
                "username": "us_open_tg",
                "phone": "+14155550191",
                "email": "open@usopenco.io",
            },
            stars_amount=25,
        )
        assert res_us_open["fallback_channels"] == ["whatsapp", "email_backlog"]
    finally:
        conn.close()
