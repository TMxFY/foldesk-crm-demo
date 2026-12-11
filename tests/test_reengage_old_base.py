from __future__ import annotations

import ast
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from app.db import connect, init_db, utc_now
from app.funnel_analytics import ensure_funnel_columns
from leadgen import reengage_old_base as mod
from leadgen.greeting_names import resolve_greeting_first_name, validate_greeting
from leadgen.outreach_copy import check_copy_language


def _make_db(tmp_path: Path, *, with_funnel_cols: bool = True) -> Path:
    db_path = tmp_path / "crm.db"
    conn = connect(db_path)
    try:
        init_db(conn)
        if with_funnel_cols:
            ensure_funnel_columns(conn)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _seed_account(
    conn,
    *,
    account_id: int,
    phone: str,
    username: str,
    status: str = "connected",
    health: str = "active",
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at, health, updated_at, provider
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'telegram')
        """,
        (
            account_id,
            phone,
            f"data/sessions/test_{account_id}.session",
            status,
            700000 + account_id,
            username,
            f"Acc {account_id}",
            now,
            health,
            now,
        ),
    )


def _seed_campaign(
    conn,
    *,
    campaign_id: int,
    name: str,
    status: str = "paused",
    segment: str = "b2b",
    leadgen_sources_json: str = "[]",
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO campaigns (
            id, name, daily_limit, status, leadgen_enabled, leadgen_daily_quota,
            leadgen_sources_json, segment, language, copy_profile, created_at, updated_at
        ) VALUES (?, ?, 20, ?, 0, 0, ?, ?, 'en', 'default', ?, ?)
        """,
        (campaign_id, name, status, leadgen_sources_json, segment, now, now),
    )


