from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from leadgen import follower_graph_leads as fg
from leadgen import meta_ad_leads
from leadgen.budget_guard import ensure_enrichment_ledger_table

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_ledger_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_enrichment_ledger_table(conn)
    return conn


# ---------------------------------------------------------------------------
# 1. Meta Ad Library — $0 Creative Fatigue Signal
# ---------------------------------------------------------------------------


def test_compute_creative_fatigue_days_formats_and_boundaries() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

    # Exact 21-day threshold across ISO date, ISO timestamp, unix sec, unix ms, human date, date/datetime objs
    assert meta_ad_leads.compute_creative_fatigue_days("2026-11-09", now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days("2026-11-09T12:00:00Z", now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days("2026-11-09T12:00:00+0000", now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days("Nov 9, 2026", now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days("November 9, 2026", now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days(date(2026, 11, 9), now_utc=now) == 21
    assert meta_ad_leads.compute_creative_fatigue_days(datetime(2026, 11, 9, 8, 0, 0), now_utc=now) == 21

    ts_35d = int((now - timedelta(days=35)).timestamp())
    assert meta_ad_leads.compute_creative_fatigue_days(ts_35d, now_utc=now) == 35
    assert meta_ad_leads.compute_creative_fatigue_days(str(ts_35d), now_utc=now) == 35
    assert meta_ad_leads.compute_creative_fatigue_days(ts_35d * 1000, now_utc=now) == 35
    assert meta_ad_leads.compute_creative_fatigue_days(str(ts_35d * 1000), now_utc=now) == 35

    # Future timestamp clamps to 0
    assert meta_ad_leads.compute_creative_fatigue_days("2026-12-05T00:00:00Z", now_utc=now) == 0

    # Unparseable / empty / bool / out-of-range inputs return None
    for bad in (None, "", "   ", True, False, 0, -5, 12345, "not-a-date", "99999999999999999"):
        assert meta_ad_leads.compute_creative_fatigue_days(bad, now_utc=now) is None


def test_meta_ad_leads_collect_attaches_fatigue_and_aggregates_video_ads() -> None:
    day = date(2026, 11, 30)
    ts_35d = int(datetime(2026, 10, 26, 10, 0, 0, tzinfo=timezone.utc).timestamp())
    ts_10d = int(datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp())

    payload = {
        "searchResults": [
            # Advertiser A: 2 video ads (10d + 35d) -> max fatigue 35d, fatigued=True, count=2
            {
                "is_active": True,
                "page_id": "100100100",
                "start_date": ts_10d,
                "snapshot": {
                    "display_format": "VIDEO",
                    "page_name": "GlowPeptide Labs",
                    "body": {"text": "Daily peptide serum subscription"},
                    "link_url": "https://glowpeptide.com",
                },
            },
            {
                "is_active": True,
                "page_id": "100100100",
                "ad_delivery_start_time": ts_35d,
                "snapshot": {
                    "display_format": "VIDEO",
                    "page_name": "GlowPeptide Labs",
                    "body": {"text": "Daily peptide serum subscription v2"},
                    "link_url": "https://glowpeptide.com",
                },
            },
            # Advertiser B: 20d active (< 21d) with collation_count=4 -> fatigued=False, count=4
            {
                "is_active": True,
                "page_id": "200200200",
                "collation_count": 4,
                "ad_delivery_start_time": "2026-11-10T08:00:00Z",
                "snapshot": {
                    "display_format": "VIDEO",
                    "page_name": "SleepSync Pro",
                    "body": {"text": "Smart sleep subscription app"},
                    "link_url": "https://sleepsyncpro.ai",
                },
            },
            # Advertiser C: exact 21d threshold -> fatigued=True, count=1
            {
                "is_active": True,
                "page_id": "300300300",
                "start_date": "2026-11-09",
                "snapshot": {
                    "display_format": "VIDEO",
                    "page_name": "KetoFlow AI",
                    "body": {"text": "AI macro tracker subscription"},
                    "link_url": "https://ketoflow.ai",
                },
            },
            # Advertiser D: no start date in payload -> fatigue None, fatigued=False, count=1
            {
                "is_active": True,
                "page_id": "400400400",
                "snapshot": {
                    "display_format": "VIDEO",
                    "page_name": "NoDate Wellness",
                    "body": {"text": "Longevity supplement brand"},
                    "link_url": "https://nodatewellness.com",
                },
            },
        ]
    }

    rows, _ = meta_ad_leads.collect(
        day=day,
        seen={},
        cap=10,
        countries=("US",),
        query_count=1,
        search_fn=lambda q, country="US": payload,
        enrich_fn=lambda company, domain: {"work_email": f"ceo@{domain}"},
    )
    by_name = {r["name"]: r for r in rows}
    assert set(by_name) == {"GlowPeptide Labs", "SleepSync Pro", "KetoFlow AI", "NoDate Wellness"}

    r_glow = by_name["GlowPeptide Labs"]
    assert r_glow["creative_fatigue_days"] == 35
    assert r_glow["is_fatigued_creative"] is True
    assert r_glow["active_video_ads_count"] == 2
    assert r_glow["extra"]["creative_fatigue_days"] == 35
    assert r_glow["extra"]["is_fatigued_creative"] is True
    assert r_glow["extra"]["active_video_ads_count"] == 2
    assert r_glow["extra"]["ad_start_date"] == "2026-10-26"

    r_sleep = by_name["SleepSync Pro"]
    assert r_sleep["creative_fatigue_days"] == 20
    assert r_sleep["is_fatigued_creative"] is False
    assert r_sleep["active_video_ads_count"] == 4
    assert r_sleep["extra"]["creative_fatigue_days"] == 20
    assert r_sleep["extra"]["is_fatigued_creative"] is False
    assert r_sleep["extra"]["active_video_ads_count"] == 4

    r_keto = by_name["KetoFlow AI"]
    assert r_keto["creative_fatigue_days"] == 21
    assert r_keto["is_fatigued_creative"] is True
    assert r_keto["active_video_ads_count"] == 1
    assert r_keto["extra"]["is_fatigued_creative"] is True

    r_nodate = by_name["NoDate Wellness"]
    assert r_nodate["creative_fatigue_days"] is None
    assert r_nodate["is_fatigued_creative"] is False
    assert r_nodate["active_video_ads_count"] == 1
    assert r_nodate["extra"]["creative_fatigue_days"] is None
    assert r_nodate["extra"]["is_fatigued_creative"] is False


# ---------------------------------------------------------------------------
# 2. Follower Graph — @Dre_Ghost_ Operator + Live Pain-Post Filter
# ---------------------------------------------------------------------------


def test_score_operator_follower_pain_qualifies_active_operator_with_live_pain() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    profile = {
        "name": "Marcus Vance",
        "bio": "Co-founder & CEO @PulseHydrate | $6M ARR D2C hydration brand",
        "followers_count": 14_500,
        "last_post_at": "2026-11-24T12:00:00Z",
    }
    posts = [
        "Shipped a new berry flavor for Q4.",
        "Looking for reliable UGC creators and clippers — ad fatigue is killing our Meta CPMs right now.",
    ]
    res = fg.score_operator_follower_pain(profile, posts, now_utc=now)
    assert res["qualified"] is True
    assert res["passed"] is True
    assert res["reject_reasons"] == []
    assert res["in_follower_sweet_spot"] is True
    assert res["is_active_30d"] is True
    assert res["last_post_days"] == 6.0
    assert res["has_exec_signal"] is True
    assert "ceo" in res["exec_signals"]
    assert "co_founder" in res["exec_signals"]
    assert "revenue_mention" in res["exec_signals"]
    assert "hiring_creators_ugc" in res["pain_signals"]
    assert "ad_fatigue" in res["pain_signals"]
    assert "rising_cac_cpm" in res["pain_signals"]
    assert "UGC creators" in res["pain_signal_snippet"]
    assert res["pain_score_bonus"] == 25
    assert res["operator_score"] >= 90

    # Exact sweet spot bounds (1_000 and 100_000) & other exec titles (owner, principal, CMO, revenue-only)
    for title_bio, flw in (
        ("Owner of AuraSkin D2C", 1_000),
        ("Principal at DermClinics Dubai", 100_000),
        ("CMO @CalorieSnap AI", 25_000),
        ("Scaling our $2.5M ARR skincare brand", 8_000),
    ):
        r = fg.score_operator_follower_pain(
            {"bio": title_bio, "followers_count": flw, "last_post_days": 30},
            ["Trying to scale short-form TikTok content without hitting a creative bottleneck"],
            now_utc=now,
        )
        assert r["qualified"] is True, f"Expected qualified for {title_bio} ({flw}), got {r}"
        assert r["pain_score_bonus"] > 0
        assert r["pain_signal_snippet"] != ""

    # Configurable bounds
    custom_r = fg.score_operator_follower_pain(
        {"bio": "Founder @NicheApp", "followers_count": 750, "last_post_days": 5},
        ["Need more creatives for paid acquisition"],
        now_utc=now,
        min_followers=500,
        max_followers=250_000,
    )
    assert custom_r["qualified"] is True


def test_score_operator_follower_pain_rejects_inactive_out_of_bounds_and_non_operators() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

    # Inactive > 30 days via explicit last_post_days
    stale = fg.score_operator_follower_pain(
        {"bio": "Founder & CEO @GlowApp", "followers_count": 5_000, "last_post_days": 31},
        ["Hiring UGC creators"],
        now_utc=now,
    )
    assert stale["qualified"] is False
    assert stale["is_active_30d"] is False
    assert "inactive_over_30d" in stale["reject_reasons"]
    assert stale["operator_score"] == 0

    # Inactive > 30 days via post timestamp dict
    stale_post = fg.score_operator_follower_pain(
        {"bio": "Founder & CEO @GlowApp", "followers_count": 5_000},
        [{"text": "Rising CAC is brutal", "created_at": "2026-10-15T00:00:00Z"}],
        now_utc=now,
    )
    assert stale_post["qualified"] is False
    assert stale_post["last_post_days"] > 30
    assert "inactive_over_30d" in stale_post["reject_reasons"]

    # Retweets-only account rejected
    rt_only = fg.score_operator_follower_pain(
        {"bio": "Founder @GlowApp", "followers_count": 5_000},
        ["RT @someone: hiring UGC creators right now"],
        now_utc=now,
    )
    assert rt_only["qualified"] is False
    assert "retweets_only" in rt_only["reject_reasons"]
    assert rt_only["pain_signal_snippet"] == ""

    # Below / above follower sweet spot
    too_small = fg.score_operator_follower_pain(
        {"bio": "Founder @TinyApp", "followers_count": 999, "last_post_days": 2},
        now_utc=now,
    )
    assert too_small["qualified"] is False
    assert "followers_below_min" in too_small["reject_reasons"]

    too_big = fg.score_operator_follower_pain(
        {"bio": "Founder @MegaBrand", "followers_count": 100_001, "last_post_days": 2},
        now_utc=now,
    )
    assert too_big["qualified"] is False
    assert "followers_above_max" in too_big["reject_reasons"]

    # Missing executive signal
    no_exec = fg.score_operator_follower_pain(
        {"bio": "Coffee lover & marathon runner in Austin", "followers_count": 8_500, "last_post_days": 3},
        now_utc=now,
    )
    assert no_exec["qualified"] is False
    assert "missing_exec_signal" in no_exec["reject_reasons"]


def test_score_operator_follower_pain_rejects_agencies_coaches_and_scam_bots() -> None:
    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

    agency = fg.score_operator_follower_pain(
        {
            "bio": "Founder & CEO @ScaleMedia — UGC Agency helping D2C brands scale with paid ads",
            "followers_count": 12_000,
            "last_post_days": 2,
        },
        ["Looking for UGC creators for our agency clients"],
        now_utc=now,
    )
    assert agency["qualified"] is False
    assert "agency_rejected" in agency["reject_reasons"]
    assert agency["operator_score"] == 0

    coach = fg.score_operator_follower_pain(
        {
            "bio": "CEO & Business Coach | 1-on-1 Coaching Program for Entrepreneurs | $500k/mo",
            "followers_count": 22_000,
            "last_post_days": 1,
        },
        now_utc=now,
    )
    assert coach["qualified"] is False
    assert "coach_rejected" in coach["reject_reasons"]

    scam_bot = fg.score_operator_follower_pain(
        {
            "bio": "Founder @MoonSignals | Crypto Trading Bot & VIP Forex Signals | 100x gems",
            "followers_count": 18_000,
            "last_post_days": 1,
        },
        now_utc=now,
    )
    assert scam_bot["qualified"] is False
    assert "scam_trading_bot_rejected" in scam_bot["reject_reasons"]


def test_collect_follower_leads_operator_pain_filter_end_to_end(tmp_path: Path) -> None:
    import time as _time

    now_ts = _time.time()
    fresh_ts = now_ts - (3 * 86400)
    stale_ts = now_ts - (45 * 86400)
    conn = _make_ledger_conn()

    def mock_treg(endpoint: str, *, method=None, data=None, query=None, headers=None, timeout=60):
        if endpoint == fg.EP_X_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "followers": [
                            {
                                "screen_name": "agency_ceo_fake",
                                "name": "Agency CEO",
                                "description": "Founder & CEO of Apex Marketing Agency helping brands grow",
                                "followers_count": 15_000,
                                "url": "https://apexagency.io",
                            },
                            {
                                "screen_name": "coach_guru",
                                "name": "Coach Dan",
                                "description": "CEO & High-Ticket Business Coach for Founders",
                                "followers_count": 18_000,
                                "url": "https://coachdan.io",
                            },
                            {
                                "screen_name": "tiny_founder",
                                "name": "Tiny Founder",
                                "description": "Founder @TinyApp AI",
                                "followers_count": 400,
                                "url": "https://tinyapp.ai",
                            },
                            {
                                "screen_name": "stale_ceo",
                                "name": "Stale CEO",
                                "description": "Founder & CEO @StaleSkin ($2M ARR)",
                                "followers_count": 11_000,
                                "url": "https://staleskin.com",
                                "location": "Dubai, UAE",
                            },
                            {
                                "screen_name": "live_operator_ceo",
                                "name": "Tariq Al-Mansoor",
                                "description": "Co-founder & CEO @NoorGlow ($5M ARR D2C skincare in Riyadh)",
                                "followers_count": 16_500,
                                "url": "https://noorglow.sa",
                                "location": "Riyadh, Saudi Arabia",
                            },
                        ],
                        "more_users": False,
                    }
                },
                0.001,
            )
        if endpoint == fg.EP_X_POSTS:
            uname = (data or {}).get("username")
            if uname == "stale_ceo":
                return (
                    200,
                    {"output": {"posts": [{"text": "Our old launch post", "createdUtc": stale_ts}]}},
                    0.001,
                )
            return (
                200,
                {
                    "output": {
                        "posts": [
                            {
                                "text": "Hiring UGC creators and clippers — creative fatigue is pushing our CAC up fast.",
                                "createdUtc": fresh_ts,
                            }
                        ]
                    }
                },
                0.001,
            )
        return 404, {}, 0.0

    leads, _, stats = fg.collect_follower_leads(
        day=date(2026, 11, 30),
        state={},
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("sallaapp",),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=2.0,
        ofm_share_pct=0,
        max_followers_per_seed=20,
        min_followers_lead=1_000,
        max_followers_lead=100_000,
        max_post_age_days=30,
        operator_pain_filter=True,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        treg_call_fn=mock_treg,
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_cache.json",
    )

    assert len(leads) == 1
    lead = leads[0]
    assert lead["id"] == "follower_graph:x:live_operator_ceo"
    assert lead["operator_pain_qualified"] is True
    assert lead["pain_score_bonus"] > 0
    assert "UGC creators" in lead["pain_signal_snippet"]
    assert lead["extra"]["pain_signal_snippet"] == lead["pain_signal_snippet"]
    assert lead["extra"]["pain_score_bonus"] == lead["pain_score_bonus"]
    assert stats["dropped_operator_filter"] >= 2
    assert stats["dropped_inactive"] >= 1


def test_follower_graph_standalone_cli_dry_run(tmp_path: Path) -> None:
    out_file = tmp_path / "fg_out.jsonl"
    state_file = tmp_path / "fg_state.json"
    summary_file = tmp_path / "fg_summary.json"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "leadgen.follower_graph_leads",
            "--output",
            str(out_file),
            "--state",
            str(state_file),
            "--summary-out",
            str(summary_file),
            "--min-followers-lead",
            "1000",
            "--max-followers-lead",
            "100000",
            "--max-post-age-days",
            "30",
            "--operator-pain-filter",
            "--max-runtime-sec",
            "720",
            "--dry-run",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"CLI failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert out_file.is_file()
    assert summary_file.is_file()
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["spent_usd"] == 0.0
    assert summary["leads_found"] == 0


# ---------------------------------------------------------------------------
# 3. Systemd Isolated Service & Timer + Sacred Rules
# ---------------------------------------------------------------------------


def test_follower_graph_systemd_service_and_timer_invariants() -> None:
    svc_path = REPO_ROOT / "deploy" / "systemd" / "crmtg-follower-graph.service"
    timer_path = REPO_ROOT / "deploy" / "systemd" / "crmtg-follower-graph.timer"
    assert svc_path.is_file()
    assert timer_path.is_file()

    svc_text = svc_path.read_text(encoding="utf-8")
    svc_lines = [ln.strip() for ln in svc_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]

    assert "Type=oneshot" in svc_lines
    assert "WorkingDirectory=/opt/crmtg" in svc_lines
    assert 'Environment="HOME=/root"' in svc_lines
    assert 'Environment="PATH=/opt/crmtg/.venv/bin:/usr/local/bin:/usr/bin:/bin"' in svc_lines
    assert 'Environment="CRMTG_VPS_RUNTIME=1"' in svc_lines
    assert "TimeoutStartSec=900" in svc_lines
    assert any(
        ln.startswith("ExecStart=") and "-m leadgen.follower_graph_leads" in ln and "--operator-pain-filter" in ln
        for ln in svc_lines
    )

    timer_text = timer_path.read_text(encoding="utf-8")
    timer_lines = [ln.strip() for ln in timer_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert "OnCalendar=*-*-* 01,07,13,19:30:00 UTC" in timer_lines
    assert "Persistent=true" in timer_lines
    assert "WantedBy=timers.target" in timer_lines

    # Sacred Rules across all owned prod files
    for rel in (
        "leadgen/meta_ad_leads.py",
        "leadgen/follower_graph_leads.py",
        "deploy/systemd/crmtg-follower-graph.service",
        "deploy/systemd/crmtg-follower-graph.timer",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "creatoros" not in txt.casefold(), f"Forbidden legacy brand in {rel}"
        assert "PYTEST_CURRENT_TEST" not in txt, f"Forbidden PYTEST_CURRENT_TEST in {rel}"
