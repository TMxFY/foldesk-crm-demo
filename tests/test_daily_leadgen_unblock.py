"""Tests for daily leadgen unblocking: TYPESAFE_ENABLED=0, 84-group rotation, and Mac tim.session sync."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telethon.errors import AuthKeyDuplicatedError, FloodWaitError
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import PeerChannel

from app.db import connect, init_db
from app.leadgen_settings import DEFAULT_WHALES_TG_STEPS, get_leadgen_config, save_leadgen_config
from app.outreach import create_campaign
from leadgen import vps_autonomous_replenish as repl
import scripts.tim_session_daily_sync as tim_sync


def test_systemd_services_disable_typesafe_without_breaking_execstart() -> None:
    leadgen_svc = (ROOT / "deploy" / "systemd" / "crmtg-leadgen.service").read_text(encoding="utf-8")
    fg_svc = (ROOT / "deploy" / "systemd" / "crmtg-follower-graph.service").read_text(encoding="utf-8")

    for label, text in (("crmtg-leadgen.service", leadgen_svc), ("crmtg-follower-graph.service", fg_svc)):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        assert 'Environment="TYPESAFE_ENABLED=0"' in lines, f"{label} missing TYPESAFE_ENABLED=0"
        assert 'Environment="CRMTG_VPS_RUNTIME=1"' in lines, f"{label} missing CRMTG_VPS_RUNTIME=1"

    assert (
        "ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish --db /opt/crmtg/data/crm.db"
        in leadgen_svc
    )
    assert "ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.follower_graph_leads " in fg_svc


def test_rotate_tg_groups_window_small_and_84_wraparound(tmp_path: Path) -> None:
    cursor_small = tmp_path / "cursor_small.json"
    small_15 = [f"small_g_{i}" for i in range(15)]
    assert repl._rotate_tg_groups_window(small_15, cursor_small, window_size=15) == small_15
    assert not cursor_small.exists()

    small_5 = ["a", "b", "c", "d", "e"]
    assert repl._rotate_tg_groups_window(small_5, cursor_small, window_size=15) == small_5

    cursor_84 = tmp_path / "tg_groups_rotation_cursor.json"
    groups_84 = [f"tier_s_group_{i:02d}" for i in range(84)]

    batches: list[list[str]] = []
    for _ in range(7):
        batches.append(repl._rotate_tg_groups_window(groups_84, cursor_84, window_size=15))

    assert all(len(b) == 15 for b in batches)
    # First 5 batches are completely disjoint covering 0..74
    first_75 = [g for b in batches[:5] for g in b]
    assert len(first_75) == 75
    assert len(set(first_75)) == 75
    assert first_75 == groups_84[:75]

    # Batch 6 finishes 75..83 and wraps cleanly to 00..05
    assert batches[5] == groups_84[75:84] + groups_84[0:6]
    # All 84 groups covered within 6 runs
    assert set(g for b in batches[:6] for g in b) == set(groups_84)
    # Batch 7 continues round 2 seamlessly from index 06
    assert batches[6] == groups_84[6:21]


def test_replenish_rotates_84_groups_and_propagates_typesafe_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "leadgen_config.json"
    scraper_dir = tmp_path / "scraper_sessions"
    scraper_dir.mkdir(parents=True, exist_ok=True)
    primary_sess = scraper_dir / "main_ro.session"
    primary_sess.write_text("ro-session", encoding="utf-8")

    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("RELAYFAST_API_KEY", "rk-test-unblock")
    monkeypatch.setenv("SCRAPER_TG_SESSION", str(primary_sess))
    monkeypatch.setenv("SCRAPER_SESSIONS_DIR", str(scraper_dir))
    monkeypatch.setenv("TYPESAFE_ENABLED", "0")

    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
    )

    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["vacancies"]["enabled"] = False
    cfg["ru_experts"]["enabled"] = False
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["tg_groups_new"] = [f"tier_s_{i:02d}" for i in range(84)]
    cfg["b2b"]["tg_groups_old"] = []
    for k in list(cfg["b2b"]["sources"].keys()):
        cfg["b2b"]["sources"][k] = k == "tg_groups"
    save_leadgen_config(conn, cfg)

    recorded: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd, **kwargs):
        clist = [str(x) for x in cmd]
        env = dict(kwargs.get("env") or {})
        recorded.append((clist, env))
        joined = " ".join(clist)
        if "tg_scrape_posters.py" in joined and "--output" in clist:
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text(
                json.dumps(
                    {
                        "source": "tg_groups",
                        "username": "saas_founder_probe",
                        "name": "Alex Founder",
                        "company": "MetricPulse",
                        "website": "https://metricpulse.io",
                        "bio": "Founder @ MetricPulse B2B SaaS",
                        "role": "Founder",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        elif "tg_enrich_leads.py" in joined and "--output" in clist:
            inp_p = Path(clist[clist.index("--input") + 1])
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text(inp_p.read_text(encoding="utf-8"), encoding="utf-8")
        elif "tg_llm_qualify.py" in joined and "--output" in clist:
            out_p = Path(clist[clist.index("--output") + 1])
            out_p.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    repl.run_autonomous_replenish(
        conn,
        runner=fake_runner,
        scraper_session=primary_sess,
        scraper_sessions_dir=scraper_dir,
        max_waves=1,
    )
    scrape_1 = [c for c, _e in recorded if "tg_scrape_posters.py" in " ".join(c)]
    b2b_1 = [c for c, _e in recorded if "ofm_and_groups.py" in " ".join(c)]
    qual_envs = [e for c, e in recorded if "tg_llm_qualify.py" in " ".join(c)]
    assert len(scrape_1) == 1
    assert len(b2b_1) == 1
    g1 = scrape_1[0][scrape_1[0].index("--groups") + 1].split(",")
    bg1 = b2b_1[0][b2b_1[0].index("--groups") + 1].split(",")
    assert len(g1) == 15
    assert g1 == [f"tier_s_{i:02d}" for i in range(15)]
    assert bg1 == g1
    assert qual_envs and qual_envs[0].get("TYPESAFE_ENABLED") == "0"

    recorded.clear()
    repl.run_autonomous_replenish(
        conn,
        runner=fake_runner,
        scraper_session=primary_sess,
        scraper_sessions_dir=scraper_dir,
        max_waves=1,
    )
    scrape_2 = [c for c, _e in recorded if "tg_scrape_posters.py" in " ".join(c)]
    g2 = scrape_2[0][scrape_2[0].index("--groups") + 1].split(",")
    assert len(g2) == 15
    assert g2 == [f"tier_s_{i:02d}" for i in range(15, 30)]
    assert not (set(g1) & set(g2))
    conn.close()


class _FakeTimClient:
    """In-memory Telethon-compatible async client for testing `tim_session_daily_sync`."""

    def __init__(
        self,
        *,
        dialogs: list[Any],
        messages_by_gid: dict[int, list[Any]],
        participants_by_gid: dict[int, list[Any]] | None = None,
        users_by_id: dict[int, dict[str, Any]] | None = None,
        channels_by_id: dict[int, dict[str, Any]] | None = None,
        me_id: int = 999000,
        raise_on_user_id: dict[int, Exception] | None = None,
    ) -> None:
        self.dialogs = dialogs
        self.messages_by_gid = messages_by_gid
        self.participants_by_gid = participants_by_gid or {}
        self.users_by_id = users_by_id or {}
        self.channels_by_id = channels_by_id or {}
        self.me_id = me_id
        self.raise_on_user_id = raise_on_user_id or {}
        self.iter_messages_calls: list[dict[str, Any]] = []
        self.iter_participants_calls: list[dict[str, Any]] = []
        self.sent_messages: list[Any] = []

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self) -> Any:
        return SimpleNamespace(id=self.me_id, username="tim_owner")

    async def iter_dialogs(self):
        for d in self.dialogs:
            yield d

    async def iter_participants(self, entity: Any, limit: int | None = None):
        gid = int(getattr(entity, "id", 0))
        self.iter_participants_calls.append({"group_id": gid, "limit": limit})
        items = list(self.participants_by_gid.get(gid) or [])
        if limit is not None:
            items = items[: int(limit)]
        for u in items:
            yield u

    async def iter_messages(self, entity: Any, min_id: int = 0, limit: int | None = None):
        gid = int(getattr(entity, "id", 0))
        self.iter_messages_calls.append(
            {"group_id": gid, "min_id": min_id, "limit": limit}
        )
        msgs = list(self.messages_by_gid.get(gid) or [])
        # Simulate real Telethon: newest-first, only messages with id > min_id
        filtered = [m for m in msgs if int(getattr(m, "id", 0)) > int(min_id or 0)]
        filtered.sort(key=lambda m: int(getattr(m, "id", 0)), reverse=True)
        if limit is not None:
            filtered = filtered[: int(limit)]
        for m in filtered:
            yield m

    async def get_entity(self, peer: Any) -> Any:
        pid = int(getattr(peer, "channel_id", peer))
        ch = self.channels_by_id.get(pid) or {}
        return SimpleNamespace(id=pid, title=ch.get("title", ""))

    async def get_messages(self, entity: Any, limit: int = 3) -> list[Any]:
        pid = int(getattr(entity, "id", 0))
        ch = self.channels_by_id.get(pid) or {}
        return [SimpleNamespace(message=txt) for txt in (ch.get("posts") or [])[:limit]]

    async def __call__(self, req: Any) -> Any:
        if isinstance(req, GetFullUserRequest):
            uid = int(getattr(req.id, "user_id", req.id))
            if uid in self.raise_on_user_id:
                raise self.raise_on_user_id[uid]
            udata = self.users_by_id.get(uid)
            if not udata:
                return SimpleNamespace(users=[], full_user=None)
            user_obj = SimpleNamespace(
                id=uid,
                username=udata.get("username"),
                first_name=udata.get("first_name"),
                last_name=udata.get("last_name"),
                bot=bool(udata.get("bot", False)),
                deleted=bool(udata.get("deleted", False)),
                verified=bool(udata.get("verified", False)),
                premium=bool(udata.get("premium", False)),
            )
            full_obj = SimpleNamespace(
                about=udata.get("bio", ""),
                personal_channel_id=udata.get("personal_channel_id"),
            )
            return SimpleNamespace(users=[user_obj], full_user=full_obj)
        if isinstance(req, GetFullChannelRequest):
            cid = int(getattr(req.channel, "id", 0))
            ch = self.channels_by_id.get(cid) or {}
            return SimpleNamespace(full_chat=SimpleNamespace(about=ch.get("about", "")))
        raise NotImplementedError(f"Unexpected Telethon request: {type(req)}")

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        self.sent_messages.append((args, kwargs))
        raise AssertionError("tim_session_daily_sync must NEVER send messages!")


def _make_group_dialog(gid: int, title: str, username: str = "", *, participants_count: int = 200) -> Any:
    ent = SimpleNamespace(
        id=gid,
        title=title,
        username=username or None,
        broadcast=False,
        megagroup=True,
        participants_count=participants_count,
    )
    return SimpleNamespace(
        id=gid,
        name=title,
        is_user=False,
        is_group=True,
        is_channel=True,
        archived=False,
        entity=ent,
    )


def test_tim_session_daily_sync_no_400_cap_cutoff_and_incremental_cursor(tmp_path: Path) -> None:
    now_utc = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    cmo_gid = 1001
    dm_gid = 2001
    bc_gid = 3001

    dialogs = [
        SimpleNamespace(
            id=dm_gid,
            name="Private Friend",
            is_user=True,
            is_group=False,
            is_channel=False,
            archived=False,
            entity=SimpleNamespace(id=dm_gid, title="Private Friend"),
        ),
        SimpleNamespace(
            id=bc_gid,
            name="CMO Chat Broadcast Channel",
            is_user=False,
            is_group=False,
            is_channel=True,
            archived=False,
            entity=SimpleNamespace(id=bc_gid, title="CMO Chat Broadcast Channel", broadcast=True, megagroup=False),
        ),
        _make_group_dialog(cmo_gid, "CMO Chat"),
    ]

    # 35 messages older than 90 days (ids 66..100) + 520 fresh messages within 90 days (ids 101..620)
    msgs: list[Any] = []
    for mid in range(66, 101):
        msgs.append(
            SimpleNamespace(
                id=mid,
                sender_id=5001,
                from_id=None,
                post=False,
                date=now_utc - timedelta(days=120),
                message=f"Old msg {mid} building SaaS at https://oldsaas.io",
            )
        )
    for mid in range(101, 621):
        # Mix two senders across 520 messages (> 400!)
        sid = 5002 if mid % 2 == 0 else 5003
        msgs.append(
            SimpleNamespace(
                id=mid,
                sender_id=sid,
                from_id=None,
                post=False,
                date=now_utc - timedelta(days=(620 - mid) % 80),
                message=f"Fresh post #{mid} scaling our B2B SaaS app",
            )
        )

    users = {
        5001: {
            "username": "stale_sender",
            "first_name": "Stale",
            "last_name": "User",
            "bio": "Founder at https://oldsaas.io",
        },
        5002: {
            "username": "fresh_saas_ceo",
            "first_name": "Elena",
            "last_name": "Kovaleva",
            "bio": "Founder & CEO at https://pulsenote.ai B2B SaaS",
            "premium": True,
        },
        5003: {
            "username": "fresh_growth_lead",
            "first_name": "Mark",
            "last_name": "Stone",
            "bio": "CMO at https://flowdesk.app SaaS platform",
        },
    }

    client = _FakeTimClient(
        dialogs=dialogs,
        messages_by_gid={cmo_gid: msgs, dm_gid: msgs, bc_gid: msgs},
        users_by_id=users,
    )

    cursors_file = tmp_path / "cursors.json"
    cache_file = tmp_path / "profile_cache.json"
    leads_out = tmp_path / "leads.jsonl"
    summary_out = tmp_path / "summary.json"

    # Run 1: --msg-limit 0 -> reads all 520 fresh messages (> 400!), drops 35 stale messages, saves cursor 620
    res1 = asyncio.run(
        tim_sync.collect_tim_groups(
            client,
            cursors_file=cursors_file,
            profile_cache_file=cache_file,
            leads_out=leads_out,
            summary_out=summary_out,
            msg_limit=0,
            full_window=False,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert client.sent_messages == []
    assert res1["summary"]["session_status"] == "ok"
    assert res1["summary"]["groups_scanned"] == 1  # DM & broadcast channel strictly skipped
    assert client.iter_messages_calls == [{"group_id": cmo_gid, "min_id": 0, "limit": None}]
    assert res1["summary"]["groups"][0]["messages_in_window"] == 520
    assert res1["cursors"][str(cmo_gid)] == 620
    found_uids = {r["id"] for r in res1["records"]}
    assert found_uids == {5002, 5003}
    assert 5001 not in found_uids

    # Add 10 new messages (621..630) from a brand-new sender 5004
    users[5004] = {
        "username": "day2_founder",
        "first_name": "Anna",
        "last_name": "Reed",
        "bio": "Co-founder at https://clipscale.io AI app",
    }
    for mid in range(621, 631):
        msgs.append(
            SimpleNamespace(
                id=mid,
                sender_id=5004,
                from_id=None,
                post=False,
                date=now_utc - timedelta(hours=2),
                message=f"Day 2 update #{mid}",
            )
        )

    # Run 2: Incremental daily run -> passes min_id=620, reads ONLY 10 new messages, updates cursor to 630
    client.iter_messages_calls.clear()
    res2 = asyncio.run(
        tim_sync.collect_tim_groups(
            client,
            cursors_file=cursors_file,
            profile_cache_file=cache_file,
            leads_out=leads_out,
            summary_out=summary_out,
            msg_limit=0,
            full_window=False,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert client.iter_messages_calls == [{"group_id": cmo_gid, "min_id": 620, "limit": None}]
    assert res2["summary"]["groups"][0]["messages_in_window"] == 10
    assert {r["id"] for r in res2["records"]} == {5004}
    assert res2["cursors"][str(cmo_gid)] == 630

    # Run 3: --full-window -> ignores saved min_id (uses min_id=0), scans all 530 messages in window
    client.iter_messages_calls.clear()
    res3 = asyncio.run(
        tim_sync.collect_tim_groups(
            client,
            cursors_file=cursors_file,
            profile_cache_file=cache_file,
            leads_out=leads_out,
            summary_out=summary_out,
            msg_limit=0,
            full_window=True,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert client.iter_messages_calls == [{"group_id": cmo_gid, "min_id": 0, "limit": None}]
    assert res3["summary"]["groups"][0]["messages_in_window"] == 530
    assert {r["id"] for r in res3["records"]} == {5002, 5003, 5004}

    # Run 4: explicit --msg-limit 250 with full_window=True -> respects 250 ceiling
    client.iter_messages_calls.clear()
    res4 = asyncio.run(
        tim_sync.collect_tim_groups(
            client,
            cursors_file=cursors_file,
            profile_cache_file=cache_file,
            msg_limit=250,
            full_window=True,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert client.iter_messages_calls == [{"group_id": cmo_gid, "min_id": 0, "limit": 250}]
    assert res4["summary"]["groups"][0]["messages_in_window"] == 250


def test_tim_session_daily_sync_hybrid_extra_business_and_7fp_6fn_calibration(
    tmp_path: Path,
) -> None:
    now_utc = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    cmo_seo_gid = 1101
    extra_biz_gid = 1102
    flud_gid = 1103
    crypto_sig_gid = 1104
    ofm_gid = 1105

    dialogs = [
        _make_group_dialog(cmo_seo_gid, "@CMO SEO", username="cmoseo"),
        _make_group_dialog(extra_biz_gid, "AI Founders & E-com Маркетинг", username="ai_founders_biz", participants_count=350),
        _make_group_dialog(flud_gid, "Флудилка оффтоп мемы", username="flud_chat", participants_count=500),
        _make_group_dialog(crypto_sig_gid, "VIP Crypto Signals Pump", username="vip_signals", participants_count=900),
        _make_group_dialog(ofm_gid, "OFM Agency Models Chat", username="ofm_models", participants_count=400),
    ]

    selected_default = tim_sync.select_target_dialogs(dialogs, include_extra_business=False)
    assert [s["info"]["id"] for s in selected_default] == [cmo_seo_gid]

    selected_extra = tim_sync.select_target_dialogs(dialogs, include_extra_business=True)
    assert [s["info"]["id"] for s in selected_extra] == [cmo_seo_gid, extra_biz_gid]

    # 7 FP + 6 FN calibration profiles
    users: dict[int, dict[str, Any]] = {
        # --- 7 False Positives (must be dropped: icp_match=False) ---
        101: {
            "username": "fp_reloc",
            "first_name": "Sergey",
            "last_name": "Reloc",
            "bio": "Startup relocation to Spain, ВНЖ и стартап виза под ключ, продам ООО",
        },
        102: {
            "username": "fp_farm_vendor",
            "first_name": "Lynette",
            "last_name": "Farm",
            "bio": "Genboxphone vendor — remote iphone rental and selling phone farms",
        },
        103: {
            "username": "fp_free_pet",
            "first_name": "Dan",
            "last_name": "Hobby",
            "bio": "Building free TTS always, non-profit hobby tool to be paid by sponsors",
        },
        104: {
            "username": "fp_solo_course",
            "first_name": "Elena",
            "last_name": "Mentor",
            "bio": "Обучение по нейросетям, пользоваться нейронками научу на курсе",
        },
        105: {
            "username": "fp_freelancer",
            "first_name": "Ivan",
            "last_name": "Editor",
            "bio": "UGC-креатор и монтажёр видео, freelance video editor",
        },
        106: {
            "username": "fp_dev",
            "first_name": "Pavel",
            "last_name": "Coder",
            "bio": "Senior backend engineer, Python & Go developer",
        },
        107: {
            "username": "fp_crypto_ofm",
            "first_name": "Max",
            "last_name": "Signals",
            "bio": "Крипто сигналы фьючерсы лонг/шорт P2P обменник",
        },
        # --- 6 False Negatives (must pass: icp_match=True) ---
        201: {
            "username": "fn_pc_rescued",
            "first_name": "Anton",
            "last_name": "Khomenok",
            "bio": "",
            "personal_channel_id": 7701,
        },
        202: {
            "username": "fn_agency",
            "first_name": "Igor",
            "last_name": "Sales",
            "bio": "Founder @salesmaker_agency, performance marketing agency for SaaS & e-com",
        },
        203: {
            "username": "fn_trader_ecom",
            "first_name": "Alex",
            "last_name": "Scale",
            "bio": "Trader & 7-figures e-com brand founder, TikTok & Shopify scaling",
        },
        204: {
            "username": "fn_intent_ru",
            "first_name": "Дмитрий",
            "last_name": "Соколов",
            "bio": "Запускаем мобильный продукт в США",
        },
        205: {
            "username": "fn_intent_en",
            "first_name": "Stelios",
            "last_name": "Koul",
            "bio": "Building mobile consumer app",
        },
        206: {
            "username": "fn_saas_whale",
            "first_name": "Chris",
            "last_name": "Vance",
            "bio": "Co-founder & CEO at https://pulsenote.ai ($80k MRR B2B SaaS)",
            "premium": True,
        },
    }

    channels = {
        7701: {
            "title": "Anton SaaS Builder",
            "about": "Founder of B2B AI SaaS https://antonflow.io",
            "posts": ["Shipped new subscription analytics dashboard for SaaS teams."],
        }
    }

    participants_hybrid = [SimpleNamespace(id=uid) for uid in (101, 102, 103, 104, 105, 106, 107, 201, 202, 203)]
    msgs_cmo_seo = [
        SimpleNamespace(
            id=1,
            sender_id=204,
            from_id=None,
            post=False,
            date=now_utc - timedelta(days=2),
            message="Посоветуйте кто делает UGC ролики и AI видео под ключ для нашего приложения?",
        ),
        SimpleNamespace(
            id=2,
            sender_id=205,
            from_id=None,
            post=False,
            date=now_utc - timedelta(days=1),
            message="Looking for UGC short-form reels and AI video production for our app",
        ),
    ]
    msgs_extra_biz = [
        SimpleNamespace(
            id=10,
            sender_id=206,
            from_id=None,
            post=False,
            date=now_utc - timedelta(days=1),
            message="Scaling our B2B SaaS growth team",
        )
    ]

    client = _FakeTimClient(
        dialogs=dialogs,
        messages_by_gid={cmo_seo_gid: msgs_cmo_seo, extra_biz_gid: msgs_extra_biz},
        participants_by_gid={cmo_seo_gid: participants_hybrid},
        users_by_id=users,
        channels_by_id=channels,
    )

    res = asyncio.run(
        tim_sync.collect_tim_groups(
            client,
            msg_limit=0,
            hybrid_member_limit=500,
            include_extra_business=True,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert client.iter_participants_calls == [{"group_id": cmo_seo_gid, "limit": 500}]
    by_uid = {r["id"]: r for r in res["records"]}

    for fp_uid in range(101, 108):
        assert by_uid[fp_uid]["icp_match"] is False, f"Expected FP {fp_uid} dropped, got {by_uid[fp_uid]}"

    for fn_uid in range(201, 207):
        assert by_uid[fn_uid]["icp_match"] is True, f"Expected FN {fn_uid} passed, got {by_uid[fn_uid]}"

    assert by_uid[201]["personal_channel_rescued"] is True
    assert by_uid[202]["buyer_type"] == "agency"
    assert by_uid[204]["intent_priority"] == "high"
    assert by_uid[205]["intent_priority"] == "high"

    # Push ONLY new icp_match=True @username leads to isolated CRM DB (0 sends)
    crm_conn = connect(tmp_path / "crm_push.db")
    init_db(crm_conn)
    pushed_file = tmp_path / "pushed.json"
    push_report = tim_sync.push_tim_leads_to_prod(
        res["records"],
        pushed_file=pushed_file,
        conn=crm_conn,
    )
    assert push_report["ok"] is True
    assert push_report["total_sent_to_ingest"] >= 4
    assert push_report["enrolled_in_campaign"] >= 2

    camp_names = {
        r["name"]
        for r in crm_conn.execute(
            "SELECT c.name FROM campaigns c JOIN campaign_recipients cr ON cr.campaign_id = c.id"
        ).fetchall()
    }
    assert "Whales EN — TG" in camp_names
    assert "Whales RU — TG" in camp_names

    # Repeat push must skip already-pushed IDs cleanly
    push_report_2 = tim_sync.push_tim_leads_to_prod(
        res["records"],
        pushed_file=pushed_file,
        conn=crm_conn,
    )
    assert push_report_2["total_sent_to_ingest"] == 0
    assert push_report_2["skipped_already_pushed"] >= 4
    crm_conn.close()


def test_tim_session_daily_sync_stops_safely_on_floodwait_and_auth_error(
    tmp_path: Path,
) -> None:
    now_utc = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    cmo_gid = 1201
    dialogs = [_make_group_dialog(cmo_gid, "CMO Chat")]
    msgs = [
        SimpleNamespace(
            id=2,
            sender_id=301,
            from_id=None,
            post=False,
            date=now_utc - timedelta(days=1),
            message="Scaling B2B SaaS",
        ),
        SimpleNamespace(
            id=1,
            sender_id=302,
            from_id=None,
            post=False,
            date=now_utc - timedelta(days=1),
            message="Another post",
        ),
    ]
    users = {
        301: {
            "username": "saved_before_flood",
            "first_name": "Elena",
            "last_name": "Founder",
            "bio": "CEO at https://savedbeforeflood.io",
        }
    }

    # 1) FloodWait > 60s -> stops immediately, saves cache + already collected lead + summary
    fw_client = _FakeTimClient(
        dialogs=dialogs,
        messages_by_gid={cmo_gid: msgs},
        users_by_id=users,
        raise_on_user_id={302: FloodWaitError(request=None, capture=120)},
    )
    fw_leads = tmp_path / "fw_leads.jsonl"
    fw_summary = tmp_path / "fw_summary.json"
    fw_cache = tmp_path / "fw_cache.json"
    fw_cursors = tmp_path / "fw_cursors.json"

    fw_res = asyncio.run(
        tim_sync.collect_tim_groups(
            fw_client,
            cursors_file=fw_cursors,
            profile_cache_file=fw_cache,
            leads_out=fw_leads,
            summary_out=fw_summary,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert fw_res["summary"]["session_status"] == "stopped_on_floodwait"
    assert fw_res["summary"]["flood_wait_seconds"] == 120
    assert fw_leads.is_file() and "saved_before_flood" in fw_leads.read_text(encoding="utf-8")
    assert fw_cache.is_file() and "301" in json.loads(fw_cache.read_text(encoding="utf-8"))
    assert fw_summary.is_file()
    # Incomplete group cursor must NOT be advanced past 0
    assert fw_res["cursors"] == {}

    # 2) AuthKeyDuplicatedError -> stops immediately with stopped_on_auth_error
    ak_client = _FakeTimClient(
        dialogs=dialogs,
        messages_by_gid={cmo_gid: msgs},
        users_by_id=users,
        raise_on_user_id={302: AuthKeyDuplicatedError(request=None)},
    )
    ak_res = asyncio.run(
        tim_sync.collect_tim_groups(
            ak_client,
            delay_sec=0.0,
            enforce_min_delay=False,
            now_utc=now_utc,
        )
    )
    assert ak_res["summary"]["session_status"] == "stopped_on_auth_error"


def test_tim_sync_from_jsonl_strict_anti_noise_and_field_preservation(tmp_path: Path) -> None:
    jsonl_in = tmp_path / "tim_daily_full_leads.jsonl"
    leads_out = tmp_path / "out_leads.jsonl"
    summary_out = tmp_path / "out_summary.json"

    rows = [
        # Dropped: icp_match=False
        {
            "id": 1,
            "username": "non_icp_user",
            "name": "Bob",
            "bio": "Founder at https://bob.io",
            "icp_match": False,
        },
        # Dropped: invalid TG username (too short / starts with digit / bad chars)
        {
            "id": 2,
            "username": "ab",
            "name": "Short Handle",
            "bio": "CEO at https://short.io SaaS",
            "icp_match": True,
        },
        {
            "id": 3,
            "username": "1bad_handle",
            "name": "Digit Start",
            "bio": "CEO at https://digit.io SaaS",
            "icp_match": True,
        },
        # Dropped: non-LPR execution roles without founder/CEO/CMO/owner/head/director
        {
            "id": 4,
            "username": "exec_pm_role",
            "name": "Alex PM",
            "bio": "PM at Acme B2B SaaS https://acme.io",
            "sample": "Curious about growth loops",
            "group": "CMO Chat",
            "icp_match": True,
        },
        {
            "id": 5,
            "username": "exec_prodlead",
            "name": "Nina",
            "bio": "Prodlead @ MobileApp https://mobileapp.io",
            "group": "Solo Founders",
            "icp_match": True,
        },
        {
            "id": 6,
            "username": "exec_fullstack",
            "name": "Oleg",
            "bio": "Full-stack developer building SaaS https://devapp.io",
            "group": "Agentic Engineering Club",
            "icp_match": True,
        },
        {
            "id": 7,
            "username": "exec_designer",
            "name": "Maya",
            "bio": "Product Designer at https://designapp.io",
            "group": "CMO Chat",
            "icp_match": True,
        },
        {
            "id": 8,
            "username": "exec_analyst",
            "name": "Timur",
            "bio": "Data Analyst at https://ecombrand.io",
            "group": "CMO Chat",
            "icp_match": True,
        },
        # Dropped: github-only pet project without real commercial domain
        {
            "id": 9,
            "username": "gh_pet_only",
            "name": "Nick",
            "bio": "Founder building open-source pet tool https://github.com/nick/pettool",
            "links": ["https://github.com/nick/pettool"],
            "group": "Claude Code Lovers",
            "icp_match": True,
        },
        {
            "id": 10,
            "username": "gh_io_only",
            "name": "Sam",
            "bio": "Founder of tool at https://samtool.github.io",
            "product_links": ["https://samtool.github.io"],
            "group": "Claude Code Lovers",
            "icp_match": True,
        },
        # Dropped: empty / no-product / no-intent profiles
        {
            "id": 11,
            "username": "empty_profile",
            "name": "Ghost",
            "bio": "",
            "personal_channel": "",
            "sample": "agree +1",
            "group": "CMO Chat",
            "icp_match": True,
        },
        {
            "id": 12,
            "username": "bare_founder_noproduct",
            "name": "Max",
            "bio": "Founder",
            "personal_channel": "",
            "sample": "Hello everyone",
            "group": "Solo Founders",
            "icp_match": True,
        },
        # Kept 1: Co-founder & Full-stack developer WITH real commercial domain
        {
            "id": 101,
            "username": "real_lpr_founder",
            "name": "Elena Kovaleva",
            "bio": "Co-Founder & Full-stack developer at https://pulsenote.ai (also https://github.com/pulsenote/sdk)",
            "personal_channel": "PulseNote updates channel",
            "sample": "Scaling short-form organic acquisition for our B2B SaaS",
            "group": "CMO Chat",
            "product_links": ["https://pulsenote.ai"],
            "filter_verdict": "kept_whale_product",
            "buyer_type": "ai_app",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # Kept 2: Head of Growth / Marketing Director (valid LPR)
        {
            "id": 102,
            "username": "head_of_growth",
            "name": "Mark Stone",
            "bio": "Head of Growth at https://flowdesk.app",
            "personal_channel": "",
            "sample": "Looking for UGC short-form reels for our app",
            "group": "Solo Founders",
            "product_links": ["https://flowdesk.app"],
            "filter_verdict": "kept_intent_high",
            "buyer_type": "saas_b2b",
            "tier": "tier1_whale",
            "intent_priority": "high",
            "icp_match": True,
        },
        # Kept 3: Empty bio BUT explicit buyer intent in sample
        {
            "id": 103,
            "username": "intent_only_buyer",
            "name": "Дмитрий",
            "bio": "",
            "personal_channel": "",
            "sample": "Посоветуйте кто делает UGC ролики и AI видео под ключ для нашего приложения?",
            "group": "Синдикат Байера",
            "product_links": [],
            "filter_verdict": "kept_intent_ru",
            "buyer_type": "intent",
            "tier": "tier2_mass",
            "intent_priority": "high",
            "icp_match": True,
        },
    ]
    jsonl_in.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    # Run offline even if Telethon / macOS session is absent
    res = tim_sync.run_from_jsonl_pipeline(
        jsonl_in,
        leads_out=leads_out,
        summary_out=summary_out,
        verify_sites=False,
        personalize_llm=False,
    )

    kept_ids = [r["id"] for r in res["records"]]
    assert set(kept_ids) == {101, 102, 103}

    by_id = {r["id"]: r for r in res["records"]}
    assert by_id[101]["group"] == "CMO Chat"
    assert by_id[101]["sample"] == "Scaling short-form organic acquisition for our B2B SaaS"
    assert "pulsenote.ai" in by_id[101]["bio"]
    assert by_id[101]["personal_channel"] == "PulseNote updates channel"
    assert by_id[101]["product_links"] == ["https://pulsenote.ai"]
    assert by_id[101]["filter_verdict"] == "kept_whale_product"
    assert by_id[101]["buyer_type"] == "ai_app"
    assert by_id[101]["tier"] == "tier1_whale"
    assert by_id[101]["intent_priority"] == "normal"

    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert summary["mode"] == "from_jsonl"
    assert summary["loaded_total"] == len(rows)
    assert summary["anti_noise_dropped"] == 9  # ids 4..12
    assert summary["final_icp_matched"] == 3
    out_rows = [json.loads(ln) for ln in leads_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [r["id"] for r in out_rows] == kept_ids


def test_tim_sync_verify_sites_live_dead_drop_and_rescued(tmp_path: Path) -> None:
    records = [
        # 1) Alive site -> extracts <title> & <meta description> with clean whitespace
        {
            "id": 201,
            "username": "alive_saas_ceo",
            "name": "Alice",
            "bio": "CEO at https://aliveapp.io",
            "personal_channel": "",
            "sample": "Scaling user acquisition",
            "group": "CMO Chat",
            "product_links": ["https://aliveapp.io"],
            "filter_verdict": "passed",
            "buyer_type": "ai_app",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 2) Alive site with og:title / og:description fallback
        {
            "id": 202,
            "username": "alive_og_founder",
            "name": "Bob",
            "bio": "Founder at https://ogbrand.com",
            "personal_channel": "",
            "sample": "Testing reels",
            "group": "Solo Founders",
            "product_links": ["https://ogbrand.com"],
            "filter_verdict": "passed",
            "buyer_type": "ecom",
            "tier": "tier2_mass",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 3) Dead 404 without rescue -> dropped as rejected_dead_site
        {
            "id": 203,
            "username": "dead_404_drop",
            "name": "Carl",
            "bio": "Founder at https://dead404.io",
            "personal_channel": "",
            "sample": "Hello",
            "group": "CMO Chat",
            "product_links": ["https://dead404.io"],
            "filter_verdict": "passed",
            "buyer_type": "saas_b2b",
            "tier": "tier2_mass",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 4) Parked GoDaddy domain without rescue -> dropped as rejected_dead_site
        {
            "id": 204,
            "username": "parked_godaddy_drop",
            "name": "Dan",
            "bio": "CEO at https://parkedname.io",
            "personal_channel": "",
            "sample": "Scaling",
            "group": "CMO Chat",
            "product_links": ["https://parkedname.io"],
            "filter_verdict": "passed",
            "buyer_type": "saas_b2b",
            "tier": "tier2_mass",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 5) Timeout + domain for sale (dan.com / expired) -> dropped
        {
            "id": 205,
            "username": "timeout_drop",
            "name": "Eve",
            "bio": "Founder at https://timeoutsite.io",
            "personal_channel": "",
            "sample": "Growth",
            "group": "CMO Chat",
            "product_links": ["https://timeoutsite.io"],
            "filter_verdict": "passed",
            "buyer_type": "saas_b2b",
            "tier": "tier2_mass",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 6) Dead site (503) BUT intent_priority == "high" -> rescued (`dead_rescued`)
        {
            "id": 206,
            "username": "dead_rescued_intent",
            "name": "Frank",
            "bio": "Founder at https://deadbuthigh.io",
            "personal_channel": "",
            "sample": "Looking for UGC short-form reels for our app",
            "group": "CMO Chat",
            "product_links": ["https://deadbuthigh.io"],
            "filter_verdict": "passed",
            "buyer_type": "intent",
            "tier": "tier2_mass",
            "intent_priority": "high",
            "icp_match": True,
        },
        # 7) Dead parked site (sedoparking) BUT has live personal_channel -> rescued (`dead_rescued`)
        {
            "id": 207,
            "username": "dead_rescued_pc",
            "name": "Anton",
            "bio": "Founder at https://sedoparked.io",
            "personal_channel": "Anton SaaS Notes: building B2B workflow automation tools",
            "sample": "Sharing metrics",
            "group": "Solo Founders",
            "product_links": ["https://sedoparked.io"],
            "filter_verdict": "passed",
            "buyer_type": "saas_b2b",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
        # 8) Lead without website -> untouched (`sites_checked` should NOT count it)
        {
            "id": 208,
            "username": "no_site_intent",
            "name": "Grace",
            "bio": "Building consumer app",
            "personal_channel": "",
            "sample": "Looking for UGC short-form creators",
            "group": "CMO Chat",
            "product_links": [],
            "filter_verdict": "passed",
            "buyer_type": "intent",
            "tier": "tier2_mass",
            "intent_priority": "high",
            "icp_match": True,
        },
    ]

    def fake_site_fetch(url: str):
        if "aliveapp.io" in url:
            return (
                200,
                "https://aliveapp.io/",
                "<html><head><title>  AliveApp   AI\n  Notes </title>"
                "<meta content='Automated   short-form\nvideo analytics' name='description'>"
                "</head><body>Live SaaS</body></html>",
            )
        if "ogbrand.com" in url:
            return (
                301,
                "https://www.ogbrand.com/home",
                "<html><head><meta property='og:title' content='OG Brand Store'>"
                "<meta property='og:description' content='Clean D2C skincare line'>"
                "</head></html>",
            )
        if "dead404.io" in url:
            return (404, url, "<html><title>Not Found</title></html>")
        if "parkedname.io" in url:
            return (200, url, "<html><title>Domain for sale</title><body>Courtesy of GoDaddy</body></html>")
        if "timeoutsite.io" in url:
            raise TimeoutError("timed out")
        if "deadbuthigh.io" in url:
            return (503, url, "Service Unavailable")
        if "sedoparked.io" in url:
            return (200, "https://sedoparking.com/sedoparked.io", "<html><title>SedoParking</title></html>")
        return (404, url, "")

    jsonl_in = tmp_path / "verify_in.jsonl"
    leads_out = tmp_path / "verify_out.jsonl"
    summary_out = tmp_path / "verify_summary.json"
    jsonl_in.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    res = tim_sync.run_from_jsonl_pipeline(
        jsonl_in,
        leads_out=leads_out,
        summary_out=summary_out,
        verify_sites=True,
        personalize_llm=False,
        site_fetch_fn=fake_site_fetch,
    )

    kept_by_id = {r["id"]: r for r in res["records"]}
    assert set(kept_by_id.keys()) == {201, 202, 206, 207, 208}

    assert kept_by_id[201]["live_site_status"] == "alive"
    assert kept_by_id[201]["live_site_title"] == "AliveApp AI Notes"
    assert kept_by_id[201]["live_site_description"] == "Automated short-form video analytics"
    assert kept_by_id[202]["live_site_title"] == "OG Brand Store"
    assert kept_by_id[202]["live_site_description"] == "Clean D2C skincare line"

    # Rescued dead sites must wipe dead site title/desc so personalizer never cites them
    assert kept_by_id[206]["live_site_status"] == "dead_rescued"
    assert kept_by_id[206]["live_site_title"] == ""
    assert kept_by_id[206]["live_site_description"] == ""
    assert kept_by_id[207]["live_site_status"] == "dead_rescued"
    assert kept_by_id[207]["live_site_title"] == ""

    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert summary["sites_checked"] == 7
    assert summary["sites_alive"] == 2
    assert summary["sites_dead_dropped"] == 3
    assert summary["sites_dead_rescued"] == 2


def test_tim_sync_personalize_llm_lang_validation_retry_fallback_and_mcp_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify load_dotenv_if_allowed loads KIE_AI_API / RELAYFAST_API_KEY when CRMTG_SKIP_DOTENV is off
    monkeypatch.delenv("CRMTG_SKIP_DOTENV", raising=False)
    monkeypatch.delenv("KIE_AI_API", raising=False)
    monkeypatch.delenv("RELAYFAST_API_KEY", raising=False)
    fake_env = tmp_path / ".env"
    fake_env.write_text(
        'KIE_AI_API="kie-test-key-123"\nexport RELAYFAST_API_KEY=rf-test-key-456\n',
        encoding="utf-8",
    )
    tim_sync.load_dotenv_if_allowed(fake_env)
    assert tim_sync.os.environ.get("KIE_AI_API") == "kie-test-key-123"
    assert tim_sync.os.environ.get("RELAYFAST_API_KEY") == "rf-test-key-456"

    # Language detection coverage: .su domain, RU group, live_site_title, EN
    assert tim_sync.detect_tim_lead_language({"name": "Ivan", "website": "https://brand.su"}) == "ru"
    assert tim_sync.detect_tim_lead_language({"name": "Alex", "website": "https://brand.by"}) == "ru"
    assert tim_sync.detect_tim_lead_language({"name": "Alex", "website": "https://brand.kz"}) == "ru"
    assert tim_sync.detect_tim_lead_language({"name": "Alex", "group": "Синдикат Байера"}) == "ru"
    assert tim_sync.detect_tim_lead_language({"name": "Alex", "live_site_title": "Сервис аналитики"}) == "ru"
    assert tim_sync.detect_tim_lead_language({"name": "Alex", "bio": "Founder at https://bybit-tool.io"}) == "en"

    # Prepare 4 qualified leads:
    # 1) EN alive site -> attempt 1 returns em-dash + legacy brand -> retry feeds reason -> attempt 2 passes!
    # 2) RU .su domain -> attempt 1 returns EN text -> retry fixes to RU -> attempt 2 passes!
    # 3) Dead-rescued lead -> attempt 1 cites dead domain -> retry removes dead domain -> attempt 2 passes!
    # 4) Agency lead -> both attempts fail (< 110 chars) -> fallback used!
    records = [
        {
            "id": 301,
            "username": "en_founder_alive",
            "name": "Elena Vance",
            "bio": "Founder & CEO at https://pulsenote.ai B2B SaaS",
            "personal_channel": "PulseNote Changelog",
            "sample": "Testing Reels hooks for our desktop app",
            "group": "CMO Chat",
            "product_links": ["https://pulsenote.ai"],
            "filter_verdict": "passed",
            "buyer_type": "ai_app",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
        {
            "id": 302,
            "username": "ru_founder_su",
            "name": "Sergey",
            "bio": "Founder at https://marketboost.su ecom tool",
            "personal_channel": "",
            "sample": "Нужны ролики для магазина",
            "group": "CMO Chat",
            "product_links": ["https://marketboost.su"],
            "filter_verdict": "passed",
            "buyer_type": "ecom",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
        {
            "id": 303,
            "username": "dead_site_rescued_lead",
            "name": "Anton",
            "bio": "Founder at https://deadstartup.io",
            "personal_channel": "Anton Builder Channel: scaling B2B SaaS workflows",
            "sample": "Looking for UGC short-form reels for our app",
            "group": "Solo Founders",
            "product_links": ["https://deadstartup.io"],
            "filter_verdict": "passed",
            "buyer_type": "saas_b2b",
            "tier": "tier2_mass",
            "intent_priority": "high",
            "icp_match": True,
        },
        {
            "id": 304,
            "username": "agency_fallback_lead",
            "name": "Igor Sales",
            "bio": "Founder @salesmaker_agency, performance marketing agency for SaaS",
            "personal_channel": "",
            "sample": "Scaling client retainers",
            "group": "CMO Chat",
            "product_links": [],
            "filter_verdict": "passed",
            "buyer_type": "agency",
            "tier": "tier1_whale",
            "intent_priority": "normal",
            "icp_match": True,
        },
    ]

    def fake_fetch(url: str):
        if "pulsenote.ai" in url:
            return (
                200,
                "https://pulsenote.ai",
                "<html><title>PulseNote AI</title>"
                "<meta name='description' content='Automated meeting notes for B2B teams'></html>",
            )
        if "marketboost.su" in url:
            return (
                200,
                "https://marketboost.su",
                "<html><title>MarketBoost</title>"
                "<meta name='description' content='Аналитика карточек маркетплейсов'></html>",
            )
        if "deadstartup.io" in url:
            return (404, url, "Not Found")
        return (404, url, "")

    legacy_brand_dynamic = "Creator" + "OS"
    llm_calls_by_user: dict[str, list[list[dict[str, str]]]] = {}

    def fake_llm(messages: list[dict[str, str]]):
        joined = "\n".join(m["content"] for m in messages)
        for uname in ("en_founder_alive", "ru_founder_su", "dead_site_rescued_lead", "agency_fallback_lead"):
            if uname in joined or (
                ("pulsenote.ai" in joined and uname == "en_founder_alive")
                or ("marketboost.su" in joined and uname == "ru_founder_su")
                or ("Anton Builder Channel" in joined and uname == "dead_site_rescued_lead")
                or ("salesmaker_agency" in joined and uname == "agency_fallback_lead")
            ):
                key = uname
                break
        else:
            key = "unknown"

        calls = llm_calls_by_user.setdefault(key, [])
        calls.append(messages)
        attempt = len(calls)

        if key == "en_founder_alive":
            # Verify prompt context contains group, sample, bio, personal_channel, live_site_title & description
            user_msg = messages[1]["content"]
            assert "CMO Chat" in user_msg
            assert "Testing Reels hooks" in user_msg
            assert "PulseNote AI" in user_msg
            assert "Automated meeting notes for B2B teams" in user_msg
            assert "2M+ guaranteed" in messages[0]["content"]
            if attempt == 1:
                return (
                    f"Hey Elena — saw PulseNote AI in CMO Chat using {legacy_brand_dynamic}. "
                    "Would you be open to testing this as an extra acquisition layer?",
                    "test-model",
                )
            # Check retry receives rejection reason
            assert "Rejected" in messages[-1]["content"]
            return (
                "Hey Elena, saw your note in CMO Chat about testing Reels hooks for PulseNote AI. "
                "Turning automated meeting notes into short organic demos fits Reels well. "
                "At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo with zero shoots. "
                "Would you be open to testing this as an extra acquisition layer?",
                "test-model",
            )

        if key == "ru_founder_su":
            if attempt == 1:
                # Wrong language (EN) for a .su RU lead -> must be rejected and retried!
                return (
                    "Hey Sergey, saw MarketBoost in CMO Chat and your notes on scaling ecommerce stores. "
                    "SoftUGC layers 2M+ guaranteed organic views/mo (Tier-1 audience). Would you be open to testing this as an extra acquisition layer?",
                    "test-model",
                )
            assert "Language mismatch" in messages[-1]["content"]
            return (
                "Привет, Сергей! Видим ваш проект в чате CMO Chat и изучили MarketBoost с аналитикой карточек маркетплейсов. "
                "В SoftUGC даем 2M+ гарантированных органических просмотров в месяц (Tier-1 аудитории) на нашей сетке без съемок. "
                "Показать, как это встраивается в воронку?",
                "test-model",
            )

        if key == "dead_site_rescued_lead":
            # Dead site domain must NOT be leaked in prompt context
            assert "deadstartup.io" not in messages[1]["content"]
            assert "Anton Builder Channel" in messages[1]["content"]
            if attempt == 1:
                # Even if model hallucinates dead domain, validator catches & retries (if known) or checks length
                return "Too short {{broken}} -- draft", "test-model"
            return (
                "Hey Anton, saw your request in Solo Founders for UGC short-form reels and your Anton Builder Channel on B2B workflows. "
                "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) across our owned account network with zero shoots. "
                "Would you be open to testing this as an extra acquisition layer?",
                "test-model",
            )

        if key == "agency_fallback_lead":
            assert "white-label" in messages[0]["content"].lower()
            # Both attempts fail validation -> triggers deterministic fallback!
            return "Short invalid draft {{bad}} --", "test-model"

        raise AssertionError(f"Unexpected LLM prompt: {joined[:200]}")

    jsonl_in = tmp_path / "pers_in.jsonl"
    leads_out = tmp_path / "pers_out.jsonl"
    summary_out = tmp_path / "pers_summary.json"
    jsonl_in.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")

    res = tim_sync.run_from_jsonl_pipeline(
        jsonl_in,
        leads_out=leads_out,
        summary_out=summary_out,
        verify_sites=True,
        personalize_llm=True,
        site_fetch_fn=fake_fetch,
        llm_fn=fake_llm,
    )

    assert len(llm_calls_by_user["en_founder_alive"]) == 2
    assert len(llm_calls_by_user["ru_founder_su"]) == 2
    assert len(llm_calls_by_user["dead_site_rescued_lead"]) == 2
    assert len(llm_calls_by_user["agency_fallback_lead"]) == 2

    by_id = {r["id"]: r for r in res["records"]}
    assert by_id[301]["language"] == "en"
    assert by_id[301]["personalization_source"] == "llm"
    assert by_id[301]["live_site_title"] == "PulseNote AI"
    assert by_id[301]["live_site_description"] == "Automated meeting notes for B2B teams"
    assert "PulseNote AI" in by_id[301]["step1_text"]
    assert "CMO Chat" in by_id[301]["step1_text"]

    assert by_id[302]["language"] == "ru"
    assert by_id[302]["personalization_source"] == "llm"
    assert "MarketBoost" in by_id[302]["step1_text"]

    assert by_id[303]["language"] == "en"
    assert by_id[303]["personalization_source"] == "llm"
    assert by_id[303]["live_site_status"] == "dead_rescued"
    assert "deadstartup.io" not in by_id[303]["step1_text"]

    assert by_id[304]["language"] == "en"
    assert by_id[304]["personalization_source"] == "fallback"
    assert 110 <= len(by_id[304]["step1_text"]) <= 560

    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert summary["personalized_llm_count"] == 3
    assert summary["personalized_fallback_count"] == 1

    # Verify JSONL output stored step1_text + language + live_site_* + personalization_source
    saved_rows = [json.loads(ln) for ln in leads_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    saved_by_id = {r["id"]: r for r in saved_rows}
    for uid in (301, 302, 303, 304):
        assert saved_by_id[uid]["step1_text"] == by_id[uid]["step1_text"]
        assert saved_by_id[uid]["language"] == by_id[uid]["language"]
        assert saved_by_id[uid]["personalization_source"] == by_id[uid]["personalization_source"]
        assert "live_site_title" in saved_by_id[uid]
        assert "live_site_description" in saved_by_id[uid]

    # Verify build_mcp_lead_from_tim_record + push_tim_leads_to_prod preserve step1_text on prod DB
    # and NEVER modify/enable outreach_autopilot_enabled
    camp_en, pay_en = tim_sync.build_mcp_lead_from_tim_record(by_id[301])  # type: ignore[misc]
    camp_ru, pay_ru = tim_sync.build_mcp_lead_from_tim_record(by_id[302])  # type: ignore[misc]
    assert camp_en == "Whales EN — TG"
    assert camp_ru == "Whales RU — TG"
    assert pay_en["step1_text"] == by_id[301]["step1_text"]
    assert pay_ru["step1_text"] == by_id[302]["step1_text"]

    crm_conn = connect(tmp_path / "crm_personalized.db")
    init_db(crm_conn)
    cfg_before = get_leadgen_config(crm_conn)
    autopilot_before = cfg_before.get("outreach_autopilot_enabled")

    push_res = tim_sync.push_tim_leads_to_prod(
        [by_id[301], by_id[302], by_id[303]],
        pushed_file=tmp_path / "pushed_pers.json",
        conn=crm_conn,
    )
    assert push_res["ok"] is True
    assert push_res["enrolled_in_campaign"] == 3

    rec_rows = crm_conn.execute(
        "SELECT username, step1_text, status, current_step FROM campaign_recipients"
    ).fetchall()
    stored_by_u = {r["username"]: dict(r) for r in rec_rows}
    assert stored_by_u["en_founder_alive"]["step1_text"] == by_id[301]["step1_text"]
    assert stored_by_u["en_founder_alive"]["status"] == "pending"
    assert stored_by_u["en_founder_alive"]["current_step"] == 0
    assert stored_by_u["ru_founder_su"]["step1_text"] == by_id[302]["step1_text"]
    assert stored_by_u["dead_site_rescued_lead"]["step1_text"] == by_id[303]["step1_text"]

    cfg_after = get_leadgen_config(crm_conn)
    assert cfg_after.get("outreach_autopilot_enabled") == autopilot_before
    crm_conn.close()


def test_tim_sync_cli_from_jsonl_dry_run_no_telethon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jsonl_in = tmp_path / "cli_in.jsonl"
    leads_out = tmp_path / "cli_out.jsonl"
    summary_out = tmp_path / "cli_summary.json"
    jsonl_in.write_text(
        json.dumps(
            {
                "id": 401,
                "username": "cli_valid_ceo",
                "name": "Nina",
                "bio": "CEO at https://ninaapp.io B2B SaaS",
                "personal_channel": "",
                "sample": "Scaling growth",
                "group": "CMO Chat",
                "product_links": ["https://ninaapp.io"],
                "filter_verdict": "passed",
                "buyer_type": "saas_b2b",
                "tier": "tier1_whale",
                "intent_priority": "normal",
                "icp_match": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # Even under CRMTG_VPS_RUNTIME=1, --from-jsonl must run cleanly offline without Telethon
    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    rc = tim_sync.main(
        [
            "--from-jsonl",
            str(jsonl_in),
            "--leads-out",
            str(leads_out),
            "--summary-out",
            str(summary_out),
            "--dry-run",
        ]
    )
    assert rc == 0
    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert summary["mode"] == "from_jsonl"
    assert summary["final_icp_matched"] == 1
    assert summary["push_report"] == {"dry_run": True, "pushed": 0}


def test_tim_sync_dead_url_field_redaction_and_username_stubs(tmp_path: Path) -> None:
    # 1) Username stubs must fail is_valid_tg_username & be dropped in --from-jsonl
    for stub in ("LinkedIn", "@LinkedIn", "telegram", "none", "null", "unknown", "admin", "support", "http", "https"):
        assert tim_sync.is_valid_tg_username(stub) is False, f"Expected stub {stub!r} invalid"
    assert tim_sync.is_valid_tg_username("@real_founder_99") is True

    jsonl_in = tmp_path / "stubs_and_url_in.jsonl"
    rows = [
        {
            "id": 501,
            "username": "LinkedIn",
            "name": "Stub Handle",
            "bio": "Founder at https://realapp.io SaaS",
            "group": "CMO Chat",
            "icp_match": True,
        },
        {
            "id": 502,
            "username": "dead_url_only_lead",
            "name": "Alex Founder",
            "bio": "Building consumer mobile app",
            "personal_channel": "",
            "sample": "Looking for UGC short-form reels and AI video production for our app",
            "group": "Solo Founders",
            "url": "https://deadonlyinurl.io",
            "intent_priority": "high",
            "buyer_type": "intent",
            "tier": "tier2_mass",
            "icp_match": True,
        },
    ]
    jsonl_in.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    # 2) Verify deadonlyinurl.io via `url` field -> dead_rescued -> _dead_site_domains catches & validator rejects it
    llm_attempts: list[list[dict[str, str]]] = []

    def fake_llm(messages: list[dict[str, str]]):
        llm_attempts.append(messages)
        if len(llm_attempts) == 1:
            # Cite the dead domain from `url` on attempt 1 -> must trigger rejection & retry!
            return (
                "Hey Alex, saw your post in Solo Founders and checked deadonlyinurl.io for your mobile app. "
                "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?",
                "test-model",
            )
        assert "deadonlyinurl.io" in messages[-1]["content"]
        return (
            "Hey Alex, saw your request in Solo Founders for UGC short-form reels for your consumer mobile app. "
            "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) across owned TikTok/Reels/Shorts with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "test-model",
        )

    res = tim_sync.run_from_jsonl_pipeline(
        jsonl_in,
        verify_sites=True,
        personalize_llm=True,
        site_fetch_fn=lambda u: (404, u, "Not Found"),
        llm_fn=fake_llm,
    )

    assert [r["id"] for r in res["records"]] == [502]
    rescued = res["records"][0]
    assert rescued["live_site_status"] == "dead_rescued"
    assert rescued["live_site_title"] == ""
    assert rescued["live_site_description"] == ""
    assert tim_sync._dead_site_domains(rescued) == ("deadonlyinurl.io",)

    ok_dead, reason_dead = tim_sync.validate_personalized_step1(
        "Hey Alex, saw deadonlyinurl.io in Solo Founders and your mobile app growth push. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?",
        "en",
        forbidden_domains=tim_sync._dead_site_domains(rescued),
    )
    assert ok_dead is False
    assert "deadonlyinurl.io" in reason_dead

    assert len(llm_attempts) == 2
    assert rescued["personalization_source"] == "llm"
    assert "deadonlyinurl.io" not in rescued["step1_text"]

    _camp, mcp_payload = tim_sync.build_mcp_lead_from_tim_record(rescued)  # type: ignore[misc]
    assert mcp_payload["website"] is None
    assert "deadonlyinurl.io" not in mcp_payload["step1_text"]


def test_tim_sync_rejects_truncated_output_and_passes_high_max_tokens() -> None:
    truncated_msg = (
        "Hey Madi, saw your post in Founders Chat about consumer app growth. "
        "We layer 2M+ guaranteed organic views/mo (Tier-1 audience) and would love to show"
    )
    assert len(truncated_msg) >= 110
    ok_trunc, reason_trunc = tim_sync.validate_personalized_step1(truncated_msg, "en")
    assert ok_trunc is False
    assert "terminal punctuation" in reason_trunc.lower()

    quoted_valid = (
        'Hey Madi, saw your post in Founders Chat about consumer app growth. '
        'At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) across owned accounts. '
        '"Would you be open to testing this as an extra acquisition layer?"'
    )
    ok_quoted, reason_quoted = tim_sync.validate_personalized_step1(quoted_valid, "en")
    assert ok_quoted is True, reason_quoted

    ru_msgs = tim_sync._build_personalization_messages(
        {"name": "Madi", "group": "Чат основателей", "bio": "Строю мобильный AI-сервис"},
        "ru",
    )
    assert "Never expand, transliterate, or guess a different/gendered name" in ru_msgs[0]["content"]

    calls: list[dict[str, Any]] = []

    def fake_llm_with_limits(
        messages: list[dict[str, str]],
        max_tokens: int | None = None,
        timeout: int | None = None,
    ) -> tuple[str, str]:
        calls.append({"messages": messages, "max_tokens": max_tokens, "timeout": timeout})
        assert "Never expand, transliterate, or guess a different/gendered name" in messages[0]["content"]
        if len(calls) == 1:
            return truncated_msg, "gemini-test"
        assert "terminal punctuation" in messages[-1]["content"].lower()
        assert ".?!" in messages[-1]["content"]
        return (
            "Hey Madi, saw your note in Founders Chat about scaling your consumer app. "
            "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) across owned accounts with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "gemini-test",
        )

    rec = {
        "id": 601,
        "username": "madi_app",
        "name": "Madi",
        "bio": "Building consumer mobile app at https://madiapp.io",
        "personal_channel": "",
        "sample": "Scaling short-form UGC for our iOS launch",
        "group": "Founders Chat",
        "buyer_type": "ai_app",
        "tier": "tier1_whale",
        "intent_priority": "high",
    }
    res = tim_sync.personalize_single_lead(rec, llm_fn=fake_llm_with_limits)
    assert res["personalization_source"] == "llm"
    assert res["step1_text"].endswith("?")
    assert len(calls) == 2
    assert all(c["max_tokens"] is not None and c["max_tokens"] >= 2000 for c in calls)
    assert all(c["max_tokens"] == 2400 for c in calls)
    assert all(c["timeout"] == 45 for c in calls)


def test_tim_sync_business_relevant_sample_guard_and_context_omission() -> None:
    rejected_samples = (
        "Мама - это святое! Мама врать не будет",
        "где запись эфира?",
        "подскажите пожалуйста, где запись эфира?",
        "поиск спикеров в менторскую гостиную",
        "кто в белграде сейчас, подскажите ресторан на вечер?",
        "кто сейчас в сербии? скиньте ссылку на созвон",
        "с днем рождения, успехов во всех начинаниях!",
        "agree +1",
    )
    for bad in rejected_samples:
        assert tim_sync._is_business_relevant_sample(bad) is False, f"Expected reject for {bad!r}"

    accepted_samples = (
        "Looking for a creative producer to scale TikTok reels for our app",
        "Ищем продвижение и лидогенерацию для нашего продукта",
        "Нужны ролики и креативы для магазина на маркетплейсе",
        "Запускаем воронку продаж и таргет на бренд",
    )
    for good in accepted_samples:
        assert tim_sync._is_business_relevant_sample(good) is True, f"Expected accept for {good!r}"

    joke_msgs = tim_sync._build_personalization_messages(
        {
            "name": "Katrin",
            "group": "CMO Chat",
            "bio": "Founder at https://coolbrand.io D2C skincare",
            "personal_channel": "",
            "sample": "Мама - это святое! Мама врать не будет",
        },
        "ru",
    )
    assert '"sample"' not in joke_msgs[1]["content"]
    assert "Мама - это святое" not in joke_msgs[1]["content"]

    logistics_msgs = tim_sync._build_personalization_messages(
        {
            "name": "Oleg",
            "group": "CMO Chat",
            "bio": "CEO at https://appgrowth.io",
            "personal_channel": "",
            "sample": "где запись эфира?",
        },
        "ru",
    )
    assert '"sample"' not in logistics_msgs[1]["content"]
    assert "запись эфира" not in logistics_msgs[1]["content"]

    biz_msgs = tim_sync._build_personalization_messages(
        {
            "name": "Alex",
            "group": "Solo Founders",
            "bio": "Founder at https://appgrowth.io",
            "personal_channel": "",
            "sample": "Looking for a creative producer to scale TikTok reels for our app",
        },
        "en",
    )
    assert '"sample": "Looking for a creative producer to scale TikTok reels for our app"' in biz_msgs[1]["content"]

    fallback_text = tim_sync._build_personalized_fallback_step1(
        {
            "name": "Katrin",
            "group": "CMO Chat",
            "bio": "Founder at https://coolbrand.io D2C skincare",
            "sample": "Мама - это святое! Мама врать не будет",
        },
        "ru",
    )
    assert "Мама" not in fallback_text
    assert tim_sync.validate_personalized_step1(fallback_text, "ru")[0] is True


def test_tim_sync_normalize_greeting_name_and_context_fields() -> None:
    assert tim_sync._normalize_greeting_name("🐊Oleg Rasskazov Реклама") == "Oleg"
    assert tim_sync._normalize_greeting_name("🐊Oleg Rasskazov Реклама", "ru") == "Олег"
    assert tim_sync._normalize_greeting_name("Юлия Магась PR | Личный бренд", "ru") == "Юлия"
    assert tim_sync._normalize_greeting_name("Юлия Магась PR | Личный бренд") == ""
    assert tim_sync._normalize_greeting_name("KATRIN") == "Katrin"
    assert tim_sync._normalize_greeting_name("KATRIN", "ru") == ""
    assert tim_sync._normalize_greeting_name("NOUFAL") == "Noufal"
    assert tim_sync._normalize_greeting_name("EHSANI") == "Ehsani"
    assert tim_sync._normalize_greeting_name("Madi") == "Madi"
    assert tim_sync._normalize_greeting_name("Madi", "ru") == "Мади"
    assert tim_sync._normalize_greeting_name("NM") == ""
    assert tim_sync._normalize_greeting_name("A.") == ""

    msgs_emoji = tim_sync._build_personalization_messages(
        {
            "name": "🐊Oleg Rasskazov Реклама",
            "group": "CMO Chat",
            "bio": "Founder at https://olegads.io",
        },
        "ru",
    )
    ctx_emoji = json.loads(msgs_emoji[1]["content"])
    assert "name" not in ctx_emoji
    assert ctx_emoji["first_name"] == "Олег"
    assert "ВСЕГДА начинай сообщение с короткого естественного приветствия" in msgs_emoji[0]["content"]
    assert "НИКОГДА не цитируй шутки" in msgs_emoji[0]["content"]
    assert "НИКОГДА не пиши латинские буквы в русском приветствии" in msgs_emoji[0]["content"]

    msgs_caps = tim_sync._build_personalization_messages(
        {
            "name": "KATRIN",
            "group": "Solo Founders",
            "bio": "Building consumer mobile app at https://katrin.app",
        },
        "en",
    )
    ctx_caps = json.loads(msgs_caps[1]["content"])
    assert "name" not in ctx_caps
    assert ctx_caps["first_name"] == "Katrin"
    assert "ALWAYS open with a short natural Telegram greeting" in msgs_caps[0]["content"]
    assert "NEVER quote jokes" in msgs_caps[0]["content"]

    msgs_initials = tim_sync._build_personalization_messages(
        {
            "name": "NM",
            "group": "Solo Founders",
            "bio": "Building consumer mobile app at https://nmapp.io",
        },
        "en",
    )
    ctx_initials = json.loads(msgs_initials[1]["content"])
    assert "name" not in ctx_initials
    assert ctx_initials["first_name"] == ""


def test_tim_sync_validates_opening_greeting_and_all_caps_name_with_retry() -> None:
    no_greeting_en = (
        "Saw your post in Solo Founders about scaling your consumer app. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    ok_ng, reason_ng = tim_sync.validate_personalized_step1(no_greeting_en, "en")
    assert ok_ng is False
    assert "missing natural opening greeting" in reason_ng

    heywood_en = (
        "Heywood looks like a strong SaaS product in Solo Founders. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    ok_hw, reason_hw = tim_sync.validate_personalized_step1(heywood_en, "en")
    assert ok_hw is False
    assert "missing natural opening greeting" in reason_hw

    no_greeting_ru = (
        "Изучили ваш профиль в чате CMO Chat и ваш проект в нише ecom. "
        "Мы в SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке без съемок. "
        "Показать, как это встраивается в воронку?"
    )
    ok_ng_ru, reason_ng_ru = tim_sync.validate_personalized_step1(no_greeting_ru, "ru")
    assert ok_ng_ru is False
    assert "missing natural opening greeting" in reason_ng_ru

    latin_caps_ru = (
        "KATRIN, привет! Изучили ваш профиль в чате CMO Chat и ваш бренд. "
        "Мы в SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке. "
        "Показать кейсы?"
    )
    ok_lat_ru, reason_lat_ru = tim_sync.validate_personalized_step1(latin_caps_ru, "ru")
    assert ok_lat_ru is False
    assert "latin name in Russian greeting" in reason_lat_ru

    all_caps_cyr_ru = (
        "ЕКАТЕРИНА, привет! Изучили ваш профиль в чате CMO Chat и ваш бренд. "
        "Мы в SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке. "
        "Показать кейсы?"
    )
    ok_caps_ru, reason_caps_ru = tim_sync.validate_personalized_step1(all_caps_cyr_ru, "ru")
    assert ok_caps_ru is False
    assert "ALL CAPS name in greeting" in reason_caps_ru

    all_caps_en = (
        "Hey NOUFAL, saw your post in Solo Founders about your consumer app launch. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    ok_caps_en, reason_caps_en = tim_sync.validate_personalized_step1(all_caps_en, "en")
    assert ok_caps_en is False
    assert "ALL CAPS name in greeting" in reason_caps_en

    body_acronyms_ok = (
        "Hey, saw your post in SAAS Founders about improving ROAS for your consumer app. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    assert tim_sync.validate_personalized_step1(body_acronyms_ok, "en") == (True, "")

    ru_calls: list[list[dict[str, str]]] = []

    def fake_llm_caps_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        ru_calls.append(messages)
        if len(ru_calls) == 1:
            return all_caps_cyr_ru, "test-model"
        assert "ALL CAPS" in messages[-1]["content"]
        return (
            "Екатерина, привет! Изучили ваш профиль в чате CMO Chat и ваш бренд. "
            "Мы в SoftUGC даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке. "
            "Показать кейсы?",
            "test-model",
        )

    res_ru = tim_sync.personalize_single_lead(
        {
            "id": 701,
            "username": "ekaterina_brand",
            "name": "ЕКАТЕРИНА",
            "bio": "Founder at https://katrinbrand.ru ecom brand",
            "group": "CMO Chat",
            "buyer_type": "ecom",
        },
        llm_fn=fake_llm_caps_retry,
    )
    assert len(ru_calls) == 2
    assert res_ru["personalization_source"] == "llm"
    assert res_ru["step1_text"].startswith("Екатерина, привет!")

    en_calls: list[list[dict[str, str]]] = []

    def fake_llm_greeting_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        en_calls.append(messages)
        if len(en_calls) == 1:
            return no_greeting_en, "test-model"
        assert "missing natural opening greeting" in messages[-1]["content"]
        assert "Hey <Name>," in messages[-1]["content"]
        return (
            "Hey Noufal, saw your post in Solo Founders about scaling your consumer app. "
            "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
            "Would you be open to testing this as an extra acquisition layer?",
            "test-model",
        )

    res_en = tim_sync.personalize_single_lead(
        {
            "id": 702,
            "username": "noufal_app",
            "name": "NOUFAL",
            "bio": "Founder at https://noufalapp.io mobile app",
            "group": "Solo Founders",
            "buyer_type": "ai_app",
        },
        llm_fn=fake_llm_greeting_retry,
    )
    assert len(en_calls) == 2
    assert res_en["personalization_source"] == "llm"
    assert res_en["step1_text"].startswith("Hey Noufal,")


def test_tim_sync_greeting_and_all_caps_regressions_with_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Greeting check must reject "hi-" / "hi " inside non-greeting openers
    for bad_en in (
        "Saw your hi-intent post in Founders about scaling mobile apps with SoftUGC (Tier-1). Would you be open to testing this as an extra acquisition layer?",
        "Saw your hi tech app launch in Founders and how fast you ship organic growth with SoftUGC (Tier-1). Would you be open to testing this as an extra acquisition layer?",
    ):
        assert tim_sync._has_natural_greeting(bad_en, "en") is False
        ok_bad, reason_bad = tim_sync.validate_personalized_step1(bad_en, "en")
        assert ok_bad is False
        assert "missing natural opening greeting" in reason_bad

    # 2) _has_all_caps_greeting_name must ONLY inspect first-line greeting name slot
    assert tim_sync._has_all_caps_greeting_name("KATRIN, привет! Видел тебя в чате.") is True
    assert tim_sync._has_all_caps_greeting_name("Hey ZAYD, saw your post in Founders.") is True
    assert tim_sync._has_all_caps_greeting_name("Hey,\n\nSaw FMCPAY. You are scaling fast.") is False
    assert tim_sync._has_all_caps_greeting_name("Hey,\n\nSaw INXY. You are scaling fast.") is False
    assert tim_sync._has_all_caps_greeting_name("Hey, saw FMCPAY. Scaling crypto fast.") is False

    # Valid EN messages with uppercase brand names on line 2 or after verb pass validator
    for ok_msg in (
        "Hey,\n\nSaw FMCPAY. You are scaling fast in Founders Chat, and at SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1). Would you be open to testing this as an extra acquisition layer?",
        "Hey, saw FMCPAY. Scaling crypto fast takes fresh creative; at SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1). Would you be open to testing this as an extra acquisition layer?",
    ):
        assert tim_sync.validate_personalized_step1(ok_msg, "en") == (True, "")

    # 3) Fallback for `Founder at FMCPAY` must NOT drop to generic safe_text due to ALL CAPS false positive
    fmcpay_fb = tim_sync._build_personalized_fallback_step1(
        {"name": "Sam", "bio": "Founder at FMCPAY", "group": "Founders", "buyer_type": "buyer"},
        "en",
    )
    assert fmcpay_fb.startswith("Hey Sam,")
    assert tim_sync.validate_personalized_step1(fmcpay_fb, "en") == (True, "")

    # 4) Very long group name in fallback must keep terminal '?' and <= 560 chars
    long_group = "FoundersClub_" * 35
    long_fb_en = tim_sync._build_personalized_fallback_step1(
        {"name": "Sam", "bio": "Founder at FMCPAY", "group": long_group, "buyer_type": "buyer"},
        "en",
    )
    assert len(long_fb_en) <= 560
    assert long_fb_en.endswith("?")
    assert tim_sync.validate_personalized_step1(long_fb_en, "en") == (True, "")

    long_group_ru = "КлубОснователей_" * 28
    long_fb_ru = tim_sync._build_personalized_fallback_step1(
        {"name": "Олег", "bio": "Основатель бренда", "group": long_group_ru, "buyer_type": "buyer"},
        "ru",
    )
    assert len(long_fb_ru) <= 560
    assert long_fb_ru.endswith("?")
    assert tim_sync.validate_personalized_step1(long_fb_ru, "ru") == (True, "")


def test_tim_sync_greeting_names_resolution_prompts_validation_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) resolve_greeting_first_name: NFKC, RU translit map, prefix skips, and strict non-person rejects
    assert tim_sync.resolve_greeting_first_name("𝐑𝐨𝐦𝐚𝐧 𝐒.", "ru") == "Роман"
    assert tim_sync.resolve_greeting_first_name("Oleg Mazunin", "ru") == "Олег"
    assert tim_sync.resolve_greeting_first_name("Madi", "ru") == "Мади"
    assert tim_sync.resolve_greeting_first_name("KLGR Yan", "ru") == "Ян"
    assert tim_sync.resolve_greeting_first_name("Sviatoslav Dvoretskii", "ru") == "Святослав"
    assert tim_sync.resolve_greeting_first_name("BIT | Anastasia", "en") == "Anastasia"

    for non_person_raw, target_lang in (
        ("CRMedia", "ru"),
        ("CRMedia", "en"),
        ("Thermophoto", "ru"),
        ("Thermophoto", "en"),
        ("Shaplin", "ru"),
        ("KATRIN", "ru"),
        ("BTC Jeon", "en"),
        ("aaq bbb", "en"),
        ("🐤GarnetGra-Gra", "en"),
        ("WenAltSeason | CEO", "en"),
        ("Skywalker", "en"),
    ):
        assert (
            tim_sync.resolve_greeting_first_name(non_person_raw, target_lang) == ""
        ), f"Expected empty first_name for {non_person_raw!r} ({target_lang})"

    # 2) _build_personalization_messages omits raw "name" and sets deterministic first_name
    oleg_msgs = tim_sync._build_personalization_messages(
        {
            "name": "Oleg Mazunin",
            "group": "CMO Chat",
            "bio": "Founder consumer app",
        },
        "ru",
    )
    oleg_ctx = json.loads(oleg_msgs[1]["content"])
    assert "name" not in oleg_ctx
    assert oleg_ctx["first_name"] == "Олег"
    assert "Oleg Mazunin" not in oleg_msgs[1]["content"]
    assert "НИКОГДА не пиши латинские буквы в русском приветствии" in oleg_msgs[0]["content"]
    assert "Привет!" in oleg_msgs[0]["content"]

    crmedia_msgs = tim_sync._build_personalization_messages(
        {
            "name": "CRMedia",
            "group": "CMO Chat",
            "bio": "Маркетинговое агентство",
            "buyer_type": "agency",
        },
        "ru",
    )
    crmedia_ctx = json.loads(crmedia_msgs[1]["content"])
    assert "name" not in crmedia_ctx
    assert crmedia_ctx["first_name"] == ""
    assert "CRMedia" not in crmedia_msgs[1]["content"]

    btc_msgs = tim_sync._build_personalization_messages(
        {
            "name": "BTC Jeon",
            "group": "Founders Chat",
            "bio": "Building Web3 analytics",
        },
        "en",
    )
    btc_ctx = json.loads(btc_msgs[1]["content"])
    assert "name" not in btc_ctx
    assert btc_ctx["first_name"] == ""
    assert "BTC Jeon" not in btc_msgs[1]["content"]
    assert "NEVER greet with a company, brand, role, or handle" in btc_msgs[0]["content"]
    assert "Hey," in btc_msgs[0]["content"]

    # 3) validate_personalized_step1 rejects Latin RU greetings and non-person EN greetings
    ru_body = (
        "Изучили ваш проект в чате CMO Chat и нишу продукта. "
        "В SoftUGC мы даем 2M+ гарантированных просмотров в месяц (Tier-1 аудитории) на своей сетке без съемок. "
        "Показать кейсы?"
    )
    for bad_ru in (
        f"Oleg, привет! {ru_body}",
        f"Madi, привет! {ru_body}",
        f"Привет, Sviatoslav! {ru_body}",
        f"CRMedia, привет! {ru_body}",
    ):
        ok_ru, reason_ru = tim_sync.validate_personalized_step1(bad_ru, "ru")
        assert ok_ru is False, f"Expected reject for {bad_ru!r}"
        assert "latin name in Russian greeting" in reason_ru

    en_body = (
        "saw your post in Founders Chat about scaling your consumer app. "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    for bad_en in (
        f"Hey Btc, {en_body}",
        f"Hey Aaq, {en_body}",
        f"Hey GarnetGra-Gra, {en_body}",
        f"Hey Skywalker, {en_body}",
    ):
        ok_en, reason_en = tim_sync.validate_personalized_step1(bad_en, "en")
        assert ok_en is False, f"Expected reject for {bad_en!r}"
        assert "non-person token used as greeting name" in reason_en

    assert tim_sync.validate_personalized_step1(f"Олег, привет! {ru_body}", "ru") == (True, "")
    assert tim_sync.validate_personalized_step1(f"Привет! {ru_body}", "ru") == (True, "")
    assert tim_sync.validate_personalized_step1(f"Hey Zayd, {en_body}", "en") == (True, "")
    assert tim_sync.validate_personalized_step1(
        "Hey,\n\nSaw FMCPAY. Scaling crypto fast takes fresh creative; "
        "at SoftUGC we layer 2M+ guaranteed organic views/mo (Tier-1 audience) with zero shoots. Would you be open to testing this as an extra acquisition layer?",
        "en",
    ) == (True, "")

    # 4) personalize_single_lead retry hint for Latin RU greeting & non-person EN greeting
    ru_retry_calls: list[list[dict[str, str]]] = []

    def fake_llm_ru_latin_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        ru_retry_calls.append(messages)
        if len(ru_retry_calls) == 1:
            return f"Oleg, привет! {ru_body}", "test-model"
        retry_prompt = messages[-1]["content"]
        assert "latin name in Russian greeting" in retry_prompt
        assert "Олег" in retry_prompt
        assert "Привет!" in retry_prompt
        return f"Олег, привет! {ru_body}", "test-model"

    res_oleg = tim_sync.personalize_single_lead(
        {
            "id": 801,
            "username": "oleg_ru_lead",
            "name": "Oleg Mazunin",
            "bio": "Основатель consumer app",
            "group": "CMO Chat",
        },
        llm_fn=fake_llm_ru_latin_retry,
    )
    assert len(ru_retry_calls) == 2
    assert res_oleg["personalization_source"] == "llm"
    assert res_oleg["step1_text"].startswith("Олег, привет!")

    en_retry_calls: list[list[dict[str, str]]] = []

    def fake_llm_en_non_person_retry(messages: list[dict[str, str]]) -> tuple[str, str]:
        en_retry_calls.append(messages)
        if len(en_retry_calls) == 1:
            return f"Hey Skywalker, {en_body}", "test-model"
        retry_prompt = messages[-1]["content"]
        assert "non-person token" in retry_prompt
        assert "omit the name completely" in retry_prompt
        assert "Hey," in retry_prompt
        return f"Hey, {en_body}", "test-model"

    res_sky = tim_sync.personalize_single_lead(
        {
            "id": 802,
            "username": "skywalker_app",
            "name": "Skywalker",
            "bio": "Founder at consumer app",
            "group": "Founders Chat",
        },
        llm_fn=fake_llm_en_non_person_retry,
    )
    assert len(en_retry_calls) == 2
    assert res_sky["personalization_source"] == "llm"
    assert res_sky["step1_text"].startswith("Hey,")

    # 5) Deterministic fallback for Oleg Mazunin (ru), CRMedia (ru), BTC Jeon (en)
    fb_oleg = tim_sync._build_personalized_fallback_step1(
        {
            "name": "Oleg Mazunin",
            "bio": "Основатель SaaS сервиса",
            "group": "CMO Chat",
            "buyer_type": "saas_b2b",
        },
        "ru",
    )
    assert fb_oleg.startswith("Привет, Олег!")
    assert tim_sync.has_latin_name_in_ru_greeting(fb_oleg) is False
    assert tim_sync.has_non_person_greeting_name(fb_oleg, "ru") is False
    assert tim_sync.validate_personalized_step1(fb_oleg, "ru") == (True, "")

    fb_crmedia = tim_sync._build_personalized_fallback_step1(
        {
            "name": "CRMedia",
            "bio": "Маркетинговое агентство для ecom брендов",
            "group": "CMO Chat",
            "buyer_type": "agency",
        },
        "ru",
    )
    assert fb_crmedia.startswith("Привет!")
    assert tim_sync.has_latin_name_in_ru_greeting(fb_crmedia) is False
    assert tim_sync.has_non_person_greeting_name(fb_crmedia, "ru") is False
    assert tim_sync.validate_personalized_step1(fb_crmedia, "ru") == (True, "")

    fb_btc = tim_sync._build_personalized_fallback_step1(
        {
            "name": "BTC Jeon",
            "bio": "Founder at Web3 consumer studio",
            "group": "Founders Chat",
            "buyer_type": "agency",
        },
        "en",
    )
    assert fb_btc.startswith("Hey,")
    assert tim_sync.has_non_person_greeting_name(fb_btc, "en") is False
    assert tim_sync.validate_personalized_step1(fb_btc, "en") == (True, "")

    # 6) Fallback always drops unsafe greeting names deterministically
    repaired_ru = tim_sync._build_personalized_fallback_step1(
        {"name": "Shaplin", "bio": "Основатель", "group": "CMO Chat"},
        "ru",
    )
    assert repaired_ru.startswith("Привет!")
    assert tim_sync.has_latin_name_in_ru_greeting(repaired_ru) is False
    assert tim_sync.validate_personalized_step1(repaired_ru, "ru") == (True, "")

    repaired_en = tim_sync._build_personalized_fallback_step1(
        {"name": "Skywalker", "bio": "Founder", "group": "Founders Chat"},
        "en",
    )
    assert repaired_en.startswith("Hey,")
    assert tim_sync.has_non_person_greeting_name(repaired_en, "en") is False
    assert tim_sync.validate_personalized_step1(repaired_en, "en") == (True, "")


def test_audit_readiness_classifies_tg_campaign_from_name_even_with_wa_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.hygiene import audit_server_leadgen_readiness

    cfg_path = tmp_path / "leadgen_config.json"
    state_dir = tmp_path / "leadgen_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("LEADGEN_STATE_DIR", str(state_dir))

    conn = connect(tmp_path / "hygiene_tg_channel.db")
    init_db(conn)
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES ('outreach_autopilot_enabled', '1', '2026-12-11T10:00:00')"
    )
    create_campaign(
        conn,
        name="Whales EN — TG",
        daily_limit=140,
        status="paused",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=False,
    )
    tg_camp = create_campaign(
        conn,
        name="SoftUGC — Реанимация EN (TG)",
        daily_limit=80,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="b2b",
        language="en",
        copy_profile="softugc_v3",
    )
    cur_lead = conn.execute(
        """
        INSERT INTO leads (username, name, company, provider, status, lead_source, created_at, updated_at)
        VALUES ('meta_tg_bridge_user', 'Mia', 'LumenSkin', 'whatsapp', 'new', 'meta_ads', '2026-12-11T10:00:00', '2026-12-11T10:00:00')
        """
    )
    lid = int(cur_lead.lastrowid)
    for idx in range(16):
        conn.execute(
            """
            INSERT INTO campaign_recipients (campaign_id, lead_id, username, name, company, status, current_step, created_at, updated_at)
            VALUES (?, ?, ?, 'Mia', 'LumenSkin', 'pending', 0, '2026-12-11T10:00:00', '2026-12-11T10:00:00')
            """,
            (int(tg_camp["id"]), lid if idx == 0 else None, f"meta_tg_bridge_user_{idx}"),
        )
    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["target_campaign_tg"] = "SoftUGC — Реанимация EN (TG)"
    save_leadgen_config(conn, cfg)

    readiness = audit_server_leadgen_readiness(conn, enforce_vps_checks=False)
    conn.close()
    reanim = next(c for c in readiness["campaigns"] if c["campaign_id"] == int(tg_camp["id"]))
    assert reanim["channel"] == "telegram"
    assert readiness["starvation_alert"] is False
    assert readiness["campaigns_starved"] == []


def test_ingest_v2_routed_leads_overwrites_legacy_copy_for_softugc_v3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from leadgen.outreach_copy import build_outreach_sequence

    cfg_path = tmp_path / "leadgen_config.json"
    monkeypatch.setenv("CRMTG_SKIP_DOTENV", "1")
    monkeypatch.setenv("LEADGEN_CONFIG_PATH", str(cfg_path))

    conn = connect(tmp_path / "ingest_v3.db")
    init_db(conn)
    camp = create_campaign(
        conn,
        name="SoftUGC — Реанимация EN (TG)",
        daily_limit=80,
        status="running",
        steps=DEFAULT_WHALES_TG_STEPS,
        leadgen_enabled=True,
        segment="b2b",
        language="en",
        copy_profile="softugc_v3",
    )
    cfg = get_leadgen_config(conn)
    cfg["enabled"] = True
    cfg["auto_push_to_crm"] = True
    cfg["b2b"]["enabled"] = True
    cfg["b2b"]["target_campaign_tg"] = "SoftUGC — Реанимация EN (TG)"
    save_leadgen_config(conn, cfg)

    res = repl.ingest_v2_routed_leads(
        conn,
        [
            {
                "source": "meta_ads",
                "username": "fresh_d2c_founder",
                "name": "Liam Vance",
                "company": "VitalBeam",
                "website": "https://vitalbeam.co",
                "bio": "Founder at VitalBeam wellness",
                "first_touch": "Hello! Old legacy copy with 183.5M views and clippers. Worth exploring?",
                "followup_1": "Old step 2 with 183.5M",
                "followup_2": "Old step 3",
            }
        ],
        cfg=cfg,
        auto_push=True,
    )
    assert res["whales_ingested"] == 1
    rec = conn.execute(
        "SELECT campaign_id, step1_text, step2_text, step3_text FROM campaign_recipients WHERE username = 'fresh_d2c_founder'"
    ).fetchone()
    conn.close()
    assert rec is not None
    assert int(rec["campaign_id"]) == int(camp["id"])
    assert "SoftUGC" in rec["step1_text"]
    assert "2M+" in rec["step1_text"]
    assert "183.5M" not in rec["step1_text"]
    assert "Worth exploring?" not in rec["step1_text"]
    assert "183.5M" not in rec["step2_text"]
    assert "Old step 2" not in rec["step2_text"]
    assert "Old step 3" not in rec["step3_text"]

    agency_seq = build_outreach_sequence(
        {
            "name": "Anna",
            "company": "ScaleStudio",
            "bio": "Marketing agency helping ecom clients scale paid social",
        },
        copy_profile="softugc_v3",
        segment="b2b",
        language="en",
    )
    assert "white-label" in agency_seq.step1_text.lower()
    assert "client" in agency_seq.step2_text.lower() or "white-label" in agency_seq.step2_text.lower()