def _seed_lead(
    conn,
    *,
    lead_id: int,
    username: str | None = None,
    name: str | None = None,
    phone: str | None = None,
    niche: str | None = None,
    url: str | None = None,
    note: str | None = None,
    telegram_user_id: int | None = None,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO leads (
            id, telegram_user_id, username, name, phone, status,
            note, created_at, updated_at, url, niche
        ) VALUES (?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?)
        """,
        (lead_id, telegram_user_id, username, name, phone, note, now, now, url, niche),
    )


def _seed_recipient(
    conn,
    *,
    rec_id: int,
    campaign_id: int,
    lead_id: int | None = None,
    assigned_account_id: int | None = None,
    sent_account_id: int | None = None,
    telegram_user_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
    phone: str | None = None,
    company: str | None = None,
    website: str | None = None,
    category: str | None = None,
    their_angle: str | None = None,
    hook: str | None = None,
    note: str | None = None,
    current_step: int = 0,
    status: str = "pending",
    last_sent_at: str | None = None,
    error_text: str | None = None,
    read_at: str | None = None,
    extra_json: str | None = None,
) -> None:
    now = utc_now()
    cols = mod._table_columns(conn, "campaign_recipients")
    if "read_at" in cols:
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                id, campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, phone, company, note, website,
                category, their_angle, hook, extra_json, current_step, status, last_sent_at,
                error_text, read_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec_id,
                campaign_id,
                lead_id,
                assigned_account_id,
                sent_account_id,
                telegram_user_id,
                username,
                name,
                phone,
                company,
                note,
                website,
                category,
                their_angle,
                hook,
                extra_json,
                current_step,
                status,
                last_sent_at,
                error_text,
                read_at,
                now,
                now,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaign_recipients (
                id, campaign_id, lead_id, assigned_account_id, sent_account_id,
                telegram_user_id, username, name, phone, company, note, website,
                category, their_angle, hook, extra_json, current_step, status, last_sent_at,
                error_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec_id,
                campaign_id,
                lead_id,
                assigned_account_id,
                sent_account_id,
                telegram_user_id,
                username,
                name,
                phone,
                company,
                note,
                website,
                category,
                their_angle,
                hook,
                extra_json,
                current_step,
                status,
                last_sent_at,
                error_text,
                now,
                now,
            ),
        )


def _seed_dialog(
    conn,
    *,
    dialog_id: int,
    account_id: int,
    peer_id: int,
    username: str | None,
    lead_id: int | None = None,
    phone: str | None = None,
    read_outbox_max_id: int = 0,
    last_from_peer: int = 0,
) -> None:
    now = utc_now()
    cols = mod._table_columns(conn, "dialogs")
    if "read_outbox_max_id" in cols:
        conn.execute(
            """
            INSERT INTO dialogs (
                id, account_id, peer_type, peer_id, username, title,
                lead_id, phone, last_from_peer, read_outbox_max_id, last_message_at, created_at, updated_at
            ) VALUES (?, ?, 'user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dialog_id,
                account_id,
                peer_id,
                username,
                username or f"Peer {peer_id}",
                lead_id,
                phone,
                last_from_peer,
                read_outbox_max_id,
                now,
                now,
                now,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO dialogs (
                id, account_id, peer_type, peer_id, username, title,
                lead_id, phone, last_from_peer, last_message_at, created_at, updated_at
            ) VALUES (?, ?, 'user', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dialog_id,
                account_id,
                peer_id,
                username,
                username or f"Peer {peer_id}",
                lead_id,
                phone,
                last_from_peer,
                now,
                now,
                now,
            ),
        )


def _seed_message(
    conn,
    *,
    dialog_id: int,
    telegram_message_id: int,
    direction: str,
    text: str,
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO messages (
            dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (dialog_id, telegram_message_id, direction, text, now, now, now),
    )


@contextmanager
def _mock_crm_server(
    db_path: Path | None = None,
    *,
    rate_limit_after_n_deletes: int | None = None,
    rate_limit_status: int = 429,
    rate_limit_detail: str = "FloodWait 120s",
    require_auth: bool = True,
    mutate_db_on_delete: bool = True,
):
    recorded: dict[str, Any] = {
        "logins": [],
        "syncs": [],
        "deletes": [],
        "user_agents": [],
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _send_json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not require_auth:
                return True
            auth = self.headers.get("Authorization", "")
            tok = self.headers.get("X-Foldesk-Token", "")
            cookie = self.headers.get("Cookie", "")
            return (
                auth == "Bearer test-session-token"
                or tok == "test-session-token"
                or "foldesk_auth=test-session-token" in cookie
            )

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            data = json.loads(body or "{}")
            ua = self.headers.get("User-Agent", "")
            with lock:
                recorded["user_agents"].append(ua)
            if "python-requests" in ua.lower() or "python-urllib" in ua.lower():
                self._send_json(403, {"detail": "Blocked UA"})
                return

            if self.path == "/api/auth/login":
                with lock:
                    recorded["logins"].append(data)
                if data.get("username") == "tim" and data.get("password") == "secret-pw":
                    self._send_json(
                        200,
                        {"ok": True, "authenticated": True, "token": "test-session-token"},
                        headers={"Set-Cookie": "foldesk_auth=test-session-token; Path=/"},
                    )
                else:
                    self._send_json(401, {"detail": "Bad credentials"})
                return

            if not self._check_auth():
                self._send_json(401, {"detail": "Unauthorized"})
                return

            if self.path == "/api/inbox/sync":
                with lock:
                    recorded["syncs"].append(data)
                self._send_json(200, {"synced": 2, "dialogs": []})
                return

            self._send_json(404, {"detail": "Not found"})

        def do_DELETE(self) -> None:
            ua = self.headers.get("User-Agent", "")
            with lock:
                recorded["user_agents"].append(ua)
            if "python-requests" in ua.lower() or "python-urllib" in ua.lower():
                self._send_json(403, {"detail": "Blocked UA"})
                return
            if not self._check_auth():
                self._send_json(401, {"detail": "Unauthorized"})
                return

            path_only, _, query = self.path.partition("?")
            parts = path_only.strip("/").split("/")
            # api/dialogs/{dialog_id}/messages/{msg_id}
            if len(parts) == 5 and parts[:2] == ["api", "dialogs"] and parts[3] == "messages":
                did = int(parts[2])
                mid = int(parts[4])
                with lock:
                    recorded["deletes"].append({"dialog_id": did, "msg_id": mid, "query": query})
                    del_idx = len(recorded["deletes"])
                if rate_limit_after_n_deletes is not None and del_idx >= rate_limit_after_n_deletes:
                    self._send_json(rate_limit_status, {"detail": rate_limit_detail})
                    return
                if mutate_db_on_delete and db_path is not None:
                    c = connect(db_path)
                    try:
                        c.execute(
                            "UPDATE messages SET deleted_at = ?, deleted_by = 'mock', updated_at = ? "
                            "WHERE dialog_id = ? AND telegram_message_id = ?",
                            (utc_now(), utc_now(), did, mid),
                        )
                        c.commit()
                    finally:
                        c.close()
                self._send_json(200, {"ok": True, "dialog_id": did, "telegram_message_id": mid})
                return
            self._send_json(404, {"detail": "Not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", recorded
    finally:
        server.shutdown()
        server.server_close()


def test_five_buckets_and_ofm_exclusion(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path, with_funnel_cols=True)
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="sender_active", status="connected", health="active")
        _seed_account(conn, account_id=2, phone="+447900445566", username="sender_banned", status="error", health="banned")

        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        _seed_campaign(conn, campaign_id=22, name="Whales Legacy")
        _seed_campaign(conn, campaign_id=23, name="Founders Old")
        _seed_campaign(conn, campaign_id=24, name="SoftUGC — OFM (TG)", segment="ofm", leadgen_sources_json='["ofm_groups"]')

        # 1. skip_replied (by incoming message even though status='in_progress')
        _seed_lead(conn, lead_id=101, username="replied_in_msg", name="Ivan", niche="SaaS")
        _seed_recipient(
            conn, rec_id=1, campaign_id=5, lead_id=101, sent_account_id=1,
            telegram_user_id=1001, username="replied_in_msg", name="Ivan",
            company="RepliedApp", website="https://repliedapp.io",
            their_angle="SaaS analytics tool", current_step=1, status="in_progress",
            last_sent_at="2026-10-01T10:00:00",
        )
        _seed_dialog(conn, dialog_id=101, account_id=1, peer_id=1001, username="replied_in_msg", lead_id=101, read_outbox_max_id=10)
        _seed_message(conn, dialog_id=101, telegram_message_id=10, direction="out", text="Hello")
        _seed_message(conn, dialog_id=101, telegram_message_id=11, direction="in", text="Tell me more")

        # 2a. skip_read via read_outbox_max_id >= max_out_tg_id
        _seed_lead(conn, lead_id=102, username="read_outbox_lead", name="Max", niche="E-com / D2C")
        _seed_recipient(
            conn, rec_id=2, campaign_id=5, lead_id=102, sent_account_id=1,
            telegram_user_id=1002, username="read_outbox_lead", name="Max",
            company="ReadStore", website="https://readstore.com",
            their_angle="D2C e-commerce store", current_step=1, status="completed",
            last_sent_at="2026-10-01T10:00:00",
        )
        _seed_dialog(conn, dialog_id=102, account_id=1, peer_id=1002, username="read_outbox_lead", lead_id=102, read_outbox_max_id=55)
        _seed_message(conn, dialog_id=102, telegram_message_id=55, direction="out", text="Old cold pitch")

        # 2b. skip_read via cr.read_at IS NOT NULL
        _seed_recipient(
            conn, rec_id=3, campaign_id=22, lead_id=None, sent_account_id=1,
            telegram_user_id=1003, username="read_at_lead", name="Sam",
            company="ReadAtLabs", website="https://readat.io",
            their_angle="AI SaaS platform", current_step=1, status="completed",
            last_sent_at="2026-10-01T10:00:00", read_at="2026-10-02T12:00:00",
        )

        # 3a. unread_sent_candidate (active connected account, partially read: 100 read, 105 unread)
        _seed_lead(conn, lead_id=104, username="fmcpay_lead", name="James Harden", niche="CEX / биржа")
        _seed_recipient(
            conn, rec_id=4, campaign_id=5, lead_id=104, sent_account_id=1,
            telegram_user_id=1004, username="fmcpay_lead", name="James Harden",
            company="FMCPAY", website="https://fmcpay.com", category="CEX / биржа",
            their_angle="Crypto exchange FMCPAY, token listings and growth",
            current_step=2, status="completed", last_sent_at="2026-10-01T10:00:00",
        )
        _seed_dialog(conn, dialog_id=104, account_id=1, peer_id=1004, username="fmcpay_lead", lead_id=104, read_outbox_max_id=100)
        _seed_message(conn, dialog_id=104, telegram_message_id=100, direction="out", text="Step 1")
        _seed_message(conn, dialog_id=104, telegram_message_id=105, direction="out", text="Step 2")

        # 3b. unread_sent_candidate on banned account -> revoke_eligible=False
        _seed_recipient(
            conn, rec_id=5, campaign_id=22, lead_id=None, sent_account_id=2,
            telegram_user_id=1005, username="goodstore_banned", name="Max",
            company="Good Store", category="E-com / D2C",
            their_angle="D2C ecommerce store selling wellness products",
            current_step=1, status="completed", last_sent_at="2026-10-01T10:00:00",
        )
        _seed_dialog(conn, dialog_id=105, account_id=2, peer_id=1005, username="goodstore_banned", read_outbox_max_id=0)
        _seed_message(conn, dialog_id=105, telegram_message_id=205, direction="out", text="Old pitch")

        # 4. never_sent_candidate (step0 failed with regional block + phone WA fallback)
        _seed_recipient(
            conn, rec_id=6, campaign_id=23, lead_id=None, assigned_account_id=1,
            telegram_user_id=1006, username="genora_founder", name="Alex",
            phone="+14155550199", company="Genora AI", website="",
            category="SaaS / AI app",
            their_angle="AI video platform for {{product.brand}}",
            hook="Grow {{product.brand}} daily",
            current_step=0, status="failed", last_sent_at=None,
            error_text="Telegram отклонил холодный контакт со всех аккаунтов (региональное ограничение)",
        )

        # 5. skip_unverifiable_no_contact
        _seed_recipient(
            conn, rec_id=7, campaign_id=5, lead_id=None,
            telegram_user_id=None, username=None, phone=None,
            name="Ghost", company="NoContactCorp", their_angle="SaaS app",
            current_step=0, status="pending", last_sent_at=None,
        )

        # 6. OFM campaign recipient (must NEVER be scanned or included)
        _seed_recipient(
            conn, rec_id=8, campaign_id=24, lead_id=None, sent_account_id=1,
            telegram_user_id=1008, username="ofm_excluded", name="OFM Boss",
            company="Model Agency", their_angle="Founder at SaaS & OFM",
            current_step=0, status="pending", last_sent_at=None,
        )
        conn.commit()
    finally:
        conn.close()

    report = mod.run_reengage_old_base(
        db_path=db_path,
        campaign_ids=(5, 22, 23, 24),
        apply=False,
    )

    assert [c["campaign_id"] for c in report["skipped_ofm_campaigns"]] == [24]
    assert report["bucket_totals"] == {
        "skip_replied": 1,
        "skip_read": 2,
        "skip_unverifiable_no_contact": 1,
        "never_sent_candidate": 1,
        "unread_sent_candidate": 2,
    }

    unread_items = {x["recipient_id"]: x for x in report["qualified_unread_to_revoke"]}
    assert set(unread_items) == {4, 5}
    assert unread_items[4]["revoke_eligible"] is True
    assert unread_items[4]["dialog_id"] == 104
    assert unread_items[4]["account_id"] == 1
    assert unread_items[4]["msg_ids"] == [105]  # msg 100 was read, never included!
    assert unread_items[4]["tier"] == "tier1_whale"

    assert unread_items[5]["revoke_eligible"] is False  # banned account

    never_items = {x["recipient_id"]: x for x in report["qualified_never_sent"]}
    assert set(never_items) == {6}
    assert never_items[6]["retry_strategy"] == "non_ru_active_or_wa"
    assert never_items[6]["wa_url"] == "https://wa.me/14155550199"
    assert "{{" not in never_items[6]["step1_text"]
    assert "Genora AI" in never_items[6]["step1_text"]


def test_garbage_rejection_and_real_cases_without_url(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path, with_funnel_cols=False)
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")

        junk_profiles = [
            # 3 Anti-ICP
            (10, "ofm_va", "Kate", "OFM Studio", "", "OFM", "OnlyFans VA / chatter looking for model account manager role"),
            (11, "nigeria_fl", "Chidi", "Creative", "", "SMM", "Lagos Nigeria freelance video editor & SMM, open to work"),
            (12, "revshare_only", "Solo Dev", "DevApp", "", "SaaS", "Solo dev building app, rev-share only, no fixed fee"),
            # 7 calibration False Positives
            (13, "ilyasmart", "IlyaSmart", "Serbinovy Consulting", "", "Consulting", "Founder and Product Creator in Serbinovy Consulting https://t.me/serbinovy"),
            (14, "veronikabirman", "Veronika", "thebigocean.group", "", "Tourism", "Owner & CEO of thebigocean.group : tourism, Maldives, yacht charters, MICE"),
            (15, "denyamsk", "Denis", "Relocation Spain", "", "Consulting", "Expert in Startup Relocation to Spain (DM me) | Ex-Startup Founder | AI! Agents!"),
            (16, "desanji", "Vladimir", "", "", "Education", "Обучение по нейросетям 2026 | пользоваться нейронками научу"),
            (17, "maker38", "Dmitry", "", "", "Consulting", "Канал Дмитрия Комкова о росте без хаоса"),
            (18, "myselfkushal", "Kushal", "Piyo", "https://piyo.poko.video", "TTS", "Your FREE TTS ALWAYS! To be paid by sponsors!"),
            (19, "josephangelox", "Joseph", "NodeTheory", "https://nodetheory.io", "Infra", "Building NodeTheory.io | Remote iPhone rental"),
            # Additional non-ICP (VC / freelancer / dev)
            (20, "vc_guy", "Mark", "Alpha Ventures", "", "VC", "Early stage VC investor funding crypto teams"),
        ]
        for rid, uname, name, comp, site, cat, angle in junk_profiles:
            _seed_recipient(
                conn, rec_id=rid, campaign_id=5, username=uname, name=name,
                company=comp, website=site, category=cat, their_angle=angle,
                current_step=0, status="pending", last_sent_at=None,
            )

        # Real cases WITHOUT website URL (classic База Все2 style) + RU & Agency
        real_profiles = [
            (30, "fmcpay_nourl", "James Harden", "FMCPAY", "", "CEX / биржа", "Crypto exchange FMCPAY, spot trading and listings", ""),
            (31, "goodstore_nourl", "Max", "Good Store", "", "E-com / D2C", "D2C ecommerce store selling wellness products", ""),
            (32, "genora_nourl", "Alex", "Genora AI", "", "SaaS / AI app", "AI automation platform for {{product.brand}}", "Scale {{product.brand}} reels"),
            (33, "ru_founder", "Иван Петров", "ФинБот", "https://finbot.ru", "SaaS / AI app", "ИИ-сервис аналитики для бизнеса", ""),
            (34, "agency_en", "Sarah", "GrowthFlow Agency", "https://growthflow.io", "Agency", "Performance marketing agency scaling D2C brands", ""),
            (35, "agency_ru", "Антон", "X6 Agency", "", "Agency", "Трафик и маркетинг агентство для брендов", ""),
        ]
        for rid, uname, name, comp, site, cat, angle, hook in real_profiles:
            _seed_recipient(
                conn, rec_id=rid, campaign_id=5, username=uname, name=name,
                company=comp, website=site, category=cat, their_angle=angle, hook=hook,
                current_step=0, status="pending", last_sent_at=None,
            )
        conn.commit()
    finally:
        conn.close()

    report = mod.run_reengage_old_base(db_path=db_path, campaign_ids=(5,), apply=False)

    passed_ids = {x["recipient_id"] for x in report["qualified_never_sent"]}
    assert passed_ids == {30, 31, 32, 33, 34, 35}

    by_id = {x["recipient_id"]: x for x in report["qualified_never_sent"]}
    assert by_id[30]["copy_profile"] == "softugc_v3"
    assert by_id[31]["copy_profile"] == "softugc_v3"
    assert by_id[32]["copy_profile"] == "softugc_v3"
    assert by_id[33]["copy_profile"] == "softugc_v3_ru"
    assert by_id[34]["copy_profile"] == "softugc_v3"
    assert by_id[35]["copy_profile"] == "softugc_v3_ru"

    for rid, item in by_id.items():
        for txt in (item["step1_text"], item["step2_text"], item["step3_text"]):
            if not txt:
                continue
            assert "creatoros" not in txt.lower(), f"CreatorOS leaked for {rid}"
            assert "—" not in txt and "--" not in txt, f"Dash leaked for {rid}"
            assert "{{" not in txt and "}}" not in txt, f"Placeholder leaked for {rid}"
            ok_lang, reason = check_copy_language(txt, item["language"])
            assert ok_lang, f"Language error for {rid}: {reason}"

    assert report["rejection_reasons"]
    assert sum(report["rejection_reasons"].values()) == len(junk_profiles)


def test_dry_run_makes_zero_db_writes_and_zero_http_deletes(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    report_path = tmp_path / "out" / "dry_report.json"
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="acc1", status="connected", health="active")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
            (utc_now(),),
        )
        for idx in range(1, 7):
            _seed_recipient(
                conn,
                rec_id=idx,
                campaign_id=5,
                sent_account_id=1,
                telegram_user_id=5000 + idx,
                username=f"brand_{idx}",
                name="Alex",
                company=f"Brand{idx} AI",
                website=f"https://brand{idx}.ai",
                category="SaaS / AI app",
                their_angle="AI video SaaS for {{product.brand}}",
                current_step=1,
                status="completed",
                last_sent_at="2026-10-01T00:00:00",
            )
            _seed_dialog(conn, dialog_id=200 + idx, account_id=1, peer_id=5000 + idx, username=f"brand_{idx}")
            _seed_message(conn, dialog_id=200 + idx, telegram_message_id=900 + idx, direction="out", text="Old")
        conn.commit()
        before_camps = conn.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0]
        before_recs = conn.execute("SELECT COUNT(*) FROM campaign_recipients").fetchone()[0]
        before_msgs_del = conn.execute("SELECT COUNT(*) FROM messages WHERE deleted_at IS NOT NULL").fetchone()[0]
    finally:
        conn.close()

    with _mock_crm_server(db_path) as (base_url, recorded):
        exit_code = mod.main(
            [
                "--db",
                str(db_path),
                "--campaign-ids",
                "5",
                "--sync-inbox",
                "--base-url",
                base_url,
                "--username",
                "tim",
                "--password",
                "secret-pw",
                "--dry-run",
                "--report-out",
                str(report_path),
            ]
        )
        assert exit_code == 0

    assert len(recorded["logins"]) == 1
    assert len(recorded["syncs"]) == 1
    assert recorded["syncs"][0] == {"crm_only": True}
    assert recorded["deletes"] == []
    assert all(
        "python-requests" not in ua.lower() and "python-urllib" not in ua.lower()
        for ua in recorded["user_agents"]
    )

    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["mode"] == "dry_run"
    assert len(report["preview_samples"]) == 6  # 5..10 Rule 5 previews
    for sample in report["preview_samples"]:
        s1 = sample["step1_text"]
        assert "CreatorOS" not in s1
        assert "—" not in s1 and "--" not in s1
        assert "{{product.brand}}" not in s1

    conn_after = connect(db_path)
    try:
        assert conn_after.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0] == before_camps
        assert conn_after.execute("SELECT COUNT(*) FROM campaign_recipients").fetchone()[0] == before_recs
        assert conn_after.execute("SELECT COUNT(*) FROM messages WHERE deleted_at IS NOT NULL").fetchone()[0] == before_msgs_del
        assert (
            conn_after.execute(
                "SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_enabled'"
            ).fetchone()[0]
            == "0"
        )
    finally:
        conn_after.close()


def test_apply_revokes_only_qualified_unread_creates_paused_campaigns_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = _make_db(tmp_path)
    report_path = tmp_path / "apply_report.json"
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="active_acc", status="connected", health="active")
        _seed_account(conn, account_id=2, phone="+447900445566", username="dead_acc", status="error", health="banned")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
            (utc_now(),),
        )

        # 1. Qualified unread EN on active account -> MUST be revoked (msg 501) and enrolled in EN paused
        _seed_lead(conn, lead_id=1, username="fmcpay_boss", name="James Harden", niche="CEX / биржа")
        _seed_recipient(
            conn, rec_id=1, campaign_id=5, lead_id=1, sent_account_id=1,
            telegram_user_id=2001, username="fmcpay_boss", name="James Harden",
            company="FMCPAY", website="https://fmcpay.com", category="CEX / биржа",
            their_angle="Crypto exchange FMCPAY", current_step=1, status="completed",
            last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=301, account_id=1, peer_id=2001, username="fmcpay_boss", lead_id=1, read_outbox_max_id=0)
        _seed_message(conn, dialog_id=301, telegram_message_id=501, direction="out", text="Old CreatorOS msg")

        # 2. Qualified unread RU on active account -> MUST be revoked (msg 502) and enrolled in RU paused
        _seed_lead(conn, lead_id=2, username="ru_whale", name="Иван", niche="SaaS / AI app")
        _seed_recipient(
            conn, rec_id=2, campaign_id=5, lead_id=2, sent_account_id=1,
            telegram_user_id=2002, username="ru_whale", name="Иван",
            company="НейроСервис", website="https://neuroservice.ru", category="SaaS / AI app",
            their_angle="ИИ-платформа для автоматизации продаж", current_step=1, status="completed",
            last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=302, account_id=1, peer_id=2002, username="ru_whale", lead_id=2, read_outbox_max_id=0)
        _seed_message(conn, dialog_id=302, telegram_message_id=502, direction="out", text="Old RU msg")

        # 3. Read lead -> MUST NEVER be deleted or enrolled
        _seed_recipient(
            conn, rec_id=3, campaign_id=5, sent_account_id=1,
            telegram_user_id=2003, username="read_user", name="Bob",
            company="ReadCorp", website="https://readcorp.io", their_angle="SaaS tool",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=303, account_id=1, peer_id=2003, username="read_user", read_outbox_max_id=503)
        _seed_message(conn, dialog_id=303, telegram_message_id=503, direction="out", text="Read msg")

        # 4. Replied lead -> MUST NEVER be deleted or enrolled
        _seed_recipient(
            conn, rec_id=4, campaign_id=5, sent_account_id=1,
            telegram_user_id=2004, username="replied_user", name="Sue",
            company="RepliedCorp", website="https://repliedcorp.io", their_angle="SaaS tool",
            current_step=1, status="replied", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=304, account_id=1, peer_id=2004, username="replied_user", read_outbox_max_id=0)
        _seed_message(conn, dialog_id=304, telegram_message_id=504, direction="out", text="Pitch")
        _seed_message(conn, dialog_id=304, telegram_message_id=505, direction="in", text="Yes")

        # 5. Rejected Anti-ICP unread -> MUST NEVER be deleted or enrolled
        _seed_recipient(
            conn, rec_id=5, campaign_id=5, sent_account_id=1,
            telegram_user_id=2005, username="ofm_chatter", name="Kate",
            company="OFM", their_angle="OnlyFans VA chatter",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=305, account_id=1, peer_id=2005, username="ofm_chatter", read_outbox_max_id=0)
        _seed_message(conn, dialog_id=305, telegram_message_id=506, direction="out", text="Old msg")

        # 6. Unread on dead/banned account -> NOT revoked via HTTP, enrolled in EN paused
        _seed_recipient(
            conn, rec_id=6, campaign_id=5, sent_account_id=2,
            telegram_user_id=2006, username="good_store_owner", name="Max",
            company="Good Store", category="E-com / D2C",
            their_angle="D2C ecommerce store", current_step=1, status="completed",
            last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(conn, dialog_id=306, account_id=2, peer_id=2006, username="good_store_owner", read_outbox_max_id=0)
        _seed_message(conn, dialog_id=306, telegram_message_id=507, direction="out", text="Old msg")

        # 7. Never sent Genora AI -> enrolled in EN paused without {{product.brand}}
        _seed_recipient(
            conn, rec_id=7, campaign_id=5,
            telegram_user_id=2007, username="genora_ai", name="Alex",
            company="Genora AI", category="SaaS / AI app",
            their_angle="AI productivity platform for {{product.brand}}",
            current_step=0, status="failed", error_text="can't write",
        )
        conn.commit()
    finally:
        conn.close()

    with _mock_crm_server(db_path) as (base_url, recorded):
        rc1 = mod.main(
            [
                "--db", str(db_path), "--campaign-ids", "5",
                "--apply", "--base-url", base_url,
                "--username", "tim", "--password", "secret-pw",
                "--delete-delay", "0", "--report-out", str(report_path),
            ]
        )
        assert rc1 == 0
        deletes_run1 = list(recorded["deletes"])
        assert [(d["dialog_id"], d["msg_id"]) for d in deletes_run1] == [(301, 501), (302, 502)]
        assert all(d["query"] == "revoke=1" for d in deletes_run1)

        # Repeat --apply: 0 new deletes and 0 duplicates
        rc2 = mod.main(
            [
                "--db", str(db_path), "--campaign-ids", "5",
                "--apply", "--base-url", base_url,
                "--username", "tim", "--password", "secret-pw",
                "--delete-delay", "0", "--report-out", str(report_path),
            ]
        )
        assert rc2 == 0
        assert len(recorded["deletes"]) == 2

    conn_chk = connect(db_path)
    try:
        camp_en = conn_chk.execute(
            "SELECT id, status FROM campaigns WHERE name = ?", (mod.TARGET_CAMPAIGN_EN,)
        ).fetchone()
        camp_ru = conn_chk.execute(
            "SELECT id, status FROM campaigns WHERE name = ?", (mod.TARGET_CAMPAIGN_RU,)
        ).fetchone()
        assert camp_en is not None and camp_en["status"] == "paused"
        assert camp_ru is not None and camp_ru["status"] == "paused"

        en_rows = conn_chk.execute(
            "SELECT username, current_step, status, step1_text FROM campaign_recipients WHERE campaign_id = ? ORDER BY id",
            (camp_en["id"],),
        ).fetchall()
        ru_rows = conn_chk.execute(
            "SELECT username, current_step, status, step1_text FROM campaign_recipients WHERE campaign_id = ? ORDER BY id",
            (camp_ru["id"],),
        ).fetchall()

        assert [r["username"] for r in en_rows] == ["fmcpay_boss", "good_store_owner", "genora_ai"]
        assert [r["username"] for r in ru_rows] == ["ru_whale"]
        for r in list(en_rows) + list(ru_rows):
            assert r["current_step"] == 0
            assert r["status"] == "pending"
            assert "CreatorOS" not in r["step1_text"]
            assert "—" not in r["step1_text"] and "--" not in r["step1_text"]
            assert "{{" not in r["step1_text"]

        assert (
            conn_chk.execute(
                "SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_enabled'"
            ).fetchone()[0]
            == "0"
        )
    finally:
        conn_chk.close()


def test_apply_stops_immediately_on_429_floodwait(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="active_acc", status="connected", health="active")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        for idx in (1, 2, 3):
            _seed_recipient(
                conn, rec_id=idx, campaign_id=5, sent_account_id=1,
                telegram_user_id=3000 + idx, username=f"whale_{idx}", name="Founder",
                company=f"Whale{idx}", website=f"https://whale{idx}.io",
                category="SaaS / AI app", their_angle="B2B SaaS platform",
                current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
            )
            _seed_dialog(conn, dialog_id=400 + idx, account_id=1, peer_id=3000 + idx, username=f"whale_{idx}", read_outbox_max_id=0)
            _seed_message(conn, dialog_id=400 + idx, telegram_message_id=700 + idx, direction="out", text="Old")
        conn.commit()
    finally:
        conn.close()

    with _mock_crm_server(db_path, rate_limit_after_n_deletes=2) as (base_url, recorded):
        report = mod.run_reengage_old_base(
            db_path=db_path,
            campaign_ids=(5,),
            apply=True,
            base_url=base_url,
            username="tim",
            password="secret-pw",
            delete_delay=0.0,
        )

    assert len(recorded["deletes"]) == 2
    assert report["apply_results"]["stopped_on_rate_limit"] is True
    assert report["apply_results"]["revoked_count"] == 1
    assert report["apply_results"]["skipped_unrevoked"] == 2
    assert report["apply_results"]["inserted_en"] == 1


def test_apply_stops_immediately_on_telethon_400_wait_required(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="active_acc", status="connected", health="active")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        for idx in (1, 2, 3):
            _seed_recipient(
                conn, rec_id=idx, campaign_id=5, sent_account_id=1,
                telegram_user_id=3100 + idx, username=f"tele_wait_{idx}", name="Founder",
                company=f"TeleWait{idx}", website=f"https://telewait{idx}.io",
                category="SaaS / AI app", their_angle="B2B SaaS platform",
                current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
            )
            _seed_dialog(conn, dialog_id=500 + idx, account_id=1, peer_id=3100 + idx, username=f"tele_wait_{idx}", read_outbox_max_id=0)
            _seed_message(conn, dialog_id=500 + idx, telegram_message_id=800 + idx, direction="out", text="Old")
        conn.commit()
    finally:
        conn.close()

    with _mock_crm_server(
        db_path,
        rate_limit_after_n_deletes=2,
        rate_limit_status=400,
        rate_limit_detail="A wait of 120 seconds is required (caused by NoneType)",
    ) as (base_url, recorded):
        report = mod.run_reengage_old_base(
            db_path=db_path,
            campaign_ids=(5,),
            apply=True,
            base_url=base_url,
            username="tim",
            password="secret-pw",
            delete_delay=0.0,
        )

    assert len(recorded["deletes"]) == 2
    assert report["apply_results"]["stopped_on_rate_limit"] is True
    assert "A wait of 120 seconds is required" in (report["apply_results"]["stop_reason"] or "")
    assert report["apply_results"]["revoked_count"] == 1
    assert report["apply_results"]["skipped_unrevoked"] == 2
    assert report["apply_results"]["inserted_en"] == 1


def test_skip_replied_on_last_from_peer_with_empty_messages(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="active_acc", status="connected", health="active")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")

        # Dialog has last_from_peer=1 and ZERO rows in messages -> MUST be skip_replied
        _seed_recipient(
            conn, rec_id=1, campaign_id=5, sent_account_id=1,
            telegram_user_id=4101, username="peer_replied_no_msgs", name="Alex",
            company="PeerApp", website="https://peerapp.io",
            category="SaaS / AI app", their_angle="B2B SaaS platform",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(
            conn, dialog_id=601, account_id=1, peer_id=4101,
            username="peer_replied_no_msgs", read_outbox_max_id=0, last_from_peer=1,
        )

        # Dialog has last_from_peer=0 and an unread outgoing message -> unread_sent_candidate
        _seed_recipient(
            conn, rec_id=2, campaign_id=5, sent_account_id=1,
            telegram_user_id=4102, username="peer_unread_out", name="Sam",
            company="UnreadApp", website="https://unreadapp.io",
            category="SaaS / AI app", their_angle="B2B SaaS platform",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(
            conn, dialog_id=602, account_id=1, peer_id=4102,
            username="peer_unread_out", read_outbox_max_id=0, last_from_peer=0,
        )
        _seed_message(conn, dialog_id=602, telegram_message_id=9102, direction="out", text="Old")
        conn.commit()
    finally:
        conn.close()

    with _mock_crm_server(db_path) as (base_url, recorded):
        report = mod.run_reengage_old_base(
            db_path=db_path,
            campaign_ids=(5,),
            apply=True,
            base_url=base_url,
            username="tim",
            password="secret-pw",
            delete_delay=0.0,
        )

    assert report["bucket_totals"]["skip_replied"] == 1
    assert report["bucket_totals"]["unread_sent_candidate"] == 1
    assert [(d["dialog_id"], d["msg_id"]) for d in recorded["deletes"]] == [(602, 9102)]
    assert report["apply_results"]["inserted_en"] == 1


def test_live_connected_account_without_dialog_or_msg_ids_is_not_re_enqueued(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="active_acc", status="connected", health="active")
        _seed_account(conn, account_id=2, phone="+447900445566", username="banned_acc", status="error", health="banned")
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")

        # 1. Live connected account, dialog exists with last_from_peer=0, but messages table empty -> msg_ids=[] -> DO NOT enqueue
        _seed_recipient(
            conn, rec_id=1, campaign_id=5, sent_account_id=1,
            telegram_user_id=5101, username="live_empty_msgs", name="Alex",
            company="EmptyMsgsAI", website="https://emptymsgs.ai",
            category="SaaS / AI app", their_angle="B2B SaaS platform",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        _seed_dialog(
            conn, dialog_id=701, account_id=1, peer_id=5101,
            username="live_empty_msgs", read_outbox_max_id=0, last_from_peer=0,
        )

        # 2. Live connected account, NO dialog row at all -> dialog_id=None -> DO NOT enqueue
        _seed_recipient(
            conn, rec_id=2, campaign_id=5, sent_account_id=1,
            telegram_user_id=5102, username="live_no_dialog", name="Bob",
            company="NoDialogAI", website="https://nodialog.ai",
            category="SaaS / AI app", their_angle="B2B SaaS platform",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )

        # 3. Dead/banned account, NO msg_ids -> physical revoke impossible -> MAY be enrolled separately
        _seed_recipient(
            conn, rec_id=3, campaign_id=5, sent_account_id=2,
            telegram_user_id=5103, username="dead_acc_no_msgs", name="Max",
            company="DeadAccStore", website="https://deadacc.store",
            category="E-com / D2C", their_angle="D2C ecommerce brand",
            current_step=1, status="completed", last_sent_at="2026-10-01T00:00:00",
        )
        conn.commit()
    finally:
        conn.close()

    with _mock_crm_server(db_path) as (base_url, recorded):
        report = mod.run_reengage_old_base(
            db_path=db_path,
            campaign_ids=(5,),
            apply=True,
            base_url=base_url,
            username="tim",
            password="secret-pw",
            delete_delay=0.0,
        )

    assert recorded["deletes"] == []
    by_rid = {x["recipient_id"]: x for x in report["qualified_unread_to_revoke"]}
    assert by_rid[1]["enqueue"] is False
    assert by_rid[1]["enqueue_block_reason"] == "skipped_unread_missing_msg_ids"
    assert by_rid[2]["enqueue"] is False
    assert by_rid[2]["enqueue_block_reason"] == "skipped_unread_missing_msg_ids"
    assert by_rid[3]["enqueue"] is True
    assert by_rid[3]["reengage_policy"] == "unrevokable_dead_or_deleted_account"

    assert report["qualified_breakdown"]["unread_missing_msg_ids"] == 2
    assert report["apply_results"]["skipped_unread_missing_msg_ids"] == 2
    assert report["apply_results"]["inserted_en"] == 1

    conn_chk = connect(db_path)
    try:
        camp_en = conn_chk.execute(
            "SELECT id FROM campaigns WHERE name = ?", (mod.TARGET_CAMPAIGN_EN,)
        ).fetchone()
        assert camp_en is not None
        enrolled = [
            r["username"]
            for r in conn_chk.execute(
                "SELECT username FROM campaign_recipients WHERE campaign_id = ?",
                (camp_en["id"],),
            ).fetchall()
        ]
        assert enrolled == ["dead_acc_no_msgs"]
    finally:
        conn_chk.close()


def test_real_fastapi_delete_endpoint_accepts_revoke_1(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from app.main import create_app

    class FakeDeleteGateway:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any, int, bool]] = []

        async def delete_message(self, session_path: str, peer: Any, msg_id: int, *, revoke: bool = True) -> None:
            self.calls.append((session_path, peer, int(msg_id), bool(revoke)))

    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    gw = FakeDeleteGateway()
    try:
        _seed_account(conn, account_id=1, phone="+447900112233", username="acc1", status="connected", health="active")
        _seed_dialog(conn, dialog_id=901, account_id=1, peer_id=8881, username="peer1", read_outbox_max_id=0)
        _seed_message(conn, dialog_id=901, telegram_message_id=4321, direction="out", text="Old text")
        conn.commit()

        app = create_app(conn=conn, gateway=gw)
        with TestClient(app) as client:
            resp_bad = client.delete("/api/dialogs/901/messages/4321?revoke=true")
            assert resp_bad.status_code == 422

            resp_ok = client.delete("/api/dialogs/901/messages/4321?revoke=1")
            assert resp_ok.status_code == 200
            body = resp_ok.json()
            assert body["ok"] is True
            assert body["revoke"] is True
            assert body["telegram_message_id"] == 4321
            assert len(gw.calls) == 1
            assert gw.calls[0][2] == 4321
            assert gw.calls[0][3] is True
    finally:
        conn.close()


def test_module_complies_with_static_gates() -> None:
    import re

    src_path = Path(mod.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    assert "PYTEST_CURRENT_TEST" not in src
    assert "_IN_TEST" not in src
    assert "sqlite3.connect(" not in src
    assert "app.runtime_context" not in src
    # Sacred Rule 1 (zero legacy brand literal anywhere in leadgen/reengage_old_base.py)
    forbidden_re = re.compile(r"\bCreator\s*OS\b|creatoros", re.IGNORECASE)
    for lineno, line in enumerate(src.splitlines(), start=1):
        assert not forbidden_re.search(line), f"Legacy brand literal found at line {lineno}: {line}"
    tree = ast.parse(src, filename=str(src_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "typesafe_leads" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert "typesafe_leads" not in str(node.module or "")
        elif isinstance(node, ast.ExceptHandler) and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")):
                pytest.fail(f"Bare except/pass found at line {node.lineno}")


def test_five_strict_anti_noise_rules_and_counters(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")

        # 1. empty_no_product_context (@meentechapi: no site, empty company/bio/product_desc, Russian CRM note)
        _seed_recipient(
            conn, rec_id=101, campaign_id=5, username="meentechapi", name="Meen",
            company="", website="", category="SaaS",
            their_angle="Основатель IT проекта, нужен трафик, уточнить детали продукта",
            extra_json=json.dumps({"bio": "", "product_desc": ""}),
        )
        # 1b. short company + bio < 15 alnum chars, no website
        _seed_recipient(
            conn, rec_id=102, campaign_id=5, username="empty_short", name="User",
            company="ShortCo", website="", category="SaaS",
            their_angle="Лид из чата, возможно SaaS, нужен трафик",
            extra_json=json.dumps({"bio": "hi", "product_desc": ""}),
        )

        # 2. github_pet_project (@nelsonjohn + gitlab + gist without commercial domain)
        _seed_recipient(
            conn, rec_id=103, campaign_id=5, username="nelsonjohn", name="Nelson John",
            company="NelsonTool", website="https://github.com/nelsonjohn/pet-ai",
            category="SaaS", their_angle="Founder building AI CLI tool",
        )
        _seed_recipient(
            conn, rec_id=104, campaign_id=5, username="gitlab_pet", name="Alex",
            company="GitlabApp", website="https://gitlab.com/team/tool",
            category="SaaS", their_angle="Founder building dev tool",
        )
        _seed_recipient(
            conn, rec_id=105, campaign_id=5, username="gist_pet", name="Sam",
            company="GistApp", website="", category="SaaS",
            their_angle="Founder", extra_json=json.dumps({"bio": "Check https://gist.github.com/sam/123"}),
        )

        # 3. non_decision_maker (@productive_target, @deniseur, RU dev)
        _seed_recipient(
            conn, rec_id=106, campaign_id=5, username="productive_target", name="Chris",
            company="AcmeSaaS", website="https://acmesaas.io", category="SaaS",
            their_angle="Product Manager at AcmeSaaS",
        )
        _seed_recipient(
            conn, rec_id=107, campaign_id=5, username="deniseur", name="Denis",
            company="DevCloud", website="https://devcloud.io", category="SaaS",
            their_angle="Fullstack developer & backend engineer",
        )
        _seed_recipient(
            conn, rec_id=108, campaign_id=5, username="pm_prodlead", name="Mia",
            company="FintechX", website="https://fintechx.io", category="Fintech",
            their_angle="PM and Prod Lead at FintechX",
        )
        _seed_recipient(
            conn, rec_id=109, campaign_id=5, username="ru_coder", name="Максим",
            company="СофтЛаб", website="https://softlab.ru", category="SaaS",
            their_angle="Разработчик и программист мобильных приложений",
        )

        # 4. hardware_infra_b2b (@jackagency + embedded IoT without B2C/SaaS/ecom/growth)
        _seed_recipient(
            conn, rec_id=110, campaign_id=5, username="jackagency", name="Jack",
            company="Jack Robotics", website="https://jackrobotics.io", category="Hardware",
            their_angle="Industrial automation, robotics & OTA firmware for PLC factories",
        )
        _seed_recipient(
            conn, rec_id=111, campaign_id=5, username="embedded_iot", name="Tom",
            company="SensorGrid", website="https://sensorgrid.io", category="Hardware",
            their_angle="Embedded IoT hardware & SCADA controllers for manufacturing",
        )

        # 5. Valid TG username & stub check + phone-only WA skipping
        _seed_recipient(
            conn, rec_id=112, campaign_id=5, username="LinkedIn", name="John",
            company="Avoca Systems", website="https://avoca.ai", category="SaaS",
            their_angle="AI SaaS workflow platform",
        )
        _seed_recipient(
            conn, rec_id=113, campaign_id=5, username="none", name="Bob",
            company="StubCorp", website="https://stubcorp.io", category="SaaS",
            their_angle="B2B SaaS platform",
        )
        _seed_recipient(
            conn, rec_id=114, campaign_id=5, username="123_invalid", name="Tim",
            company="BadHandle", website="https://badhandle.io", category="SaaS",
            their_angle="B2B SaaS platform",
        )
        _seed_recipient(
            conn, rec_id=115, campaign_id=5, username=None, telegram_user_id=None,
            phone="+14155550177", name="Elena", company="WaOnlyStore",
            website="https://waonlystore.com", category="E-com / D2C",
            their_angle="D2C wellness brand",
        )

        # Valid controls that MUST pass all 5 anti-noise rules
        _seed_recipient(
            conn, rec_id=201, campaign_id=5, username="real_gh_founder", name="Leo",
            company="RealProduct AI", website="https://realproduct.ai", category="SaaS",
            their_angle="Founder building AI app",
            extra_json=json.dumps({"bio": "Founder @ realproduct.ai | https://github.com/realproduct"}),
        )
        _seed_recipient(
            conn, rec_id=202, campaign_id=5, username="lpr_fullstack", name="Dan",
            company="BuildFast AI", website="https://buildfast.ai", category="SaaS",
            their_angle="Co-founder & fullstack developer at BuildFast AI",
        )
        _seed_recipient(
            conn, rec_id=203, campaign_id=5, username="consumer_iot", name="Maya",
            company="PulseRing", website="https://pulsering.co", category="E-com / D2C",
            their_angle="IoT hardware wearable + iOS consumer app, D2C Shopify wellness brand",
        )
        conn.commit()
    finally:
        conn.close()

    report = mod.run_reengage_old_base(db_path=db_path, campaign_ids=(5,), apply=False)
    passed_ids = {x["recipient_id"] for x in report["qualified_never_sent"]}
    assert passed_ids == {201, 202, 203}

    c = report["anti_noise_counters"]
    assert c["empty_no_product_context"] == 2
    assert c["github_pet_project"] == 3
    assert c["non_decision_maker"] == 4
    assert c["hardware_infra_b2b"] == 2
    assert c["invalid_tg_username"] == 3
    assert report["rejected_invalid_username"] == 3
    assert report["wa_only_skipped_tg"] == 1
    assert c["wa_only_skipped_tg"] == 1

    reasons = report["rejection_reasons"]
    assert reasons["rejected_anti_noise:empty_no_product_context"] == 2
    assert reasons["rejected_anti_noise:github_pet_project"] == 3
    assert reasons["rejected_anti_noise:non_decision_maker"] == 4
    assert reasons["rejected_anti_noise:hardware_infra_b2b"] == 2
    assert reasons["rejected_anti_noise:invalid_tg_username"] == 3
    assert reasons["rejected_anti_noise:wa_only_skipped_tg"] == 1


def test_language_detection_primary_identity_fields(tmp_path: Path) -> None:
    # Foreign companies with Russian CRM analyst notes in their_angle/our_angle/category -> MUST be EN
    assert (
        mod._detect_recipient_language(
            {
                "name": "James",
                "company": "FMCPAY",
                "website": "https://fmcpay.com",
                "category": "CEX / биржа",
                "their_angle": "Биржа FMCPAY. Листинги, маркетинг и партнёрки.",
                "our_angle": "Предложить трафик через короткие видео",
            }
        )
        == "en"
    )
    assert (
        mod._detect_recipient_language(
            {
                "username": "cryptoczr",
                "name": "",
                "company": "FWA Trade Club",
                "website": "",
                "their_angle": "Закрытый крипто-торговый клуб №1 в Азии/Китае (invite-only).",
                "our_angle": "Русская заметка аналитика",
            }
        )
        == "en"
    )
    assert (
        mod._detect_recipient_language(
            {
                "name": "",
                "company": "Avoca Systems",
                "website": "https://avocasystems.com",
                "their_angle": "Американский SaaS сервис, русская заметка",
            }
        )
        == "en"
    )
    assert (
        mod._detect_recipient_language(
            {
                "username": "josephinelee",
                "name": "Josephine Lee",
                "company": "Palette",
                "website": "https://palette.so",
                "their_angle": "AI продукт для дизайна, заметка на русском",
                "our_angle": "Наш угол на русском",
            }
        )
        == "en"
    )

    # RU signals from primary identity fields -> MUST be RU
    for tld_site in (
        "https://finbot.ru",
        "https://brand.su",
        "https://магазин.рф",
        "https://shop.by",
        "https://market.kz",
    ):
        assert mod._detect_recipient_language({"name": "Alex", "company": "Corp", "website": tld_site}) == "ru"

    assert mod._detect_recipient_language({"name": "Иван Петров", "company": "Acme", "website": "https://acme.io"}) == "ru"
    assert mod._detect_recipient_language({"name": "Alex", "company": "НейроСервис", "website": ""}) == "ru"
    assert mod._detect_recipient_language({"name": "Alex", "company": "Acme", "bio": "Строю сервис для брендов"}) == "ru"
    assert mod._detect_recipient_language({"name": "Alex", "company": "Acme", "live_tg_bio": "Основатель AI-платформы"}) == "ru"
    assert mod._detect_recipient_language({"name": "Alex", "company": "Acme", "live_site_title": "Платформа для роста продаж"}) == "ru"

    # Fallback to CRM notes only when ALL primary identity fields are empty
    assert (
        mod._detect_recipient_language(
            {
                "name": "",
                "company": "",
                "website": "",
                "bio": "",
                "their_angle": "Российский бренд косметики",
            }
        )
        == "ru"
    )


def test_verify_live_tg_site_and_post_live_checks(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")

        cases = [
            (1, "dead_handle", "Alex", "DeadCo", "https://deadco.io", "AI SaaS platform", None),
            (2, "helper_app", "Helper", "BotCo", "https://botco.io", "AI SaaS platform", None),
            (3, "news_chan", "News", "ChanCo", "https://chanco.io", "AI SaaS platform", None),
            (4, "turned_ofm", "Kate", "ModelApp", "https://modelapp.io", "SaaS platform", None),
            (5, "turned_dev", "Den", "DevApp", "https://devapp.io", "Founder of DevApp SaaS", None),
            (6, "turned_empty", "Meen", "Meen", "", "Основатель крипто-проекта, уточнить продукт", json.dumps({"bio": "Old cached bio about Crypto exchange SaaS"})),
            (7, "dead_site_404", "Bob", "GoneApp", "https://goneapp.io", "AI SaaS platform", None),
            (8, "parked_site", "Sue", "ParkedApp", "https://parkedapp.io", "AI SaaS platform", None),
            (9, "high_intent_down", "Max", "UrgentApp", "https://urgentapp.io", "AI SaaS platform", json.dumps({"intent_priority": "high"})),
            (10, "real_en_live", "James", "FMCPAY", "https://fmcpay.com", "Биржа FMCPAY, русская заметка", None),
            (11, "switched_ru_live", "Alex", "GlobalApp", "https://globalapp.io", "SaaS platform", None),
        ]
        for rid, uname, name, comp, site, angle, extra in cases:
            _seed_recipient(
                conn, rec_id=rid, campaign_id=5, username=uname, name=name,
                company=comp, website=site, category="SaaS / AI app",
                their_angle=angle, extra_json=extra,
            )
        conn.commit()
    finally:
        conn.close()

    tme_map = {
        "dead_handle": {"handle": "dead_handle", "kind": "missing", "title": "", "bio": ""},
        "helper_app": {"handle": "helper_app", "kind": "bot", "title": "Bot", "bio": "Bot"},
        "news_chan": {"handle": "news_chan", "kind": "channel", "title": "News", "bio": "Channel", "subscribers": 500},
        "turned_ofm": {"handle": "turned_ofm", "kind": "user", "title": "Kate", "bio": "OnlyFans model agency VA"},
        "turned_dev": {"handle": "turned_dev", "kind": "user", "title": "Den", "bio": "Backend developer at DevApp"},
        "turned_empty": {"handle": "turned_empty", "kind": "user", "title": "Meen", "bio": ""},
        "dead_site_404": {"handle": "dead_site_404", "kind": "user", "title": "Bob", "bio": "Founder @ GoneApp"},
        "parked_site": {"handle": "parked_site", "kind": "user", "title": "Sue", "bio": "Founder @ ParkedApp"},
        "high_intent_down": {"handle": "high_intent_down", "kind": "user", "title": "Max", "bio": "Founder building UrgentApp"},
        "real_en_live": {"handle": "real_en_live", "kind": "user", "title": "James H.", "bio": "Growth Lead @ FMCPAY"},
        "switched_ru_live": {"handle": "switched_ru_live", "kind": "user", "title": "Алексей", "bio": "Основатель GlobalApp"},
    }
    site_map = {
        "https://turned_ofm.io": {"status_code": 200, "text": "<title>ModelApp</title>"},
        "https://modelapp.io": {"status_code": 200, "text": "<title>ModelApp</title>"},
        "https://devapp.io": {"status_code": 200, "text": "<title>DevApp</title>"},
        "https://goneapp.io": {"status_code": 404, "text": "Not Found"},
        "https://parkedapp.io": {"status_code": 200, "text": "<title>Buy this domain</title><body>This domain is for sale via Sedo</body>"},
        "https://urgentapp.io": {"status_code": 502, "text": "Bad Gateway"},
        "https://fmcpay.com": {
            "status_code": 200,
            "text": (
                "<html><head>"
                "<title>FMCPAY &mdash; <b>Global</b> Crypto Exchange</title>"
                '<meta content="Trade spot and futures with deep liquidity." name="description">'
                "</head><body>Welcome</body></html>"
            ),
        },
        "https://globalapp.io": {
            "status_code": 200,
            "text": (
                "<html><head>"
                '<meta property="og:title" content="ГлобалАпп сервис">'
                '<meta property="og:description" content="Платформа автоматизации">'
                "</head></html>"
            ),
        },
    }

    report = mod.run_reengage_old_base(
        db_path=db_path,
        campaign_ids=(5,),
        apply=False,
        verify_live=True,
        tme_probe_fn=lambda u: tme_map[u],
        site_fetch_fn=lambda url: site_map[url],
    )

    by_id = {x["recipient_id"]: x for x in report["qualified_never_sent"]}
    assert set(by_id) == {9, 10, 11}

    assert by_id[10]["language"] == "en"
    assert by_id[10]["live_tg_name"] == "James H."
    assert by_id[10]["live_tg_bio"] == "Growth Lead @ FMCPAY"
    assert by_id[10]["live_site_title"] == "FMCPAY — Global Crypto Exchange"
    assert by_id[10]["live_site_description"] == "Trade spot and futures with deep liquidity."
    assert by_id[10]["live_site_status"] == 200

    assert by_id[11]["language"] == "ru"
    assert by_id[11]["live_site_title"] == "ГлобалАпп сервис"
    assert by_id[11]["live_site_description"] == "Платформа автоматизации"

    assert by_id[9]["live_site_status"] == "dead_rescued"
    assert by_id[9]["website"] == ""
    assert by_id[9]["dead_website"] == "https://urgentapp.io"
    assert by_id[9]["live_site_title"] == ""
    assert by_id[9]["live_site_description"] == ""

    live_tg = report["rejected_live_tg"]
    assert live_tg["missing"] == 1
    assert live_tg["bot"] == 1
    assert live_tg["channel"] == 1
    assert live_tg["post_live_hard_drop"] == 1
    assert live_tg["post_live_anti_noise"] == 2
    assert report["rejected_live_site"] == 2
    assert report["live_verification"]["enabled"] is True


def test_personalize_llm_validation_retry_fallback_and_apply_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RELAYFAST_API_KEY=test-relay-key\n", encoding="utf-8")
    monkeypatch.delenv("RELAYFAST_API_KEY", raising=False)
    monkeypatch.delenv("CRMTG_E2E_SANDBOX", raising=False)
    monkeypatch.delenv("CRMTG_SKIP_DOTENV", raising=False)
    mod._load_dotenv_if_needed(env_file)
    assert mod.os.environ.get("RELAYFAST_API_KEY") == "test-relay-key"

    db_path = _make_db(tmp_path)
    report_path = tmp_path / "llm_report.json"
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
            (utc_now(),),
        )
        # 1. Valid on attempt 1 (EN)
        _seed_recipient(
            conn, rec_id=1, campaign_id=5, username="fmcpay_boss", name="James",
            company="FMCPAY", website="https://fmcpay.com", category="CEX / биржа",
            their_angle="Crypto exchange",
        )
        # 2. Fails attempt 1 (em-dash + legacy brand), succeeds on attempt 2 retry (RU)
        _seed_recipient(
            conn, rec_id=2, campaign_id=5, username="ru_saas_boss", name="Иван",
            company="ФинБот", website="https://finbot.ru", category="SaaS / AI app",
            their_angle="ИИ-сервис аналитики для бизнеса",
        )
        # 3. Fails twice (persists legacy brand + wrong length) -> falls back to deterministic copy cleanly
        _seed_recipient(
            conn, rec_id=3, campaign_id=5, username="fallback_co", name="Sam",
            company="FallbackAI", website="https://fallback.ai", category="SaaS / AI app",
            their_angle="AI video generation platform",
        )
        conn.commit()
    finally:
        conn.close()

    call_log: dict[str, list[list[dict[str, str]]]] = {}

    def fake_llm_fn(messages: list[dict[str, str]]) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        comp = payload["company"]
        attempts = call_log.setdefault(comp, [])
        attempts.append(messages)

        if comp == "FMCPAY":
            return (
                "Hey James, saw FMCPAY is scaling global crypto spot and futures liquidity. "
                "We layer 2M+ guaranteed organic short-form views/mo (Tier-1 audience) on top of your funnel across owned TikTok/Reels/Shorts without manual shoots. "
                "Would you be open to testing this as an extra acquisition layer?",
                "claude-sonnet-5",
            )
        if comp == "ФинБот":
            if len(attempts) == 1:
                return (
                    "Иван, мы в Creator" + "OS — делаем ролики на коротких видео. Хотите?",
                    "claude-sonnet-5",
                )
            return (
                "Иван, привет! Изучили сайт ФинБот и ваш ИИ-сервис аналитики для бизнеса. "
                "В SoftUGC мы даем 2M+ гарантированных органических просмотров в месяц (Tier-1 аудитории) через сеть своих аккаунтов без съемок и продакшена. "
                "Интересно посмотреть, как это встраивается в воронку ФинБот?",
                "claude-sonnet-5",
            )
        # FallbackAI fails both attempts
        return ("Short bad Creator" + "OS — {{brand}}", "claude-sonnet-5")

    report = mod.run_reengage_old_base(
        db_path=db_path,
        campaign_ids=(5,),
        apply=True,
        personalize_llm=True,
        llm_fn=fake_llm_fn,
        report_out=report_path,
    )

    assert report["personalized_llm_count"] == 2
    assert report["personalized_fallback_count"] == 1
    assert report["llm_personalization"]["retried_count"] == 2
    assert len(call_log["FMCPAY"]) == 1
    assert len(call_log["ФинБот"]) == 2
    assert "Validation failed" in call_log["ФинБот"][1][-1]["content"]
    assert len(call_log["FallbackAI"]) == 2
    assert report_path.is_file()

    by_id = {x["recipient_id"]: x for x in report["qualified_never_sent"]}
    assert by_id[1]["personalization_source"] == "llm"
    assert by_id[2]["personalization_source"] == "llm"
    assert by_id[3]["personalization_source"] == "deterministic_fallback"
    assert "SoftUGC" in by_id[3]["step1_text"]

    conn_chk = connect(db_path)
    try:
        camp_en = conn_chk.execute(
            "SELECT id, status FROM campaigns WHERE name = ?", (mod.TARGET_CAMPAIGN_EN,)
        ).fetchone()
        camp_ru = conn_chk.execute(
            "SELECT id, status FROM campaigns WHERE name = ?", (mod.TARGET_CAMPAIGN_RU,)
        ).fetchone()
        assert camp_en is not None and camp_en["status"] == "paused"
        assert camp_ru is not None and camp_ru["status"] == "paused"

        en_rows = {
            r["username"]: r
            for r in conn_chk.execute(
                "SELECT username, step1_text, extra_json FROM campaign_recipients WHERE campaign_id = ?",
                (camp_en["id"],),
            ).fetchall()
        }
        ru_rows = {
            r["username"]: r
            for r in conn_chk.execute(
                "SELECT username, step1_text, extra_json FROM campaign_recipients WHERE campaign_id = ?",
                (camp_ru["id"],),
            ).fetchall()
        }
        assert "2M+ guaranteed organic short-form views/mo" in en_rows["fmcpay_boss"]["step1_text"]
        assert json.loads(en_rows["fmcpay_boss"]["extra_json"])["personalization_source"] == "llm"
        assert json.loads(en_rows["fallback_co"]["extra_json"])["personalization_source"] == "deterministic_fallback"
        assert "ФинБот" in ru_rows["ru_saas_boss"]["step1_text"]
        assert "—" not in ru_rows["ru_saas_boss"]["step1_text"]
        assert (
            conn_chk.execute("SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_enabled'").fetchone()[0]
            == "0"
        )
    finally:
        conn_chk.close()

    # Re-running apply with updated LLM copy updates pending current_step=0 paused recipient without duplicating
    def fake_llm_v2(messages: list[dict[str, str]]) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        if payload["company"] == "FMCPAY":
            return (
                "Hey James, saw FMCPAY expanding spot crypto markets and listings. "
                "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) across owned TikTok/Reels/Shorts without manual shoots. "
                "Would you be open to testing this as an extra acquisition layer?",
                "claude-sonnet-5",
            )
        if payload["company"] == "ФинБот":
            return (
                "Иван, привет! Посмотрели сервис аналитики ФинБот. "
                "SoftUGC дает 2M+ гарантированных органических просмотров в месяц (Tier-1 аудитории) на нашей сетке без съемок и продакшена. "
                "Показать, как это работает для ФинБот?",
                "claude-sonnet-5",
            )
        return ("bad", "claude-sonnet-5")

    report_v2 = mod.run_reengage_old_base(
        db_path=db_path,
        campaign_ids=(5,),
        apply=True,
        personalize_llm=True,
        llm_fn=fake_llm_v2,
    )
    assert report_v2["apply_results"]["inserted_en"] == 0
    assert report_v2["apply_results"]["inserted_ru"] == 0
    assert report_v2["apply_results"]["updated_personalized"] == 2


def test_cli_flags_verify_live_and_personalize_llm() -> None:
    parser = mod._build_arg_parser()
    args = parser.parse_args(["--dry-run", "--verify-live", "--personalize-llm"])
    assert args.verify_live is True
    assert args.personalize_llm is True
    assert args.dry_run is True
    assert args.only_invalid is False
    args_refresh = parser.parse_args(["--refresh-paused-copy"])
    assert args_refresh.refresh_paused_copy is True
    assert args_refresh.only_invalid is False
    args_refresh_only = parser.parse_args(["--refresh-paused-copy", "--only-invalid"])
    assert args_refresh_only.refresh_paused_copy is True
    assert args_refresh_only.only_invalid is True


def test_dead_rescued_high_intent_purges_parked_title_and_dead_website_no_leaks(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        _seed_lead(conn, lead_id=51, username="urgent_parked", name="Max", url="https://parked-urgent.ru", niche="SaaS / AI app")
        _seed_recipient(
            conn,
            rec_id=51,
            campaign_id=5,
            lead_id=51,
            username="urgent_parked",
            name="Max",
            company="UrgentApp",
            website="https://parked-urgent.ru",
            category="SaaS / AI app",
            their_angle="AI SaaS platform",
            extra_json=json.dumps({"intent_priority": "high"}),
        )
        _seed_recipient(
            conn,
            rec_id=52,
            campaign_id=5,
            username="urgent_404",
            name="Sam",
            company="DeadSiteCo",
            website="https://deadsite404.io",
            category="E-com / D2C",
            their_angle="D2C brand",
            extra_json=json.dumps({"intent_priority": "high"}),
        )
        conn.commit()
    finally:
        conn.close()

    seen_llm_payloads: list[dict[str, Any]] = []

    def inspect_llm(messages: list[dict[str, str]]) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        seen_llm_payloads.append(payload)
        comp = payload["company"]
        return (
            f"Hey {payload['first_name'] or 'there'}, saw {comp} scaling right now. "
            "We layer 2M+ guaranteed organic short-form views/mo (Tier-1 audience) across owned TikTok/Reels/Shorts without shoots. "
            f"Would you be open to testing this as an extra acquisition layer for {comp}?",
            "claude-sonnet-5",
        )

    report = mod.run_reengage_old_base(
        db_path=db_path,
        campaign_ids=(5,),
        apply=False,
        verify_live=True,
        personalize_llm=True,
        tme_probe_fn=lambda u: {"handle": u, "kind": "user", "title": "Max", "bio": ""},
        site_fetch_fn=lambda url: (
            {
                "status_code": 200,
                "text": (
                    "<html><head><title>Buy this domain - 404 Not Found</title>"
                    '<meta name="description" content="This domain is for sale via Sedo">'
                    "</head><body>Domain parked free</body></html>"
                ),
            }
            if "parked-urgent.ru" in url
            else {"status_code": 404, "text": "<title>404 Not Found</title>"}
        ),
        llm_fn=inspect_llm,
    )

    by_id = {x["recipient_id"]: x for x in report["qualified_never_sent"]}
    assert set(by_id) == {51, 52}

    # Verify rescued records have dead_rescued status, purged parked title/desc, and cleared website
    for rid, expected_dead_url in ((51, "https://parked-urgent.ru"), (52, "https://deadsite404.io")):
        item = by_id[rid]
        assert item["live_site_status"] == "dead_rescued"
        assert item["live_site_title"] == ""
        assert item["live_site_description"] == ""
        assert item["website"] == ""
        assert item["dead_website"] == expected_dead_url
        assert item["language"] == "en"
        assert "Buy this domain" not in item["step1_text"]
        assert "404 Not Found" not in item["step1_text"]
        assert "parked-urgent.ru" not in item["step1_text"]
        assert "deadsite404.io" not in item["step1_text"]

    # Ensure dead_website / parked metadata did not leak into LLM prompt payloads
    assert len(seen_llm_payloads) == 2
    for payload in seen_llm_payloads:
        assert payload["website"] == ""
        assert payload["live_site_title"] == ""
        assert payload["live_site_description"] == ""
        blob = json.dumps(payload, ensure_ascii=False)
        assert "parked-urgent.ru" not in blob
        assert "deadsite404.io" not in blob
        assert "Buy this domain" not in blob
        assert "404 Not Found" not in blob

    # Direct check on _detect_recipient_language and generate_clean_recipient_copy with dead_website
    rescued_probe = {
        "name": "Max",
        "company": "UrgentApp",
        "website": "",
        "lead_url": "",
        "dead_website": "https://parked-urgent.ru",
        "live_site_title": "",
        "live_site_description": "",
        "live_site_status": "dead_rescued",
        "their_angle": "AI SaaS platform",
    }
    assert mod._detect_recipient_language(rescued_probe) == "en"
    copy_res = mod.generate_clean_recipient_copy(rescued_probe, buyer_type="saas_b2b")
    assert copy_res["clean_website"] == ""
    assert "parked-urgent.ru" not in copy_res["step1_text"]


def test_non_decision_maker_ignores_pm_colloquial_and_hiring_phrases(tmp_path: Path) -> None:
    # Direct checks on colloquial "PM me", "PM for", "4 PM", "pm/" and hiring phrases
    assert mod._is_non_decision_maker_text("PM me for demo") is False
    assert mod._is_non_decision_maker_text("PM for details, free after 4 PM EST, pm/dm") is False
    assert mod._is_non_decision_maker_text("Hiring a developer for our app") is False
    assert mod._is_non_decision_maker_text("Building SaaS, hiring a full stack developer") is False
    assert mod._is_non_decision_maker_text("Looking for designer for our D2C brand") is False
    assert mod._is_non_decision_maker_text("Ищем разработчика в команду") is False
    assert mod._is_non_decision_maker_text("Нужен pm на продукт") is False

    # True non-LPR execution roles still caught
    assert mod._is_non_decision_maker_text("PM at AcmeSaaS") is True
    assert mod._is_non_decision_maker_text("Product Manager at AcmeSaaS") is True

    # End-to-end DB check via run_reengage_old_base
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=5, name="SoftUGC — База Все2")
        _seed_recipient(
            conn,
            rec_id=61,
            campaign_id=5,
            username="pm_me_brand",
            name="Alex",
            company="ClipBrand AI",
            website="https://clipbrand.ai",
            category="SaaS / AI app",
            their_angle="AI SaaS platform, PM me for demo",
            extra_json=json.dumps({"bio": "Building ClipBrand AI | PM me for demo or at 4 PM"}),
        )
        _seed_recipient(
            conn,
            rec_id=62,
            campaign_id=5,
            username="hiring_dev_brand",
            name="Dana",
            company="ScaleShop AI",
            website="https://scaleshop.ai",
            category="SaaS / AI app",
            their_angle="SaaS app for Shopify, hiring a developer for our app",
            extra_json=json.dumps({"bio": "Building ScaleShop | Hiring a developer for our app"}),
        )
        _seed_recipient(
            conn,
            rec_id=63,
            campaign_id=5,
            username="actual_pm",
            name="Chris",
            company="AcmeSaaS",
            website="https://acmesaas.io",
            category="SaaS / AI app",
            their_angle="PM at AcmeSaaS",
            extra_json=json.dumps({"bio": "PM at AcmeSaaS"}),
        )
        conn.commit()
    finally:
        conn.close()

    report = mod.run_reengage_old_base(db_path=db_path, campaign_ids=(5,), apply=False)
    passed_ids = {x["recipient_id"] for x in report["qualified_never_sent"]}
    assert passed_ids == {61, 62}
    assert report["anti_noise_counters"]["non_decision_maker"] == 1


def test_personalize_llm_rejects_truncated_output_and_passes_high_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    truncated_msg = (
        "Hey Madi, saw MadiApp scaling consumer growth right now. "
        "We layer 2M+ guaranteed organic views/mo (Tier-1 audience) across our network and would love to show"
    )
    assert len(truncated_msg) >= 110
    ok_trunc, reason_trunc, _ = mod._validate_llm_personalized_step1(
        truncated_msg, expected_language="en"
    )
    assert ok_trunc is False
    assert "terminal punctuation" in reason_trunc.lower()

    quoted_valid = (
        'Hey Madi, saw MadiApp scaling consumer growth right now. '
        'SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) across owned accounts. '
        '"Would you be open to testing this as an extra acquisition layer?"'
    )
    ok_quoted, reason_quoted, _ = mod._validate_llm_personalized_step1(
        quoted_valid, expected_language="en"
    )
    assert ok_quoted is True, reason_quoted

    item = {
        "recipient_id": 701,
        "language": "en",
        "buyer_type": "ai_app",
        "name": "Madi",
        "company": "MadiApp",
        "website": "https://madiapp.io",
        "live_site_title": "MadiApp",
        "live_site_description": "Consumer habit tracker",
        "live_tg_bio": "Founder at MadiApp",
        "product_desc": "iOS consumer app",
        "their_angle": "Scaling consumer app growth",
    }

    calls: list[dict[str, Any]] = []

    def fake_llm_explicit(
        messages: list[dict[str, str]],
        max_tokens: int | None = None,
        timeout: int | None = None,
    ) -> tuple[str, str]:
        calls.append({"messages": messages, "max_tokens": max_tokens, "timeout": timeout})
        assert "Never expand, transliterate, or guess a different/gendered name" in messages[0]["content"]
        if len(calls) == 1:
            return truncated_msg, "gemini-test"
        assert "Validation failed" in messages[-1]["content"]
        assert "terminal punctuation" in messages[-1]["content"].lower()
        return (
            "Hey Madi, saw MadiApp scaling consumer habit tracking right now. "
            "SoftUGC layers 2M+ guaranteed organic short-form views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "gemini-test",
        )

    res = mod._personalize_single_candidate_llm(item, llm_fn=fake_llm_explicit)
    assert res["ok"] is True
    assert res["attempts"] == 2
    assert res["step1_text"].endswith("?")
    assert len(calls) == 2
    assert all(c["max_tokens"] is not None and c["max_tokens"] >= 2000 for c in calls)
    assert all(c["max_tokens"] == 2400 for c in calls)
    assert all(c["timeout"] == 45 for c in calls)

    kwargs_calls: list[dict[str, Any]] = []

    def fake_llm_kwargs(messages: list[dict[str, str]], **kwargs: Any) -> tuple[str, str]:
        kwargs_calls.append(dict(kwargs))
        return (
            "Hey Madi, saw MadiApp scaling consumer habit tracking right now. "
            "SoftUGC layers 2M+ guaranteed organic short-form views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "gemini-test",
        )

    res_kw = mod._personalize_single_candidate_llm(item, llm_fn=fake_llm_kwargs)
    assert res_kw["ok"] is True
    assert kwargs_calls == [{"max_tokens": 2400, "temperature": 0.45, "timeout": 45}]

    direct_calls: list[dict[str, Any]] = []

    def fake_chat_with_model(
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 400,
        temperature: float = 0.4,
        timeout: int = 45,
        **extra: Any,
    ) -> tuple[str, str]:
        direct_calls.append({"max_tokens": max_tokens, "temperature": temperature, "timeout": timeout})
        return (
            "Hey Madi, saw MadiApp scaling consumer habit tracking right now. "
            "SoftUGC layers 2M+ guaranteed organic short-form views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "gemini-direct",
        )

    monkeypatch.setattr(mod, "chat_with_model", fake_chat_with_model)
    res_direct = mod._personalize_single_candidate_llm(item, llm_fn=None)
    assert res_direct["ok"] is True
    assert direct_calls == [{"max_tokens": 2400, "temperature": 0.45, "timeout": 45}]


def test_normalize_greeting_first_name_and_greeting_guards() -> None:
    assert mod._normalize_greeting_first_name("KATRIN") == "Katrin"
    assert mod._normalize_greeting_first_name("NOUFAL") == "Noufal"
    assert mod._normalize_greeting_first_name("EHSANI") == "Ehsani"
    assert mod._normalize_greeting_first_name("ZAYD") == "Zayd"
    assert mod._normalize_greeting_first_name("КАТРИН", "ru") == "Катрин"
    assert mod._normalize_greeting_first_name("КАТРИН", "en") == ""
    assert mod._normalize_greeting_first_name("Madi") == "Madi"
    assert mod._normalize_greeting_first_name("Madi", "ru") == "Мади"
    assert mod._normalize_greeting_first_name("McDonald") == "McDonald"
    assert mod._normalize_greeting_first_name("🚀 KATRIN | Founder") == "Katrin"
    assert mod._normalize_greeting_first_name("✨Madi✨") == "Madi"
    assert mod._normalize_greeting_first_name("NM") == ""
    assert mod._normalize_greeting_first_name("A") == ""
    assert mod._normalize_greeting_first_name("J.K.") == ""
    assert mod._normalize_greeting_first_name("Founder") == ""
    assert mod._normalize_greeting_first_name("CEO | Alex") == "Alex"
    assert mod._normalize_greeting_first_name("CEO | Founder") == ""
    assert mod._normalize_greeting_first_name("@katrin") == ""
    assert mod._normalize_greeting_first_name("🚀") == ""

    assert resolve_greeting_first_name("𝐑𝐨𝐦𝐚𝐧 𝐒.", "ru") == "Роман"
    assert resolve_greeting_first_name("Sviatoslav Dvoretskii", "ru") == "Святослав"
    assert resolve_greeting_first_name("Oleg Mazunin", "ru") == "Олег"
    assert resolve_greeting_first_name("Madi", "ru") == "Мади"
    assert resolve_greeting_first_name("KLGR Yan", "ru") == "Ян"
    assert resolve_greeting_first_name("BIT | Anastasia", "en") == "Anastasia"
    assert resolve_greeting_first_name("BIT | Anastasia", "ru") == "Анастасия"
    for bad_token in (
        "CRMedia",
        "Thermophoto",
        "BTC Jeon",
        "aaq bbb",
        "🐤GarnetGra-Gra",
        "WenAltSeason | CEO",
        "Skywalker",
    ):
        assert resolve_greeting_first_name(bad_token, "en") == "", bad_token
        assert resolve_greeting_first_name(bad_token, "ru") == "", bad_token
    assert resolve_greeting_first_name("Shaplin", "ru") == ""
    assert resolve_greeting_first_name("KATRIN", "ru") == ""

    assert mod._has_natural_greeting("Hey Madi, saw MadiApp scaling right now.", "en") is True
    assert mod._has_natural_greeting("Hi, saw your app.", "en") is True
    assert mod._has_natural_greeting("Hello there, saw your store.", "en") is True
    assert mod._has_natural_greeting("Letting retail users buy tokenized gold right now.", "en") is False
    assert mod._has_natural_greeting("James, saw FMCPAY scaling right now.", "en") is False

    assert mod._has_natural_greeting("Привет! Вижу ваш проект.", "ru") is True
    assert mod._has_natural_greeting("Katrin, привет! Вижу ваш проект.", "ru") is True
    assert mod._has_natural_greeting("Иван, здравствуйте! Посмотрели ваш сервис.", "ru") is True
    assert mod._has_natural_greeting("Добрый день! Посмотрели ваш проект.", "ru") is True
    assert mod._has_natural_greeting("Вижу, как INXY развивает платежи.", "ru") is False

    assert mod._has_all_caps_greeting_name("KATRIN, привет! Вижу ваш сервис.") is True
    assert mod._has_all_caps_greeting_name("Hey KATRIN, saw your app.") is True
    assert mod._has_all_caps_greeting_name("Привет, КАТРИН! Вижу ваш сервис.") is True
    assert mod._has_all_caps_greeting_name("Katrin, привет! Вижу ваш сервис.") is False
    assert mod._has_all_caps_greeting_name("Hey Madi, saw MadiApp.") is False
    assert mod._has_all_caps_greeting_name("Hey,\n\nINXY builds payment rails.") is False
    assert mod._has_all_caps_greeting_name("Привет!\n\nINXY развивает платежи.") is False


def test_validate_and_retry_rejects_missing_greeting_and_all_caps_greeting() -> None:
    en_no_greet = (
        "Letting retail users buy tokenized gold right from their mobile wallet is a sharp wedge. "
        "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) with zero manual shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    ok_en, reason_en, _ = mod._validate_llm_personalized_step1(en_no_greet, expected_language="en")
    assert ok_en is False
    assert "missing natural opening greeting" in reason_en

    ru_no_greet = (
        "Изучили, как INXY развивает криптоплатежи и эквайринг для международных компаний. "
        "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок и продакшена. "
        "Интересно посмотреть, как это встраивается в вашу воронку?"
    )
    ok_ru, reason_ru, _ = mod._validate_llm_personalized_step1(ru_no_greet, expected_language="ru")
    assert ok_ru is False
    assert "missing natural opening greeting" in reason_ru

    ru_all_caps = (
        "КАТРИН, привет! Изучили, как ваш проект развивает криптоплатежи для бизнеса. "
        "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок и продакшена. "
        "Показать, как это встраивается в воронку?"
    )
    ok_caps, reason_caps, _ = mod._validate_llm_personalized_step1(ru_all_caps, expected_language="ru")
    assert ok_caps is False
    assert "ALL CAPS name in greeting" in reason_caps

    ru_latin_caps = (
        "KATRIN, привет! Изучили, как ваш проект развивает криптоплатежи для бизнеса. "
        "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок и продакшена. "
        "Показать, как это встраивается в воронку?"
    )
    ok_lat_ru, reason_lat_ru, _ = mod._validate_llm_personalized_step1(ru_latin_caps, expected_language="ru")
    assert ok_lat_ru is False
    assert "latin name in Russian greeting" in reason_lat_ru

    en_item = {
        "recipient_id": 801,
        "language": "en",
        "buyer_type": "buyer",
        "live_tg_name": "🚀 NOUFAL",
        "name": "NOUFAL",
        "company": "GoldPay",
        "website": "https://goldpay.io",
        "live_site_title": "GoldPay",
        "live_site_description": "Tokenized gold wallet",
        "live_tg_bio": "Founder @ GoldPay",
        "product_desc": "Tokenized gold consumer wallet",
        "their_angle": "Scaling consumer fintech",
    }
    msgs_en = mod._build_personalize_messages(en_item)
    payload_en = json.loads(msgs_en[1]["content"])
    assert payload_en["first_name"] == "Noufal"
    assert "ALL CAPS" in msgs_en[0]["content"]

    en_calls: list[list[dict[str, str]]] = []

    def retry_en_llm(messages: list[dict[str, str]]) -> tuple[str, str]:
        en_calls.append(messages)
        if len(en_calls) == 1:
            return en_no_greet, "test-model"
        assert "opening greeting" in messages[-1]["content"].lower()
        assert "hey" in messages[-1]["content"].lower()
        return (
            "Hey Noufal, letting retail users buy tokenized gold right from GoldPay is a sharp wedge. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "test-model",
        )

    res_en = mod._personalize_single_candidate_llm(en_item, llm_fn=retry_en_llm)
    assert res_en["ok"] is True
    assert res_en["attempts"] == 2
    assert res_en["step1_text"].startswith("Hey Noufal,")

    ru_item = {
        "recipient_id": 802,
        "language": "ru",
        "buyer_type": "buyer",
        "live_tg_name": "KATRIN",
        "name": "KATRIN",
        "company": "INXY",
        "website": "https://inxy.io",
        "live_site_title": "INXY",
        "live_site_description": "Crypto payments",
        "live_tg_bio": "Growth Lead @ INXY",
        "product_desc": "Crypto payments for B2B",
        "their_angle": "Развитие платежной платформы",
    }
    msgs_ru = mod._build_personalize_messages(ru_item)
    payload_ru = json.loads(msgs_ru[1]["content"])
    assert payload_ru["first_name"] == ""
    assert "name" not in payload_ru
    assert "live_tg_name" not in payload_ru

    ru_calls: list[list[dict[str, str]]] = []

    def retry_ru_llm(messages: list[dict[str, str]]) -> tuple[str, str]:
        ru_calls.append(messages)
        if len(ru_calls) == 1:
            return ru_latin_caps, "test-model"
        return (
            "Привет! Изучили, как INXY развивает криптоплатежи для бизнеса. "
            "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на нашей сетке без съемок. "
            "Интересно посмотреть, как это встраивается в вашу воронку?",
            "test-model",
        )

    res_ru = mod._personalize_single_candidate_llm(ru_item, llm_fn=retry_ru_llm)
    assert res_ru["ok"] is True
    assert res_ru["attempts"] == 2
    assert res_ru["step1_text"].startswith("Привет!")

    # Deterministic fallback MUST pass validate_greeting and drop ambiguous Latin KATRIN in RU
    fb_ru = mod.generate_clean_recipient_copy(ru_item, buyer_type="buyer", language_override="ru")
    assert validate_greeting(fb_ru["step1_text"], "ru")[0] is True
    assert fb_ru["step1_text"].startswith("Привет!")

    ru_oleg_item = dict(ru_item, live_tg_name="Oleg Mazunin", name="Oleg Mazunin")
    fb_ru_oleg = mod.generate_clean_recipient_copy(ru_oleg_item, buyer_type="buyer", language_override="ru")
    assert validate_greeting(fb_ru_oleg["step1_text"], "ru")[0] is True
    assert fb_ru_oleg["step1_text"].startswith("Привет, Олег!")

    fb_en_agency = mod.generate_clean_recipient_copy(
        {"live_tg_name": "ZAYD", "name": "ZAYD", "company": "HorizonMedia", "website": "https://horizonmedia.io"},
        buyer_type="agency",
        language_override="en",
    )
    assert mod._has_natural_greeting(fb_en_agency["step1_text"], "en") is True
    assert mod._has_all_caps_greeting_name(fb_en_agency["step1_text"]) is False
    assert fb_en_agency["step1_text"].startswith("Hey Zayd,")


def test_refresh_paused_reengage_copy_updates_paused_step0_and_skips_non_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _make_db(tmp_path)
    report_path = tmp_path / "refresh_report.json"
    cli_report_path = tmp_path / "refresh_cli_report.json"

    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '0', ?)",
            (utc_now(),),
        )
        _seed_campaign(conn, campaign_id=27, name=mod.TARGET_CAMPAIGN_EN, status="paused")
        _seed_campaign(conn, campaign_id=28, name=mod.TARGET_CAMPAIGN_RU, status="paused")
        _seed_campaign(conn, campaign_id=29, name=mod.TARGET_CAMPAIGN_EN, status="running")

        # #27 paused EN: current_step=0 (LLM success)
        _seed_recipient(
            conn,
            rec_id=101,
            campaign_id=27,
            username="katrin_gold",
            name="KATRIN",
            company="GoldPay",
            website="https://goldpay.io",
            category="Fintech",
            their_angle="Tokenized gold wallet",
            current_step=0,
            status="pending",
            extra_json=json.dumps(
                {
                    "reengage_bucket": "never_sent_candidate",
                    "live_tg_name": "KATRIN",
                    "live_tg_bio": "Founder at GoldPay",
                    "live_site_title": "GoldPay",
                    "live_site_description": "Buy tokenized gold",
                    "buyer_type": "buyer",
                    "tier": "tier1_whale",
                    "product_desc": "Tokenized gold consumer app",
                    "language": "en",
                    "personalization_source": "llm",
                }
            ),
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ?, step2_text = ? WHERE id = 101",
            ("Letting retail users buy gold without greeting.", "Keep step2 untouched."),
        )

        # #27 paused EN: current_step=0 (LLM fails twice -> deterministic fallback with normalized name)
        _seed_recipient(
            conn,
            rec_id=102,
            campaign_id=27,
            username="noufal_ag",
            name="NOUFAL",
            company="ScaleAgency",
            website="https://scaleagency.io",
            category="Agency",
            their_angle="Performance agency for D2C",
            current_step=0,
            status="pending",
            extra_json=json.dumps(
                {
                    "reengage_bucket": "unread_sent_candidate",
                    "live_tg_name": "NOUFAL",
                    "buyer_type": "agency",
                    "tier": "tier2_mass",
                    "language": "en",
                    "llm_model": "stale-model",
                }
            ),
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 102",
            ("Old agency step1.",),
        )

        # #27 paused EN: current_step=1 -> MUST NOT be touched
        _seed_recipient(
            conn,
            rec_id=103,
            campaign_id=27,
            username="already_sent_user",
            name="Alex",
            company="SentCo",
            website="https://sentco.io",
            current_step=1,
            status="completed",
            last_sent_at="2026-10-10T00:00:00",
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 103",
            ("DO NOT TOUCH STEP1",),
        )

        # #28 paused RU: current_step=0 (LLM success, Madi preserved verbatim)
        _seed_recipient(
            conn,
            rec_id=201,
            campaign_id=28,
            username="madi_inxy",
            name="Madi",
            company="INXY",
            website="https://inxy.io",
            category="Fintech",
            their_angle="Crypto payment gateway",
            current_step=0,
            status="pending",
            extra_json=json.dumps(
                {
                    "reengage_bucket": "never_sent_candidate",
                    "live_tg_name": "Madi",
                    "live_tg_bio": "Основатель платежного сервиса INXY",
                    "live_site_title": "INXY Payments",
                    "live_site_description": "Крипто-эквайринг для бизнеса",
                    "buyer_type": "buyer",
                    "tier": "tier1_whale",
                    "product_desc": "Платежная инфраструктура",
                    "language": "ru",
                }
            ),
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 201",
            ("Вижу, как INXY развивает платежи.",),
        )

        # #29 running campaign -> MUST be refused/skipped even with current_step=0
        _seed_recipient(
            conn,
            rec_id=301,
            campaign_id=29,
            username="running_lead",
            name="EHSANI",
            company="RunCo",
            website="https://runco.io",
            current_step=0,
            status="pending",
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 301",
            ("RUNNING DO NOT TOUCH",),
        )
        conn.commit()
    finally:
        conn.close()

    seen_first_names: dict[str, str] = {}

    def refresh_llm(messages: list[dict[str, str]]) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        comp = payload["company"]
        seen_first_names[comp] = payload["first_name"]
        if comp == "GoldPay":
            assert payload["live_tg_bio"] == "Founder at GoldPay"
            assert payload["live_site_title"] == "GoldPay"
            assert payload["product_desc"] == "Tokenized gold consumer app"
            return (
                f"Hey {payload['first_name']}, saw GoldPay helping retail users buy tokenized gold seamlessly. "
                "We layer 2M+ guaranteed organic short-form views/mo (Tier-1 audience) on owned accounts without shoots. "
                "Would you be open to testing this as an extra acquisition layer?",
                "gemini-refresh-test",
            )
        if comp == "INXY":
            return (
                f"{payload['first_name']}, привет! Видим, как INXY развивает крипто-эквайринг для бизнеса. "
                "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке без съемок. "
                "Интересно посмотреть, как это встраивается в вашу воронку?",
                "gemini-refresh-test",
            )
        return ("Bad un-greeted short output", "gemini-refresh-test")

    report = mod.refresh_paused_reengage_copy(
        db_path,
        llm_fn=refresh_llm,
        max_workers=3,
        report_out=report_path,
    )

    assert seen_first_names == {
        "GoldPay": "Katrin",
        "ScaleAgency": "Noufal",
        "INXY": "Мади",
    }
    assert report["mode"] == "refresh_paused_copy"
    assert report["only_invalid"] is False
    assert report["skipped_valid_count"] == 0
    assert report["refreshed_count"] == 3
    assert report["personalized_llm_count"] == 2
    assert report["personalized_fallback_count"] == 1
    assert report["per_campaign"]["27"]["refreshed_count"] == 2
    assert report["per_campaign"]["27"]["skipped_valid_count"] == 0
    assert report["per_campaign"]["27"]["personalized_llm_count"] == 1
    assert report["per_campaign"]["27"]["personalized_fallback_count"] == 1
    assert report["per_campaign"]["28"]["refreshed_count"] == 1
    assert report["per_campaign"]["28"]["skipped_valid_count"] == 0
    assert report["per_campaign"]["28"]["personalized_llm_count"] == 1
    assert len(report["skipped_non_paused_campaigns"]) == 1
    assert report["skipped_non_paused_campaigns"][0]["campaign_id"] == 29
    assert len(report["sample_previews"]) == 3
    assert report_path.is_file()

    disk_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert disk_report["refreshed_count"] == 3

    conn_chk = connect(db_path)
    try:
        rows = {
            r["id"]: r
            for r in conn_chk.execute(
                "SELECT id, step1_text, step2_text, extra_json FROM campaign_recipients ORDER BY id"
            ).fetchall()
        }
        assert rows[101]["step1_text"].startswith("Hey Katrin,")
        assert rows[101]["step2_text"] == "Keep step2 untouched."
        extra_101 = json.loads(rows[101]["extra_json"])
        assert extra_101["personalization_source"] == "llm"
        assert extra_101["llm_model"] == "gemini-refresh-test"
        assert extra_101["live_tg_bio"] == "Founder at GoldPay"
        assert extra_101["tier"] == "tier1_whale"

        assert rows[102]["step1_text"].startswith("Hey Noufal,")
        assert mod._has_natural_greeting(rows[102]["step1_text"], "en") is True
        extra_102 = json.loads(rows[102]["extra_json"])
        assert extra_102["personalization_source"] == "deterministic_fallback"
        assert "llm_model" not in extra_102

        assert rows[103]["step1_text"] == "DO NOT TOUCH STEP1"

        assert rows[201]["step1_text"].startswith("Мади, привет!")
        extra_201 = json.loads(rows[201]["extra_json"])
        assert extra_201["personalization_source"] == "llm"
        assert extra_201["llm_model"] == "gemini-refresh-test"

        assert rows[301]["step1_text"] == "RUNNING DO NOT TOUCH"

        camp_statuses = {
            r["id"]: r["status"]
            for r in conn_chk.execute("SELECT id, status FROM campaigns").fetchall()
        }
        assert camp_statuses == {27: "paused", 28: "paused", 29: "running"}
        assert (
            conn_chk.execute(
                "SELECT value FROM kv_settings WHERE key = 'outreach_autopilot_enabled'"
            ).fetchone()[0]
            == "0"
        )
    finally:
        conn_chk.close()

    # Verify CLI --refresh-paused-copy loads dotenv and writes report JSON
    dotenv_calls: list[int] = []
    monkeypatch.setattr(mod, "_load_dotenv_if_needed", lambda *a, **kw: dotenv_calls.append(1))

    def cli_chat(messages: list[dict[str, str]], **kwargs: Any) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        if payload["target_language"] == "ru":
            return (
                f"{payload['first_name']}, привет! Видим развитие {payload['company']} в финтех-инфраструктуре. "
                "SoftUGC дает 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок и продакшена. "
                "Показать, как это встраивается в вашу воронку?",
                "cli-model",
            )
        name_part = f" {payload['first_name']}" if payload["first_name"] else ""
        return (
            f"Hey{name_part}, saw {payload['company']} growing right now. "
            "SoftUGC layers 2M+ guaranteed organic short-form views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "cli-model",
        )

    monkeypatch.setattr(mod, "chat_with_model", cli_chat)
    rc = mod.main(
        [
            "--db",
            str(db_path),
            "--refresh-paused-copy",
            "--report-out",
            str(cli_report_path),
        ]
    )
    assert rc == 0
    assert len(dotenv_calls) >= 2
    assert cli_report_path.is_file()
    cli_report = json.loads(cli_report_path.read_text(encoding="utf-8"))
    assert cli_report["personalized_llm_count"] == 3
    assert cli_report["personalized_fallback_count"] == 0


def test_validate_and_retry_rejects_latin_ru_and_non_person_greeting_names() -> None:
    ru_invalid_samples = [
        (
            "Oleg, привет! Изучили вашу платформу автоматизации и роста продаж для бизнеса. "
            "В SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок. Показать кейсы?"
        ),
        (
            "Sviatoslav, привет! Видим, как ваш сервис масштабирует продукт для международных клиентов. "
            "SoftUGC дает 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке. Готовы протестировать такой формат?"
        ),
        (
            "Привет, Madi! Видим, как ваш финтех-проект развивает платежные решения для команд. "
            "В SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок. Показать?"
        ),
        (
            "CRMedia, привет! Видим, как вы ведете клиентские проекты и трафик на коротких видео. "
            "SoftUGC дает white-label поток роликов с гарантией 2M+ просмотров (Tier-1 аудитории). Готовы протестировать такой формат?"
        ),
    ]
    for bad_ru in ru_invalid_samples:
        ok_ru, reason_ru, _ = mod._validate_llm_personalized_step1(bad_ru, expected_language="ru")
        assert ok_ru is False, f"Expected RU rejection for: {bad_ru}"
        assert reason_ru

    en_invalid_samples = [
        (
            "Hey Btc, saw your exchange scaling consumer onboarding and global spot trading right now. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?"
        ),
        (
            "Hey Aaq, saw your SaaS workflow helping product teams ship faster across mobile and web. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) without clippers. Would you be open to testing this as an extra acquisition layer?"
        ),
        (
            "Hey GarnetGra-Gra, saw your consumer brand scaling retention and acquisition across social. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) via owned accounts. Would you be open to testing this as an extra acquisition layer?"
        ),
        (
            "Hey Skywalker, saw your crypto app growing retail deposits across US and EU markets. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?"
        ),
    ]
    for bad_en in en_invalid_samples:
        ok_en, reason_en, _ = mod._validate_llm_personalized_step1(bad_en, expected_language="en")
        assert ok_en is False, f"Expected EN rejection for: {bad_en}"
        assert reason_en

    ru_valid_samples = [
        (
            "Олег, привет! Изучили вашу платформу автоматизации и роста продаж для бизнеса. "
            "В SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок. Показать кейсы?"
        ),
        (
            "Святослав, привет! Видим, как ваш сервис масштабирует продукт для международных клиентов. "
            "SoftUGC дает 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке. Готовы протестировать такой формат?"
        ),
        (
            "Привет! Видим, как ваш финтех-проект развивает платежные решения для команд. "
            "В SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок. Показать?"
        ),
    ]
    for good_ru in ru_valid_samples:
        ok_ru, reason_ru, _ = mod._validate_llm_personalized_step1(good_ru, expected_language="ru")
        assert ok_ru is True, f"Expected RU pass, got {reason_ru}: {good_ru}"

    en_valid_samples = [
        (
            "Hey Zayd, saw HorizonMedia scaling acquisition for US consumer apps without adding headcount. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) via owned accounts. Would you be open to testing this as an extra acquisition layer?"
        ),
        (
            "Hey,\n\nSaw FMCPAY scaling spot and futures liquidity across mobile users right now. "
            "SoftUGC layers 2M+ guaranteed organic short-form views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?"
        ),
    ]
    for good_en in en_valid_samples:
        ok_en, reason_en, _ = mod._validate_llm_personalized_step1(good_en, expected_language="en")
        assert ok_en is True, f"Expected EN pass, got {reason_en}: {good_en}"

    # Verify retry feedback verbatim instructions on latin_name_in_ru_greeting & non_person_greeting_name
    ru_oleg = {
        "recipient_id": 901,
        "language": "ru",
        "buyer_type": "buyer",
        "live_tg_name": "Oleg Mazunin",
        "company": "FinPlatform",
        "website": "https://finplatform.ru",
        "live_site_title": "FinPlatform",
        "live_site_description": "Платформа для бизнеса",
        "live_tg_bio": "Founder FinPlatform",
        "product_desc": "Финтех-сервис",
        "their_angle": "Автоматизация продаж",
    }
    ru_retry_msgs: list[list[dict[str, str]]] = []

    def llm_ru_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        ru_retry_msgs.append(messages)
        if len(ru_retry_msgs) == 1:
            return ru_invalid_samples[0], "retry-test"
        feedback = messages[-1]["content"]
        assert "latin_name_in_ru_greeting" in feedback
        assert "Олег" in feedback
        assert "Привет!" in feedback
        return ru_valid_samples[0], "retry-test"

    res_ru = mod._personalize_single_candidate_llm(ru_oleg, llm_fn=llm_ru_retry)
    assert res_ru["ok"] is True
    assert res_ru["attempts"] == 2
    assert res_ru["step1_text"].startswith("Олег, привет!")

    en_btc = {
        "recipient_id": 902,
        "language": "en",
        "buyer_type": "buyer",
        "live_tg_name": "BTC Jeon",
        "company": "FMCPAY",
        "website": "https://fmcpay.com",
        "live_site_title": "FMCPAY",
        "live_site_description": "Crypto exchange",
        "live_tg_bio": "Growth at FMCPAY",
        "product_desc": "Global crypto exchange",
        "their_angle": "Exchange growth",
    }
    en_retry_msgs: list[list[dict[str, str]]] = []

    def llm_en_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        en_retry_msgs.append(messages)
        if len(en_retry_msgs) == 1:
            return en_invalid_samples[0], "retry-test"
        feedback = messages[-1]["content"]
        assert "non_person_greeting_name" in feedback
        assert "Hey," in feedback
        return en_valid_samples[1], "retry-test"

    res_en = mod._personalize_single_candidate_llm(en_btc, llm_fn=llm_en_retry)
    assert res_en["ok"] is True
    assert res_en["attempts"] == 2
    assert res_en["step1_text"].startswith("Hey,")


def test_build_personalize_messages_omits_raw_name_and_enforces_greeting_rules() -> None:
    cases = [
        ("ru", "𝐑𝐨𝐦𝐚𝐧 𝐒.", "FinCo", "Роман"),
        ("ru", "Sviatoslav Dvoretskii", "ScaleRu", "Святослав"),
        ("ru", "Shaplin", "ShaplinTech", ""),
        ("ru", "CRMedia", "CRMedia", ""),
        ("en", "BIT | Anastasia", "BitLab", "Anastasia"),
        ("en", "🐤GarnetGra-Gra", "GarnetCo", ""),
        ("en", "BTC Jeon", "TokenX", ""),
    ]
    for lang, raw_name, company, expected_first in cases:
        msgs = mod._build_personalize_messages(
            {
                "language": lang,
                "buyer_type": "buyer",
                "live_tg_name": raw_name,
                "name": raw_name,
                "company": company,
                "website": "https://example.com",
                "live_site_title": company,
                "live_site_description": "Product description",
                "live_tg_bio": "Founder",
                "product_desc": "Consumer app",
                "their_angle": "Growth",
            }
        )
        sys_msg = msgs[0]["content"]
        payload = json.loads(msgs[1]["content"])
        assert payload["first_name"] == expected_first
        assert "name" not in payload
        assert "raw_name" not in payload
        assert "live_tg_name" not in payload
        if lang == "ru":
            assert "NEVER write Latin letters in the Russian greeting" in sys_msg
        assert "NEVER guess, transliterate, or invent a name" in sys_msg


def test_generate_clean_recipient_copy_validates_greetings_and_sanitizes_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ru_roman = mod.generate_clean_recipient_copy(
        {"live_tg_name": "𝐑𝐨𝐦𝐚𝐧 𝐒.", "company": "FinTechRu", "website": "https://fintech.ru"},
        buyer_type="buyer",
        language_override="ru",
    )
    assert validate_greeting(ru_roman["step1_text"], "ru")[0] is True
    assert ru_roman["step1_text"].startswith("Привет, Роман!")

    ru_sviat = mod.generate_clean_recipient_copy(
        {"live_tg_name": "Sviatoslav Dvoretskii", "company": "ScaleRu", "website": "https://scaleru.ru"},
        buyer_type="buyer",
        language_override="ru",
    )
    assert validate_greeting(ru_sviat["step1_text"], "ru")[0] is True
    assert ru_sviat["step1_text"].startswith("Привет, Святослав!")

    for bad_ru_name in ("Shaplin", "KATRIN", "CRMedia"):
        res_ru = mod.generate_clean_recipient_copy(
            {"live_tg_name": bad_ru_name, "company": "ProjectRu", "website": "https://project.ru"},
            buyer_type="buyer",
            language_override="ru",
        )
        assert validate_greeting(res_ru["step1_text"], "ru")[0] is True
        assert res_ru["step1_text"].startswith("Привет!")

    for bad_en_name in ("BTC Jeon", "🐤GarnetGra-Gra", "Skywalker", "CRMedia"):
        res_en = mod.generate_clean_recipient_copy(
            {"live_tg_name": bad_en_name, "company": "ScaleAgency", "website": "https://scaleagency.io"},
            buyer_type="agency",
            language_override="en",
        )
        assert validate_greeting(res_en["step1_text"], "en")[0] is True
        assert res_en["step1_text"].startswith("Hey,")

    # Even if build_v3_fallback_step1 emits a bad greeting name, generate_clean_recipient_copy strips it cleanly
    monkeypatch.setattr(
        mod,
        "build_v3_fallback_step1",
        lambda *a, **kw: (
            "Привет, Shaplin!\n\nИзучили ваш проект и нишу. В SoftUGC даем 2M+ просмотров в месяц.\n\nПоказать кейсы?"
            if kw.get("lang") == "ru"
            else "Hey Btc,\n\nSaw ScaleAgency scaling growth for consumer apps. SoftUGC layers 2M+ Tier-1 views.\n\nWould you be open to testing this as an extra acquisition layer?"
        ),
    )
    sanitized_en = mod.generate_clean_recipient_copy(
        {"live_tg_name": "BTC Jeon", "company": "ScaleAgency", "website": "https://scaleagency.io"},
        buyer_type="agency",
        language_override="en",
    )
    assert validate_greeting(sanitized_en["step1_text"], "en")[0] is True
    assert sanitized_en["step1_text"].startswith("Hey,\n\nSaw ScaleAgency")

    sanitized_ru = mod.generate_clean_recipient_copy(
        {"live_tg_name": "Shaplin", "company": "ProjectRu", "website": "https://project.ru"},
        buyer_type="buyer",
        language_override="ru",
    )
    assert validate_greeting(sanitized_ru["step1_text"], "ru")[0] is True
    assert sanitized_ru["step1_text"].startswith("Привет!\n\nИзучили ваш проект")


def test_refresh_paused_reengage_copy_only_invalid_skips_valid_and_refreshes_bad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _make_db(tmp_path)
    report_path = tmp_path / "refresh_only_invalid.json"

    valid_en_step1 = (
        "Hey Zayd, saw HorizonMedia scaling paid and organic growth for D2C consumer apps right now. "
        "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) via owned accounts without shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    valid_ru_step1 = (
        "Святослав, привет! Видим, как ScaleRu развивает потребительские сервисы и трафик. "
        "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) без съемок. "
        "Показать кейсы?"
    )

    conn = connect(db_path)
    try:
        _seed_campaign(conn, campaign_id=27, name=mod.TARGET_CAMPAIGN_EN, status="paused")
        _seed_campaign(conn, campaign_id=28, name=mod.TARGET_CAMPAIGN_RU, status="paused")

        # Valid EN row -> must be skipped when only_invalid=True
        _seed_recipient(
            conn,
            rec_id=401,
            campaign_id=27,
            username="zayd_valid",
            name="Zayd",
            company="HorizonMedia",
            website="https://horizonmedia.io",
            current_step=0,
            status="pending",
            extra_json=json.dumps({"language": "en", "buyer_type": "agency", "live_tg_name": "ZAYD"}),
        )
        conn.execute("UPDATE campaign_recipients SET step1_text = ? WHERE id = 401", (valid_en_step1,))

        # Invalid EN rows -> must be refreshed
        invalid_en_rows = [
            (
                402,
                "btc_invalid",
                "BTC Jeon",
                "BtcApp",
                "Hey Btc, saw BtcApp scaling consumer crypto onboarding across US and EU right now. "
                "SoftUGC delivers 183.5M organic views over 90 days with zero shoots. Want 3 demo reels?",
            ),
            (
                403,
                "aaq_invalid",
                "aaq bbb",
                "AaqSaaS",
                "Hey Aaq, saw AaqSaaS helping product teams automate onboarding workflows faster. "
                "SoftUGC drives 183.5M organic views over 90 days with zero shoots. Want 3 demo reels?",
            ),
            (
                404,
                "garnet_invalid",
                "🐤GarnetGra-Gra",
                "GarnetBrand",
                "Hey GarnetGra-Gra, saw GarnetBrand growing D2C skincare sales across social channels. "
                "SoftUGC drives 183.5M organic views over 90 days with zero shoots. Want 3 demo reels?",
            ),
        ]
        for rid, uname, tg_name, comp, bad_txt in invalid_en_rows:
            _seed_recipient(
                conn,
                rec_id=rid,
                campaign_id=27,
                username=uname,
                name=tg_name,
                company=comp,
                website=f"https://{uname}.io",
                current_step=0,
                status="pending",
                extra_json=json.dumps({"language": "en", "buyer_type": "buyer", "live_tg_name": tg_name}),
            )
            conn.execute("UPDATE campaign_recipients SET step1_text = ? WHERE id = ?", (bad_txt, rid))

        # Valid RU row -> must be skipped when only_invalid=True
        _seed_recipient(
            conn,
            rec_id=501,
            campaign_id=28,
            username="sviat_valid",
            name="Sviatoslav Dvoretskii",
            company="ScaleRu",
            website="https://scaleru.ru",
            current_step=0,
            status="pending",
            extra_json=json.dumps(
                {"language": "ru", "buyer_type": "buyer", "live_tg_name": "Sviatoslav Dvoretskii"}
            ),
        )
        conn.execute("UPDATE campaign_recipients SET step1_text = ? WHERE id = 501", (valid_ru_step1,))

        # Invalid RU rows (Latin name in RU greeting + empty step1) -> must be refreshed
        _seed_recipient(
            conn,
            rec_id=502,
            campaign_id=28,
            username="oleg_latin_ru",
            name="Oleg Mazunin",
            company="FinRu",
            website="https://finru.ru",
            current_step=0,
            status="pending",
            extra_json=json.dumps({"language": "ru", "buyer_type": "buyer", "live_tg_name": "Oleg Mazunin"}),
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 502",
            (
                "Oleg, привет! Вижу, как FinRu развивает финансовый продукт для предпринимателей. "
                "В SoftUGC делаем 183.5M органических просмотров за 90 дней без съемок. Скинуть 3 демо?",
            ),
        )
        _seed_recipient(
            conn,
            rec_id=503,
            campaign_id=28,
            username="madi_latin_ru",
            name="Madi",
            company="InxyRu",
            website="https://inxy.ru",
            current_step=0,
            status="pending",
            extra_json=json.dumps({"language": "ru", "buyer_type": "buyer", "live_tg_name": "Madi"}),
        )
        conn.execute(
            "UPDATE campaign_recipients SET step1_text = ? WHERE id = 503",
            (
                "Привет, Madi! Вижу, как InxyRu развивает эквайринг для международных команд. "
                "В SoftUGC делаем 183.5M органических просмотров за 90 дней без съемок. Скинуть 3 демо?",
            ),
        )
        _seed_recipient(
            conn,
            rec_id=504,
            campaign_id=28,
            username="empty_ru",
            name="CRMedia",
            company="BrandRu",
            website="https://brand.ru",
            current_step=0,
            status="pending",
            extra_json=json.dumps({"language": "ru", "buyer_type": "buyer", "live_tg_name": "CRMedia"}),
        )
        conn.execute("UPDATE campaign_recipients SET step1_text = '' WHERE id = 504")
        conn.commit()
    finally:
        conn.close()

    called_companies: list[str] = []

    def selective_llm(messages: list[dict[str, str]]) -> tuple[str, str]:
        payload = json.loads(messages[1]["content"])
        comp = payload["company"]
        called_companies.append(comp)
        fn = payload["first_name"]
        if payload["target_language"] == "ru":
            greet = f"{fn}, привет!" if fn else "Привет!"
            return (
                f"{greet} Видим, как {comp} развивает клиентский продукт и органический рост. "
                "В SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке без съемок. Показать кейсы?",
                "only-invalid-model",
            )
        greet = f"Hey {fn}," if fn else "Hey,"
        return (
            f"{greet} saw {comp} growing customer acquisition across short-form social channels. "
            "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience) via owned accounts without shoots. Would you be open to testing this as an extra acquisition layer?",
            "only-invalid-model",
        )

    report = mod.refresh_paused_reengage_copy(
        db_path,
        llm_fn=selective_llm,
        max_workers=2,
        report_out=report_path,
        only_invalid=True,
    )

    assert report["only_invalid"] is True
    assert report["skipped_valid_count"] == 2
    assert report["refreshed_count"] == 6
    assert report["personalized_llm_count"] == 6
    assert report["personalized_fallback_count"] == 0
    assert report["per_campaign"]["27"]["skipped_valid_count"] == 1
    assert report["per_campaign"]["27"]["refreshed_count"] == 3
    assert report["per_campaign"]["28"]["skipped_valid_count"] == 1
    assert report["per_campaign"]["28"]["refreshed_count"] == 3
    assert set(called_companies) == {"BtcApp", "AaqSaaS", "GarnetBrand", "FinRu", "InxyRu", "BrandRu"}

    conn_chk = connect(db_path)
    try:
        db_rows = {
            r["id"]: r
            for r in conn_chk.execute("SELECT id, step1_text FROM campaign_recipients").fetchall()
        }
        assert db_rows[401]["step1_text"] == valid_en_step1
        assert db_rows[501]["step1_text"] == valid_ru_step1
        for rid in (402, 403, 404):
            assert db_rows[rid]["step1_text"].startswith("Hey,")
            assert validate_greeting(db_rows[rid]["step1_text"], "en")[0] is True
        assert db_rows[502]["step1_text"].startswith("Олег, привет!")
        assert db_rows[503]["step1_text"].startswith("Мади, привет!")
        assert db_rows[504]["step1_text"].startswith("Привет!")
        for rid in (502, 503, 504):
            assert validate_greeting(db_rows[rid]["step1_text"], "ru")[0] is True
    finally:
        conn_chk.close()

    # Second pass via CLI --refresh-paused-copy --only-invalid should skip all 8 valid rows with 0 LLM calls
    second_pass_calls: list[int] = []
    monkeypatch.setattr(mod, "_load_dotenv_if_needed", lambda *a, **kw: None)
    monkeypatch.setattr(
        mod,
        "chat_with_model",
        lambda *a, **kw: second_pass_calls.append(1) or ("should not be called", "unused"),
    )
    rc = mod.main(
        [
            "--db",
            str(db_path),
            "--refresh-paused-copy",
            "--only-invalid",
            "--report-out",
            str(report_path),
        ]
    )
    assert rc == 0
    assert second_pass_calls == []
    cli_rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert cli_rep["only_invalid"] is True
    assert cli_rep["skipped_valid_count"] == 8
    assert cli_rep["refreshed_count"] == 0


