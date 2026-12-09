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
