#!/usr/bin/env python3
"""Unit tests for Monid Free Social API (`sft`, $0.00/call) integration."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from app.db import connect, init_db, utc_now
from leadgen import budget_guard
from leadgen import contact_waterfall
from leadgen import export_manual_social_sheet as exp
from leadgen import follower_graph_leads as fg
from leadgen import monid_client
from leadgen import monid_free_social as mfs
from leadgen import treg_social_leads


def _make_monid_stdout(output: Any, *, http_status: int = 200, status: str = "COMPLETED") -> str:
    return json.dumps(
        {
            "runId": "01TEST",
            "provider": "sft",
            "status": status,
            "output": output,
            "providerResponse": {"httpStatus": http_status},
            "price": {"type": "PER_CALL", "amount": {"value": 0, "currency": "USD"}},
        }
    )


def test_quota_hourly_daily_lane_empty_and_reset(tmp_path: Path) -> None:
    q_path = tmp_path / "quota.json"
    quota = mfs.MonidFreeQuota(
        q_path,
        hourly_limit=3,
        daily_limit=5,
        lane_caps={"social_x_reddit": 2, "contact_waterfall": 4},
    )
    t0 = datetime(2026, 12, 8, 14, 10, tzinfo=timezone.utc)

    # Empty calls never consume hourly/daily/lane quota
    snap = quota.record_call("social_x_reddit", empty=True, now=t0)
    assert snap["hour_used"] == 0
    assert snap["day_used"] == 0
    assert snap["empty_calls"] == 1

    # Per-lane cap (2) triggers before global hourly (3)
    quota.record_call("social_x_reddit", now=t0)
    quota.record_call("social_x_reddit", now=t0)
    ok, reason = quota.can_call("social_x_reddit", now=t0)
    assert ok is False
    assert reason == "lane_limit:social_x_reddit"

    # Other lane can still use remaining 1 hourly slot
    ok2, reason2 = quota.can_call("contact_waterfall", now=t0)
    assert ok2 is True and reason2 == "ok"
    quota.record_call("contact_waterfall", now=t0)

    # Now global hourly limit (3) is reached
    ok3, reason3 = quota.can_call("contact_waterfall", now=t0)
    assert ok3 is False and reason3 == "hourly_limit"

    # Next UTC hour resets hour_used, preserves day_used (3/5)
    t1 = t0 + timedelta(hours=1)
    ok4, _ = quota.can_call("contact_waterfall", now=t1)
    assert ok4 is True
    quota.record_call("contact_waterfall", now=t1)
    quota.record_call("contact_waterfall", now=t1)
    ok5, reason5 = quota.can_call("contact_waterfall", now=t1)
    assert ok5 is False and reason5 == "daily_limit"

    # Next UTC day resets everything
    t_next_day = datetime(2026, 12, 9, 0, 5, tzinfo=timezone.utc)
    snap_new = quota.snapshot(now=t_next_day)
    assert snap_new["day_used"] == 0
    assert snap_new["hour_used"] == 0
    assert snap_new["lanes"] == {}
    ok6, _ = quota.can_call("social_x_reddit", now=t_next_day)
    assert ok6 is True


def test_quota_cooldown_on_429_and_short_circuit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    q_path = tmp_path / "quota_429.json"
    quota = mfs.MonidFreeQuota(q_path)
    t0 = datetime(2026, 12, 8, 14, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(
        mfs,
        "_utc_now",
        lambda now=None: (t0 + timedelta(seconds=30))
        if now is None
        else (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)),
    )
    quota.record_call("social_x_reddit", rate_limited=True, now=t0)
    ok, reason = quota.can_call("contact_waterfall", now=t0 + timedelta(seconds=30))
    assert ok is False and reason == "cooldown"

    calls = 0

    def runner(*args, **kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=0, stdout=_make_monid_stdout({"posts": []}), stderr="")

    st, res = mfs.run_monid_free_status(
        mfs.EP_X_SEARCH,
        {"query": "ugc"},
        lane="contact_waterfall",
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=runner,
    )
    assert st == 429 and res is None
    assert calls == 0  # short-circuited without spawning subprocess


def test_run_monid_free_status_errors_and_env_disable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    quota = mfs.MonidFreeQuota(tmp_path / "q.json")
    assert monid_client.run_monid_free_status is mfs.run_monid_free_status
    assert monid_client.is_monid_free_enabled is mfs.is_monid_free_enabled

    # Respects MONID_FREE_SOCIAL=0
    monkeypatch.setenv("MONID_FREE_SOCIAL", "0")
    st_off, out_off = mfs.run_monid_free_status(
        mfs.EP_X_SEARCH,
        {"query": "test"},
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not run")),
    )
    assert (st_off, out_off) == (None, None)
    monkeypatch.delenv("MONID_FREE_SOCIAL", raising=False)

    # Timeout -> 504
    def timeout_runner(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="monid", timeout=5)

    st_to, out_to = mfs.run_monid_free_status(
        mfs.EP_X_SEARCH,
        {"query": "test"},
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=timeout_runner,
    )
    assert (st_to, out_to) == (504, None)

    # 404 -> (404, None)
    st_404, out_404 = mfs.run_monid_free_status(
        mfs.EP_IG_PROFILE,
        {"handle": "missing"},
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=lambda *a, **kw: SimpleNamespace(
            returncode=1, stdout=_make_monid_stdout(None, http_status=404), stderr=""
        ),
    )
    assert (st_404, out_404) == (404, None)

    # FAILED status -> (500, None)
    st_fail, out_fail = mfs.run_monid_free_status(
        mfs.EP_IG_PROFILE,
        {"handle": "bad"},
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=lambda *a, **kw: SimpleNamespace(
            returncode=1, stdout=_make_monid_stdout(None, http_status=200, status="FAILED"), stderr=""
        ),
    )
    assert (st_fail, out_fail) == (500, None)

    # 429 in providerResponse -> (429, None) + sets cooldown
    st_429, out_429 = mfs.run_monid_free_status(
        mfs.EP_X_SEARCH,
        {"query": "test"},
        quota=quota,
        binary_fn=lambda: "/usr/local/bin/monid",
        runner=lambda *a, **kw: SimpleNamespace(
            returncode=1, stdout=_make_monid_stdout(None, http_status=429), stderr=""
        ),
    )
    assert (st_429, out_429) == (429, None)
    assert quota.snapshot()["cooldown_active"] is True


def test_sft_normalizers_and_linkedin_omit_empty(tmp_path: Path) -> None:
    quota = mfs.MonidFreeQuota(tmp_path / "norm_q.json")
    seen_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        ep = cmd[cmd.index("-e") + 1]
        if ep == mfs.EP_X_SEARCH:
            out = {
                "query": "need ugc",
                "posts": [
                    {
                        "id": "111",
                        "url": "https://x.com/brandceo/status/111",
                        "author": {"handle": "brandceo", "displayName": "Brand CEO"},
                        "text": "Looking for UGC creators for our skincare brand https://glowbrand.co",
                        "comments": 4,
                        "postedAt": "2026-12-01T12:00:00.000Z",
                    }
                ],
            }
        elif ep == mfs.EP_X_REPLIES:
            out = {
                "postId": "111",
                "replies": [
                    {
                        "id": "222",
                        "url": "https://x.com/appfounder/status/222",
                        "author": {"handle": "appfounder", "displayName": "App Founder"},
                        "text": "We need 30 tiktok ugc hooks per week for https://myapp.ai",
                        "postedAt": "2026-12-02T09:00:00.000Z",
                    }
                ],
            }
        elif ep == mfs.EP_REDDIT_SEARCH:
            out = {
                "query": "subreddit:SaaS UGC",
                "posts": [
                    {
                        "id": "abc",
                        "url": "https://www.reddit.com/r/SaaS/comments/abc/ugc_help/",
                        "author": {"handle": "saas_builder", "displayName": None},
                        "title": "Hiring UGC creators for our B2C app",
                        "text": "Check out https://coolsaas.io",
                        "postedAt": "2026-12-03T10:00:00.000Z",
                    }
                ],
            }
        elif ep == mfs.EP_IG_PROFILE:
            out = {
                "handle": "gymshark",
                "displayName": "Gymshark",
                "bio": "We Do Gym. DM team@gymshark.com",
                "followers": 8832677,
                "verified": True,
                "private": False,
                "url": "https://www.instagram.com/gymshark/",
                "externalUrl": "https://gym.sh/shopnow",
            }
        elif ep == mfs.EP_X_PROFILE:
            out = {
                "handle": "levelsio",
                "displayName": "@levelsio",
                "bio": "Making apps",
                "followers": 998863,
                "url": "https://x.com/levelsio",
                "website": None,
            }
        elif ep == mfs.EP_X_FOLLOWERS:
            out = {
                "followers": [
                    {
                        "handle": "founder_one",
                        "displayName": "Founder One",
                        "bio": "DTC supplement brand",
                        "followers": 1200,
                        "avatarUrl": "https://pbs.twimg.com/img.jpg",
                    }
                ]
            }
        elif ep == mfs.EP_TIKTOK_SEARCH:
            out = {"query": "saas ugc", "videos": [{"id": "t1", "author": {"handle": "tt_brand"}, "views": 5000}]}
        elif ep == mfs.EP_YOUTUBE_SEARCH:
            out = {"query": "ugc ads", "videos": [{"id": "y1", "author": {"handle": "yt_brand"}, "views": 1300}]}
        elif ep == mfs.EP_LINKEDIN_SEARCH:
            out = {"people": [{"name": "Jane Doe", "title": "Founder", "company": "Acme", "linkedinUrl": "https://www.linkedin.com/in/janedoe"}]}
        else:
            out = {}
        return SimpleNamespace(returncode=0, stdout=_make_monid_stdout(out), stderr="")

    st, x_res = mfs.search_x_free("need ugc", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert st == 200 and x_res is not None
    assert x_res["posts"][0]["authorUsername"] == "brandceo"
    assert x_res["posts"][0]["authorName"] == "Brand CEO"
    assert x_res["posts"][0]["replyCount"] == 4
    assert isinstance(x_res["posts"][0]["createdUtc"], int)

    rep_res = mfs.search_x_replies_free("https://x.com/brandceo/status/111", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert rep_res is not None and len(rep_res["posts"]) == 1
    assert rep_res["posts"][0]["authorUsername"] == "appfounder"

    rd_res = mfs.search_reddit_free("SaaS", "UGC", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert rd_res is not None
    assert rd_res["posts"][0]["author"]["username"] == "saas_builder"
    assert rd_res["posts"][0]["permalink"].startswith("https://www.reddit.com/")

    ig_prof = mfs.fetch_instagram_profile_free("@gymshark", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert ig_prof is not None
    assert ig_prof["external_url"] == "https://gym.sh/shopnow"
    assert ig_prof["follower_count"] == 8832677
    assert ig_prof["is_verified"] is True

    x_prof = mfs.fetch_x_profile_free("@levelsio", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert x_prof is not None
    assert x_prof["description"] == "Making apps"
    assert x_prof["followers_count"] == 998863
    assert not x_prof.get("website")  # never treats x.com profile URL as company website

    x_fol = mfs.fetch_x_followers_free("levelsio", quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert x_fol is not None and x_fol["followers"][0]["screen_name"] == "founder_one"

    assert len((mfs.search_tiktok_free("saas ugc", quota=quota, runner=fake_runner, binary_fn=lambda: "monid") or {})["videos"]) == 1
    assert len((mfs.search_youtube_free("ugc ads", quota=quota, runner=fake_runner, binary_fn=lambda: "monid") or {})["videos"]) == 1

    li_res = mfs.search_linkedin_free(title="Founder", company="Acme", location="", keywords="", limit=5, quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert li_res is not None and len(li_res["people"]) == 1
    li_body = json.loads(seen_cmds[-1][seen_cmds[-1].index("-i") + 1])
    assert li_body == {"limit": 5, "title": "Founder", "company": "Acme"}


def test_treg_social_leads_free_first_and_paid_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    paid_calls: list[str] = []

    def fake_paid_status(ep: str, **kwargs):
        paid_calls.append(ep)
        return 200, {"posts": [{"authorUsername": "paid_x_user", "text": "Looking for UGC creators at https://paidx.io", "url": "https://x.com/paid_x_user/status/9"}]}

    def fake_paid_call(ep: str, **kwargs):
        paid_calls.append(ep)
        return {"posts": [{"author": "paid_rd_user", "title": "Paid Reddit", "selftext": "https://paidrd.io", "permalink": "/r/SaaS/comments/1/p/"}]}

    monkeypatch.setattr(treg_social_leads, "is_monid_free_enabled", lambda: True)
    monkeypatch.setattr(treg_social_leads, "check_monid_ready", lambda: True)
    monkeypatch.setattr(treg_social_leads, "call_status", fake_paid_status)
    monkeypatch.setattr(treg_social_leads, "call", fake_paid_call)

    # 1) Free X + anyapi Reddit succeed -> paid treg is never called
    monkeypatch.setattr(
        treg_social_leads,
        "search_x_free",
        lambda q, limit=20: (
            200,
            {
                "posts": [
                    {
                        "id": "1",
                        "url": "https://x.com/free_brand/status/1",
                        "author": {"handle": "free_brand", "displayName": "Free Brand"},
                        "authorUsername": "free_brand",
                        "text": "Need UGC creators for our skincare app https://freebrand.co",
                        "replyCount": 2,
                    }
                ]
            },
        ),
    )
    monkeypatch.setattr(
        treg_social_leads,
        "search_reddit_anyapi",
        lambda sub, q: {
            "posts": [
                {
                    "id": "r1",
                    "url": "https://www.reddit.com/r/SaaS/comments/r1/ugc/",
                    "permalink": "https://www.reddit.com/r/SaaS/comments/r1/ugc/",
                    "author": "free_redditor",
                    "authorUsername": "free_redditor",
                    "title": "Need UGC videos for https://freereddit.io",
                    "selftext": "Scaling our SaaS ads",
                }
            ]
        },
    )

    x_payload = treg_social_leads.search_x("need ugc creators")
    rd_payload = treg_social_leads.search_reddit("SaaS", "UGC")
    assert paid_calls == []

    x_rows = [r for _, r in treg_social_leads.x_candidates(x_payload) if r is not None]
    rd_rows = [r for _, r in treg_social_leads.reddit_candidates(rd_payload, "SaaS") if r is not None]
    assert x_rows[0]["project_url"] == "https://freebrand.co"
    assert rd_rows[0]["project_url"] == "https://freereddit.io"

    # 2) Free X 429 & anyapi Reddit empty/None -> falls back to paid treg cleanly
    monkeypatch.setattr(treg_social_leads, "search_x_free", lambda q, limit=20: (429, None))
    monkeypatch.setattr(treg_social_leads, "search_reddit_anyapi", lambda sub, q: None)
    x_fb = treg_social_leads.search_x("need ugc creators")
    rd_fb = treg_social_leads.search_reddit("SaaS", "UGC")
    assert x_fb is not None and rd_fb is not None
    assert paid_calls == ["anyapi.x.search.posts", "scrapecreators.x.v1-reddit-subreddit-search"]


def test_contact_waterfall_layer04_free_even_with_zero_paid_budget() -> None:
    lead = {
        "id": "ig_only_1",
        "name": "Luma Skin",
        "instagram_url": "https://instagram.com/lumaskin",
    }

    def fake_free_social(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "phones": [],
            "phone": "",
            "emails": ["founders@lumaskin.co"],
            "email": "founders@lumaskin.co",
            "website": "https://lumaskin.co",
            "links": ["https://lumaskin.co", "https://t.me/luma_ceo"],
            "whatsapp": "",
            "telegram_username": "luma_ceo",
            "cost_usd": 0.0,
            "sources": ["sft:/free/instagram/profile"],
        }

    out = contact_waterfall.enrich_lead_contacts(
        lead,
        allow_paid_tier2=False,
        budget_usd=[0.0],
        http_get_fn=lambda *a, **kw: SimpleNamespace(status_code=404, text=""),
        free_social_fn=fake_free_social,
    )
    assert out["project_url"] == "https://lumaskin.co"
    assert out["email"] == "founders@lumaskin.co"
    assert out["telegram_username"] == "luma_ceo"
    assert out["lead_cost"] == 0.0


def test_fetch_fb_ig_business_contacts_tries_free_ig_first_then_fallback() -> None:
    paid_calls: list[str] = []

    def fake_paid(provider: str, endpoint: str, *, body: dict[str, Any]):
        paid_calls.append(f"{endpoint}:{body.get('route')}")
        return {"publicPhone": "+14155550199", "externalUrl": "https://fallbackbrand.co"}

    # Case 1: free IG returns direct email + website -> skips paid anyapi
    res_free_hit = contact_waterfall.fetch_fb_ig_business_contacts(
        {"instagram_handle": "glowdrop"},
        monid_fn=fake_paid,
        free_ig_fn=lambda h: {
            "handle": h,
            "bio": "Email us founders@glowdrop.co",
            "externalUrl": "https://glowdrop.co",
        },
    )
    assert paid_calls == []
    assert res_free_hit["cost_usd"] == 0.0
    assert res_free_hit["email"] == "founders@glowdrop.co"
    assert res_free_hit["website"] == "https://glowdrop.co"
    assert "sft:/free/instagram/profile" in res_free_hit["sources"]

    # Case 2: free IG returns only website/bio without direct phone/email/WA/TG -> falls back to paid anyapi
    res_fb = contact_waterfall.fetch_fb_ig_business_contacts(
        {"instagram_handle": "fallbackbrand"},
        monid_fn=fake_paid,
        free_ig_fn=lambda h: {"handle": h, "bio": "We Do Gym.", "externalUrl": "https://fallbackbrand.co"},
    )
    assert paid_calls == ["/instagram.profile_contact:octopus"]
    assert res_fb["phone"] == "+14155550199"
    assert "sft:/free/instagram/profile" in res_fb["sources"]
    assert "https://We" not in res_fb["links"]


def test_follower_graph_free_sft_zero_spend_and_paid_fallback(tmp_path: Path) -> None:
    from leadgen.budget_guard import ensure_enrichment_ledger_table

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_enrichment_ledger_table(conn)

    def fake_free_monid(kind: str, handle: str, **kwargs):
        if kind == "x_followers":
            return {
                "followers": [
                    {
                        "handle": "saas_founder_free",
                        "displayName": "SaaS Founder",
                        "bio": "",  # triggers profile lookup
                        "followers": 3400,
                        "avatarUrl": "https://pbs.twimg.com/a.jpg",
                    }
                ]
            }
        if kind == "x_profile":
            return {
                "handle": handle,
                "displayName": "SaaS Founder",
                "bio": "Building AI app in Dubai. Looking for UGC creators https://myaiapp.ae",
                "followers": 3400,
                "url": f"https://x.com/{handle}",
                "website": None,
            }
        return None

    paid_treg_calls: list[str] = []

    def fake_treg(endpoint: str, **kwargs):
        paid_treg_calls.append(endpoint)
        if endpoint == fg.EP_X_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "followers": [
                            {
                                "screen_name": "paid_founder",
                                "name": "Paid Founder",
                                "description": "Ecommerce brand scaling TikTok UGC https://paidshop.ae",
                                "followers_count": 4200,
                                "location": "Dubai, UAE",
                            }
                        ],
                        "more_users": False,
                        "next_cursor": "",
                    }
                },
                0.001,
            )
        if endpoint == fg.EP_X_POSTS:
            return 200, {"tweets": [{"text": "Scaling our D2C shop"}]}, 0.0
        return 404, {}, 0.0

    # 1) Zero paid budget still succeeds via free sft followers + profile
    leads, _state, stats = fg.collect_follower_leads(
        platforms=("x",),
        seeds_x=("seed1",),
        seeds_x_ofm=(),
        budget_usd=0.0,
        max_followers_per_seed=5,
        conn=conn,
        treg_call_fn=fake_treg,
        free_monid_fn=fake_free_monid,
        jev_direct_fn=lambda prompt: {"fit": 2, "enough": 1, "geo": "AE", "why": "Direct B2C app buyer", "hook": "UGC hooks"},
        jev_cache_path=tmp_path / "jev.json",
    )
    assert stats["free_sft_calls"] == 2
    assert stats["spent_usd"] == 0.0
    assert paid_treg_calls == []
    assert len(leads) == 1
    assert leads[0]["project_url"] == "https://myaiapp.ae"

    # 2) When free returns None, falls back to paid treg cleanly
    leads_fb, _state_fb, stats_fb = fg.collect_follower_leads(
        platforms=("x",),
        seeds_x=("seed2",),
        seeds_x_ofm=(),
        budget_usd=1.0,
        max_followers_per_seed=5,
        conn=conn,
        treg_call_fn=fake_treg,
        free_monid_fn=lambda *a, **kw: None,
        jev_direct_fn=lambda prompt: {"fit": 2, "enough": 1, "geo": "AE", "why": "Direct B2C app buyer", "hook": "UGC hooks"},
        jev_cache_path=tmp_path / "jev2.json",
    )
    conn.close()
    assert stats_fb["free_sft_calls"] == 0
    assert fg.EP_X_FOLLOWERS in paid_treg_calls
    assert len(leads_fb) == 1
    assert leads_fb[0]["project_url"] == "https://paidshop.ae"


def test_new_sft_video_reels_and_reddit_anyapi_endpoints(tmp_path: Path) -> None:
    quota = mfs.MonidFreeQuota(tmp_path / "new_eps.json")
    cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        cmds.append(list(cmd))
        prov = cmd[cmd.index("-p") + 1]
        ep = cmd[cmd.index("-e") + 1]
        if prov == "sft" and ep == mfs.EP_IG_REELS:
            out = {"reels": [{"id": "r1", "taken_at": 1765000000, "caption": "New drop"}]}
        elif prov == "sft" and ep == mfs.EP_TIKTOK_VIDEOS:
            out = {"videos": [{"id": "tt1", "createTime": 1765000100, "title": "TT clip"}]}
        elif prov == "sft" and ep == mfs.EP_YOUTUBE_CHANNEL_VIDEOS:
            out = {"videos": [{"videoId": "yt123", "publishedAt": "2026-12-05T10:00:00Z", "title": "YT short"}]}
        elif prov == "anyapi" and ep == "/reddit.subreddit_search":
            out = {
                "posts": [
                    {
                        "id": "rd1",
                        "author": "brand_founder",
                        "permalink": "/r/SaaS/comments/rd1/ugc_post/",
                        "created_utc": 1765100000,
                        "title": "Hiring UGC",
                        "body": "Need creators for https://acmeapp.io",
                    }
                ]
            }
        else:
            out = {}
        return SimpleNamespace(returncode=0, stdout=_make_monid_stdout(out), stderr="")

    ig_reels = mfs.fetch_instagram_reels_free("@brandig", limit=3, quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert ig_reels is not None and ig_reels["reels"][0]["createdUtc"] == 1765000000
    assert ig_reels["reels"][0]["postedAt"].startswith("2025-")

    tt_vids = mfs.fetch_tiktok_videos_free("@brandtt", limit=3, quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert tt_vids is not None and tt_vids["videos"][0]["createdUtc"] == 1765000100

    yt_vids = mfs.fetch_youtube_channel_videos_free("@brandyt", limit=3, quota=quota, runner=fake_runner, binary_fn=lambda: "monid")
    assert yt_vids is not None and yt_vids["videos"][0]["url"] == "https://www.youtube.com/watch?v=yt123"
    assert isinstance(yt_vids["videos"][0]["createdUtc"], int)

    rd = mfs.search_reddit_anyapi("r/SaaS", "UGC", runner=fake_runner, binary_fn=lambda: "monid")
    assert rd is not None
    post = rd["posts"][0]
    assert post["authorUsername"] == "brand_founder"
    assert post["permalink"] == "https://www.reddit.com/r/SaaS/comments/rd1/ugc_post/"
    assert post["createdUtc"] == 1765100000
    assert post["selftext"] == "Need creators for https://acmeapp.io"
    assert cmds[-1][1:8] == ["run", "-p", "anyapi", "-e", "/reddit.subreddit_search", "-w", "35"]
    assert json.loads(cmds[-1][cmds[-1].index("-i") + 1]) == {
        "subreddit": "SaaS",
        "query": "UGC",
        "sort": "top",
        "timeframe": "week",
    }


def test_paid_monid_fallback_on_429_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    quota = mfs.MonidFreeQuota(tmp_path / "fb_q.json")
    paid_cmds: list[list[str]] = []

    def sft_429_runner(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout=_make_monid_stdout(None, http_status=429), stderr="429 rate limit")

    def paid_cli_runner(cmd, **kwargs):
        paid_cmds.append(list(cmd))
        prov = cmd[cmd.index("-p") + 1]
        ep = cmd[cmd.index("-e") + 1]
        if prov == "anyapi" and ep == "/twitter.search":
            out = {
                "tweets": [
                    {
                        "id": "tw1",
                        "text": "Need UGC creators https://twbrand.io",
                        "createdAt": "Tue Dec 08 12:00:00 +0000 2026",
                        "author": {"userName": "twfounder", "name": "TW Founder"},
                    }
                ]
            }
        elif prov == "litescrape" and ep == "/youtube/search":
            out = {"videos": [{"videoId": "y1", "title": "Fresh YT", "publishedAt": "2026-12-01T00:00:00Z"}]}
        elif prov == "litescrape" and ep == "/tiktok/profile-videos":
            out = {
                "user": {"uniqueId": "ttbrand", "nickname": "TT Brand", "signature": "D2C brand", "followerCount": 5200},
                "videos": [{"id": "tv1", "createTime": 1765100000, "desc": "TikTok clip"}],
            }
        elif prov == "apify" and ep == "/apify/instagram-profile-scraper":
            out = [
                {
                    "username": "igbrand",
                    "fullName": "IG Brand",
                    "biography": "Skincare hi@igbrand.co",
                    "followersCount": 14000,
                    "externalUrl": "https://igbrand.co",
                }
            ]
        else:
            out = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"status": "COMPLETED", "output": out}), stderr="")

    # 1) Custom runner with default allow_paid_fallback=None keeps 429 deterministic (NO paid fallback)
    st_det, res_det = mfs.search_x_free(
        "need ugc",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        binary_fn=lambda: "monid",
    )
    assert (st_det, res_det) == (429, None)
    assert paid_cmds == []

    # 2) Explicit allow_paid_fallback=True triggers all 4 paid Monid fallbacks cleanly
    st_x, res_x = mfs.search_x_free(
        "need ugc",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert st_x == 200 and res_x is not None
    assert res_x["posts"][0]["authorUsername"] == "twfounder"
    assert isinstance(res_x["posts"][0]["createdUtc"], int)

    yt_res = mfs.search_youtube_free(
        "ugc ads",
        max_age_days=0,
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert yt_res is not None and yt_res["videos"][0]["url"] == "https://www.youtube.com/watch?v=y1"

    tt_vids = mfs.fetch_tiktok_videos_free(
        "@ttbrand",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert tt_vids is not None and tt_vids["videos"][0]["createdUtc"] == 1765100000

    tt_prof = mfs.fetch_tiktok_profile_free(
        "@ttbrand",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert tt_prof is not None and tt_prof["bio"] == "D2C brand" and tt_prof["followers"] == 5200

    ig_prof = mfs.fetch_instagram_profile_free(
        "@igbrand",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert ig_prof is not None and ig_prof["external_url"] == "https://igbrand.co" and ig_prof["follower_count"] == 14000

    # Verify exact paid fallback endpoints & inputs
    eps_called = [(c[c.index("-p") + 1], c[c.index("-e") + 1]) for c in paid_cmds]
    assert eps_called == [
        ("anyapi", "/twitter.search"),
        ("litescrape", "/youtube/search"),
        ("litescrape", "/tiktok/profile-videos"),
        ("litescrape", "/tiktok/profile-videos"),
        ("apify", "/apify/instagram-profile-scraper"),
    ]

    # 3) Budget guard False or MONID_PAID_SOCIAL_FALLBACK=0 blocks paid fallback
    before_count = len(paid_cmds)
    st_blk, _ = mfs.search_x_free(
        "need ugc",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        budget_guard_fn=lambda *a, **kw: False,
        binary_fn=lambda: "monid",
    )
    assert st_blk == 429 and len(paid_cmds) == before_count

    monkeypatch.setenv("MONID_PAID_SOCIAL_FALLBACK", "0")
    st_env_blk, _ = mfs.search_x_free(
        "need ugc",
        quota=quota,
        runner=sft_429_runner,
        paid_runner=paid_cli_runner,
        allow_paid_fallback=True,
        binary_fn=lambda: "monid",
    )
    assert st_env_blk == 429 and len(paid_cmds) == before_count


def test_filter_videos_by_age_and_search_tiktok_youtube(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    fresh_iso = (now - timedelta(days=15)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(days=61)).isoformat().replace("+00:00", "Z")
    items = [
        {"id": "fresh", "postedAt": fresh_iso},
        {"id": "stale", "postedAt": stale_iso},
        {"id": "no_ts"},
    ]
    kept = mfs.filter_videos_by_age(items, max_age_days=60, now=now)
    assert [x["id"] for x in kept] == ["fresh", "no_ts"]
    assert len(mfs.filter_videos_by_age(items, max_age_days=0, now=now)) == 3

    quota = mfs.MonidFreeQuota(tmp_path / "age_q.json")
    now_real = datetime.now(timezone.utc)
    recent_real = (now_real - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    old_real = (now_real - timedelta(days=90)).isoformat().replace("+00:00", "Z")

    def video_runner(cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=_make_monid_stdout(
                {
                    "videos": [
                        {"id": "v_fresh", "postedAt": recent_real},
                        {"id": "v_old", "postedAt": old_real},
                        {"id": "v_notime"},
                    ]
                }
            ),
            stderr="",
        )

    tt = mfs.search_tiktok_free("d2c", max_age_days=60, quota=quota, runner=video_runner, binary_fn=lambda: "monid")
    yt = mfs.search_youtube_free("d2c", max_age_days=60, quota=quota, runner=video_runner, binary_fn=lambda: "monid")
    assert [v["id"] for v in (tt or {})["videos"]] == ["v_fresh", "v_notime"]
    assert [v["id"] for v in (yt or {})["videos"]] == ["v_fresh", "v_notime"]


def test_tco_redirect_ssrf_and_social_contact_bag_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    contact_waterfall._TCO_REDIRECT_CACHE.clear()

    # Non-t.co URLs are ignored immediately
    assert contact_waterfall._resolve_tco_redirect("https://glowbrand.co") == ""
    assert contact_waterfall._resolve_tco_redirect("ftp://t.co/abc") == ""

    # SSRF rejections (loopback, private IP, link-local metadata, x.com, DNS private IP)
    for bad_dest in (
        "http://127.0.0.1/admin",
        "http://localhost:8080/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://[::1]/",
        "https://x.com/someone",
        "https://t.co/nested",
        "file:///etc/passwd",
    ):
        assert (
            contact_waterfall._resolve_tco_redirect(
                "https://t.co/bad123",
                http_head_fn=lambda _u, **kw: SimpleNamespace(status_code=200, url=bad_dest, history=[]),
            )
            == ""
        ), bad_dest

    # DNS resolving to private IP must be rejected (while t.co resolves publicly)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 0))]
        if host == "rebind.evil.test"
        else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    assert (
        contact_waterfall._resolve_tco_redirect(
            "https://t.co/rebind",
            http_head_fn=lambda _u, **kw: SimpleNamespace(
                status_code=302,
                headers={"Location": "https://rebind.evil.test/app"},
            ),
        )
        == ""
    )

    # DNS failure (OSError) fails CLOSED
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: (_ for _ in ()).throw(socket.gaierror("offline"))
        if host == "unreachable.fail.test"
        else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    assert (
        contact_waterfall._resolve_tco_redirect(
            "https://t.co/dnsfail",
            http_head_fn=lambda _u, **kw: SimpleNamespace(
                status_code=302,
                headers={"Location": "https://unreachable.fail.test/app"},
            ),
        )
        == ""
    )

    # Normal HEAD + GET stream=True fallback on 405 + bounded cache when http_head_fn is None
    head_calls = 0
    get_calls = 0

    def fake_requests_head(url, **kw):
        nonlocal head_calls
        head_calls += 1
        return SimpleNamespace(status_code=405, url=url, history=[])

    def fake_requests_get(url, **kw):
        nonlocal get_calls
        get_calls += 1
        assert kw.get("stream") is True
        return SimpleNamespace(status_code=200, url="https://glowbrand.co/shop", history=[], close=lambda: None)

    monkeypatch.setattr(contact_waterfall.requests, "head", fake_requests_head)
    monkeypatch.setattr(contact_waterfall.requests, "get", fake_requests_get)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )

    resolved_1 = contact_waterfall._resolve_tco_redirect("https://t.co/glow1")
    resolved_2 = contact_waterfall._resolve_tco_redirect("https://t.co/glow1")
    assert resolved_1 == "https://glowbrand.co/shop"
    assert resolved_2 == "https://glowbrand.co/shop"
    assert head_calls == 1 and get_calls == 1  # second call served from _TCO_REDIRECT_CACHE

    # _SocialContactBag expands X bio t.co -> real website (capped at 3 per bag)
    unwrap_calls: list[str] = []

    def fake_bag_unwrapper(u: str) -> str:
        unwrap_calls.append(u)
        return {
            "https://t.co/link1": "https://brandone.co",
            "https://t.co/link2": "https://brandtwo.co",
            "https://t.co/link3": "https://brandthree.co",
            "https://t.co/link4": "https://brandfour.co",
        }.get(u, "")

    bag = contact_waterfall._SocialContactBag(
        {"founder_x": "https://x.com/ceo"},
        tco_resolver_fn=fake_bag_unwrapper,
    )
    bag.ingest_generic_profile(
        {
            "bio": "Building https://t.co/link1 plus https://t.co/link2 https://t.co/link3 https://t.co/link4",
            "externalUrl": "https://t.co/link1",
        }
    )
    assert bag.website == "https://brandone.co"
    assert "https://brandone.co" in bag.links
    assert len(unwrap_calls) == 3  # max 3 unwraps per bag; link1 memoized

    # Auto-disabled when http_get_fn is mocked or CONTACT_WATERFALL_RESOLVE_TCO=0
    bag_mocked_http = contact_waterfall._SocialContactBag({}, http_get_fn=lambda *a, **kw: None)
    assert bag_mocked_http.resolve_tco is False

    monkeypatch.setenv("CONTACT_WATERFALL_RESOLVE_TCO", "0")
    bag_env_off = contact_waterfall._SocialContactBag({})
    assert bag_env_off.resolve_tco is False


def test_tco_redirect_real_httpserver_blocks_ssrf_before_request_and_skips_5xx_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contact_waterfall._TCO_REDIRECT_CACHE.clear()
    hits: list[str] = []

    class _TrapHandler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            hits.append(f"HEAD:{self.path}")
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            hits.append(f"GET:{self.path}")
            self.send_response(200)
            self.end_headers()

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _TrapHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        orig_head = contact_waterfall.requests.head
        orig_get = contact_waterfall.requests.get
        phase = {"mode": "ssrf"}

        def fake_head(u, **kw):
            assert kw.get("allow_redirects") is False
            if "t.co" in u:
                if phase["mode"] == "ssrf":
                    return SimpleNamespace(
                        status_code=302,
                        url=u,
                        headers={"Location": f"http://127.0.0.1:{port}/internal-ssrf"},
                    )
                if phase["mode"] == "ssrf_2hop":
                    return SimpleNamespace(
                        status_code=302,
                        url=u,
                        headers={"Location": "https://hop.example.test/redir"},
                    )
                if phase["mode"] == "503":
                    return SimpleNamespace(status_code=503, url=u, headers={})
                return SimpleNamespace(
                    status_code=302,
                    url=u,
                    headers={"Location": "https://brand-recovered.co/"},
                )
            if "hop.example.test" in u:
                return SimpleNamespace(
                    status_code=302,
                    url=u,
                    headers={"Location": f"http://127.0.0.1:{port}/internal-ssrf"},
                )
            if "brand-recovered.co" in u:
                return SimpleNamespace(status_code=200, url=u, headers={})
            return orig_head(u, **kw)

        def fake_get(u, **kw):
            assert kw.get("allow_redirects") is False
            return orig_get(u, **kw)

        monkeypatch.setattr(contact_waterfall.requests, "head", fake_head)
        monkeypatch.setattr(contact_waterfall.requests, "get", fake_get)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port_arg, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )

        # 1) 1-hop & 2-hop redirects to 127.0.0.1 are rejected BEFORE issuing HTTP request to /internal-ssrf
        assert contact_waterfall._resolve_tco_redirect("https://t.co/ssrf_trap") == ""
        phase["mode"] = "ssrf_2hop"
        assert contact_waterfall._resolve_tco_redirect("https://t.co/ssrf_trap_2hop") == ""
        assert hits == []

        # 2) Transient 503 is NOT cached; subsequent retry resolves cleanly
        phase["mode"] = "503"
        assert contact_waterfall._resolve_tco_redirect("https://t.co/flaky") == ""
        assert "https://t.co/flaky" not in contact_waterfall._TCO_REDIRECT_CACHE
        phase["mode"] = "ok"
        assert contact_waterfall._resolve_tco_redirect("https://t.co/flaky") == "https://brand-recovered.co/"
    finally:
        server.shutdown()
        server.server_close()


def test_budget_leak_guards_layer04_nonzero_rc_and_treg_empty_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) run_monid_free_status nonzero returncode with error JSON must NOT consume quota or return 200
    quota = mfs.MonidFreeQuota(tmp_path / "err_q.json")
    st_err, out_err = mfs.run_monid_free_status(
        mfs.EP_X_SEARCH,
        {"query": "ugc"},
        quota=quota,
        binary_fn=lambda: "monid",
        runner=lambda *a, **kw: SimpleNamespace(
            returncode=1,
            stdout=json.dumps({"error": "missing auth"}),
            stderr="",
        ),
    )
    assert st_err == 500 and out_err is None
    assert quota.snapshot()["day_used"] == 0

    # 2) search_reddit_anyapi respects allow_paid_fallback=False, MONID_PAID_SOCIAL_FALLBACK=0, budget_guard_fn
    called: list[str] = []
    assert (
        mfs.search_reddit_anyapi(
            "SaaS",
            "UGC",
            allow_paid_fallback=False,
            binary_fn=lambda: "monid",
            runner=lambda *a, **kw: called.append("ran"),
        )
        is None
    )
    assert (
        mfs.search_reddit_anyapi(
            "SaaS",
            "UGC",
            budget_guard_fn=lambda *a, **kw: False,
            binary_fn=lambda: "monid",
            runner=lambda *a, **kw: called.append("ran"),
        )
        is None
    )
    monkeypatch.setenv("MONID_PAID_SOCIAL_FALLBACK", "0")
    assert (
        mfs.search_reddit_anyapi(
            "SaaS",
            "UGC",
            binary_fn=lambda: "monid",
            runner=lambda *a, **kw: called.append("ran"),
        )
        is None
    )
    monkeypatch.delenv("MONID_PAID_SOCIAL_FALLBACK", raising=False)
    assert called == []

    # 3) treg_social_leads does NOT double-pay treg when Monid returns HTTP 200 empty {"posts": []}
    treg_calls: list[str] = []
    monkeypatch.setattr(treg_social_leads, "is_monid_free_enabled", lambda: True)
    monkeypatch.setattr(treg_social_leads, "check_monid_ready", lambda: True)
    monkeypatch.setattr(treg_social_leads, "search_x_free", lambda q, limit=20: (200, {"posts": []}))
    monkeypatch.setattr(treg_social_leads, "search_reddit_anyapi", lambda sub, q: {"posts": []})
    monkeypatch.setattr(treg_social_leads, "call_status", lambda ep, **kw: treg_calls.append(ep) or (200, {}))
    monkeypatch.setattr(treg_social_leads, "call", lambda ep, **kw: treg_calls.append(ep) or {})
    assert treg_social_leads.search_x("empty query") == {"posts": []}
    assert treg_social_leads.search_reddit("SaaS", "empty") == {"posts": []}
    assert treg_calls == []

    # 4) contact_waterfall Layer 0.4 ($0) NEVER triggers paid apify fallback when sft returns 429
    paid_fallback_called: list[str] = []

    def sft_429_monid_cli(cmd, **kw):
        prov = cmd[cmd.index("-p") + 1]
        if prov == "sft":
            return SimpleNamespace(returncode=1, stdout=_make_monid_stdout(None, http_status=429), stderr="429")
        paid_fallback_called.append(prov)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"output": [{"username": "ig_free_test"}]}), stderr="")

    monkeypatch.setattr(contact_waterfall, "is_monid_free_enabled", lambda: True)
    monkeypatch.setattr(contact_waterfall, "check_treg_ready", lambda: False)
    monkeypatch.setattr(contact_waterfall, "check_monid_ready", lambda: False)
    monkeypatch.setattr(contact_waterfall, "bridge_lead_to_telegram", lambda r, **kw: r)
    monkeypatch.setattr(contact_waterfall, "find_company_decision_maker", lambda *a, **kw: {})
    monkeypatch.setattr(contact_waterfall._treg_enrich_mod, "find_company_decision_makers", lambda *a, **kw: [])
    monkeypatch.setattr(mfs, "monid_bin", lambda: "monid")
    monkeypatch.setattr(mfs.subprocess, "run", sft_429_monid_cli)
    monkeypatch.setattr(mfs, "get_default_quota", lambda: mfs.MonidFreeQuota(tmp_path / "cw_q.json"))

    out_cw = contact_waterfall.enrich_lead_contacts(
        {"id": "ig_429", "name": "IG Brand", "instagram_url": "https://instagram.com/ig_free_test"},
        allow_paid_tier2=False,
        budget_usd=[0.0],
    )
    assert paid_fallback_called == []
    assert out_cw["lead_cost"] == 0.0


def test_treg_social_leads_60d_freshness_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    ts_fresh = int((now - timedelta(days=15)).timestamp())
    ts_stale = int((now - timedelta(days=61)).timestamp())

    x_payload = {
        "posts": [
            {
                "authorUsername": "fresh_x",
                "text": "Hiring UGC creators for https://freshx.io",
                "url": "https://x.com/fresh_x/status/1",
                "createdUtc": ts_fresh,
            },
            {
                "authorUsername": "stale_x",
                "text": "Hiring UGC creators for https://stalex.io",
                "url": "https://x.com/stale_x/status/2",
                "createdUtc": ts_stale,
            },
            {
                "authorUsername": "notime_x",
                "text": "Hiring UGC creators for https://notimex.io",
                "url": "https://x.com/notime_x/status/3",
            },
        ]
    }
    x_res = dict(treg_social_leads.x_candidates(x_payload, max_post_age_days=60, now=now))
    assert x_res["x:fresh_x"] is not None
    assert x_res["x:stale_x"] is None
    assert x_res["x:notime_x"] is not None

    rd_payload = {
        "posts": [
            {
                "author": "fresh_rd",
                "title": "Need UGC",
                "selftext": "Website https://freshrd.io",
                "permalink": "/r/SaaS/comments/1/p/",
                "created_utc": ts_fresh,
            },
            {
                "author": "stale_rd",
                "title": "Need UGC",
                "selftext": "Website https://stalerd.io",
                "permalink": "/r/SaaS/comments/2/p/",
                "postedAt": (now - timedelta(days=65)).isoformat().replace("+00:00", "Z"),
            },
            {
                "author": "notime_rd",
                "title": "Need UGC",
                "selftext": "Website https://notimerd.io",
                "permalink": "/r/SaaS/comments/3/p/",
            },
        ]
    }
    monkeypatch.setenv("SOCIAL_MAX_POST_AGE_DAYS", "30")
    rd_res = dict(treg_social_leads.reddit_candidates(rd_payload, "SaaS", now=now))
    assert rd_res["reddit:fresh_rd"] is not None
    assert rd_res["reddit:stale_rd"] is None
    assert rd_res["reddit:notime_rd"] is not None


def test_follower_graph_apify_fallback_spend_ledger_and_budget_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "fg_monid_budget.db"
    conn = connect(db_path)
    init_db(conn)

    monkeypatch.setenv("MONID_FREE_SOCIAL", "1")
    monkeypatch.setenv("MONID_PAID_SOCIAL_FALLBACK", "1")
    monkeypatch.setenv("MONID_ENRICH", "1")
    monkeypatch.setenv("CRMTG_DB_PATH", str(db_path))
    monkeypatch.setenv("SOCIAL_FRESHNESS_CACHE_PATH", str(tmp_path / "fg_monid_fresh.json"))
    monkeypatch.setattr(fg, "check_treg_ready", lambda: True)
    monkeypatch.setattr(mfs, "check_monid_ready", lambda *a, **kw: True)

    recent_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    paid_calls: list[tuple[str, str]] = []

    def fake_call_with_cost(endpoint: str, **kwargs):
        if endpoint == fg.EP_IG_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "data": [
                            {
                                "username": "ig_paid_apify",
                                "full_name": "Paid Apify Brand",
                                "biography": "",
                                "is_private": False,
                                "follower_count": 5000,
                                "profile_pic_url": "https://cdn.example.com/p.jpg",
                            }
                        ],
                        "pagination_token": "",
                    }
                },
                0.002,
            )
        return 404, {}, 0.0

    monkeypatch.setattr(fg, "call_with_cost", fake_call_with_cost)
    monkeypatch.setattr(
        mfs,
        "run_monid_free_status",
        lambda ep, *a, **kw: (
            (429, None)
            if ep == mfs.EP_IG_PROFILE
            else (200, {"reels": [{"id": "r1", "postedAt": recent_iso}]})
        ),
    )

    def fake_paid_cli(provider: str, endpoint: str, **kwargs):
        paid_calls.append((provider, endpoint))
        if provider == mfs.PAID_PROVIDER_APIFY and endpoint == mfs.EP_PAID_IG_PROFILE:
            return {
                "items": [
                    {
                        "username": "ig_paid_apify",
                        "fullName": "Paid Apify Brand",
                        "biography": "D2C Skincare Dubai https://paidapify.ae",
                        "followersCount": 5000,
                        "postsCount": 42,
                    }
                ]
            }
        return None

    monkeypatch.setattr(mfs, "_run_monid_cli", fake_paid_cli)

    leads, _state, stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("instagram",),
        seeds_x=(),
        seeds_ig=("seed_ig_1",),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=5,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_apify.json",
        freshness_cache_path=tmp_path / "fg_apify_fresh.json",
    )

    assert paid_calls == [(mfs.PAID_PROVIDER_APIFY, mfs.EP_PAID_IG_PROFILE)]
    assert [l["instagram_handle"] for l in leads] == ["ig_paid_apify"]
    assert stats["spent_usd"] == pytest.approx(0.002 + mfs.EST_COST_IG_PROFILE_APIFY, abs=1e-6)

    monid_rows = conn.execute(
        "SELECT provider, endpoint, cost_usd, hit FROM enrichment_ledger WHERE provider = 'monid'"
    ).fetchall()
    assert len(monid_rows) == 1
    assert monid_rows[0]["provider"] == "monid"
    assert monid_rows[0]["endpoint"] == mfs.EP_PAID_IG_PROFILE
    assert monid_rows[0]["cost_usd"] == pytest.approx(mfs.EST_COST_IG_PROFILE_APIFY, abs=1e-6)
    assert monid_rows[0]["hit"] == 1

    # Part 2: kv_settings monid stop blocks Apify paid fallback completely
    stop_key = budget_guard._provider_balance_stop_kv_key("monid", "2026-12-08")
    conn.execute(
        "INSERT OR REPLACE INTO kv_settings (key, value, updated_at) VALUES (?, ?, ?)",
        (stop_key, "monid_balance_low:$0.10 < $0.50", utc_now()),
    )
    conn.commit()
    paid_calls.clear()

    def fake_followers_2(endpoint: str, **kwargs):
        if endpoint == fg.EP_IG_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "data": [
                            {
                                "username": "ig_monid_stopped",
                                "full_name": "Stopped Brand",
                                "biography": "",
                                "is_private": False,
                                "follower_count": 5000,
                                "profile_pic_url": "https://cdn.example.com/s.jpg",
                            }
                        ],
                        "pagination_token": "",
                    }
                },
                0.0,
            )
        return 404, {}, 0.0

    monkeypatch.setattr(fg, "call_with_cost", fake_followers_2)
    leads2, _state2, stats2 = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("instagram",),
        seeds_x=(),
        seeds_ig=("seed_ig_2",),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=5,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_apify2.json",
        freshness_cache_path=tmp_path / "fg_apify_fresh2.json",
    )
    conn.close()
    assert paid_calls == []
    assert leads2 == []
    assert "monid_balance_low" in str(stats2.get("stop_reason") or "")


def test_follower_graph_x_posts_500_still_runs_free_monid_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOCIAL_FRESHNESS_CACHE_PATH", str(tmp_path / "fg_x500_fresh.json"))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    budget_guard.ensure_enrichment_ledger_table(conn)

    stale_epoch = int((datetime.now(timezone.utc) - timedelta(days=90)).timestamp())
    free_x_calls: list[tuple[str, str]] = []

    def fake_treg(endpoint: str, **kwargs):
        if endpoint == fg.EP_X_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "followers": [
                            {
                                "screen_name": "x_stale_500",
                                "name": "Stale X Brand",
                                "description": "Skincare D2C Riyadh https://x500.sa",
                                "followers_count": 4000,
                                "location": "Riyadh, Saudi Arabia",
                            }
                        ],
                        "more_users": False,
                    }
                },
                0.001,
            )
        if endpoint == fg.EP_X_POSTS:
            return 500, None, 0.001
        return 404, {}, 0.0

    def fake_free_monid(kind: str, handle: str, **kwargs):
        free_x_calls.append((kind, handle))
        if kind == "x_followers":
            return None
        if kind == "x_profile":
            return {
                "handle": "x_stale_500",
                "name": "Stale X Brand",
                "bio": "Skincare D2C Riyadh https://x500.sa",
                "followers_count": 4000,
                "location": "Riyadh, Saudi Arabia",
            }
        if kind == "x_posts":
            return {"posts": [{"id": "p1", "createdUtc": stale_epoch}]}
        return None

    leads, _state, stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("seed_x500",),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=10,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        treg_call_fn=fake_treg,
        free_monid_fn=fake_free_monid,
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_x500.json",
        freshness_cache_path=tmp_path / "fg_x500_fresh.json",
    )
    conn.close()

    assert ("x_posts", "x_stale_500") in free_x_calls
    assert leads == []
    assert stats["dropped_inactive"] == 1


def test_tco_redirect_blocks_cgnat_and_does_not_cache_transient_dns_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with contact_waterfall._TCO_REDIRECT_CACHE_LOCK:
        contact_waterfall._TCO_REDIRECT_CACHE.clear()

    # 1) CGNAT 100.64.0.0/10 is rejected (direct IP and DNS resolution)
    assert contact_waterfall._is_safe_public_http_url("http://100.64.0.1/secret") is False
    monkeypatch.setattr(
        contact_waterfall.socket,
        "getaddrinfo",
        lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.12.34", 0))],
    )
    assert contact_waterfall._is_safe_public_http_url("https://cgnat-target.example/landing") is False

    # 2) Transient socket.gaierror must NOT be permanently cached
    dns_should_fail = {"fail": True}

    def fake_getaddrinfo(host: str, *a, **kw):
        if dns_should_fail["fail"]:
            raise socket.gaierror("temporary DNS outage")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(contact_waterfall.socket, "getaddrinfo", fake_getaddrinfo)
    head_calls: list[str] = []

    def fake_requests_head(url: str, **kwargs):
        head_calls.append(url)
        if "t.co/" in url:
            return SimpleNamespace(status_code=302, headers={"Location": "https://brand.example/start"}, url=url)
        return SimpleNamespace(status_code=200, headers={}, url="https://brand.example/start")

    monkeypatch.setattr(contact_waterfall.requests, "head", fake_requests_head)

    first_res = contact_waterfall._resolve_tco_redirect("https://t.co/retryme1")
    assert first_res == ""
    assert head_calls == []
    with contact_waterfall._TCO_REDIRECT_CACHE_LOCK:
        assert "https://t.co/retryme1" not in contact_waterfall._TCO_REDIRECT_CACHE

    # DNS recovers -> retry succeeds cleanly
    dns_should_fail["fail"] = False
    second_res = contact_waterfall._resolve_tco_redirect("https://t.co/retryme1")
    assert second_res == "https://brand.example/start"
    assert head_calls == ["https://t.co/retryme1", "https://brand.example/start"]

    with contact_waterfall._TCO_REDIRECT_CACHE_LOCK:
        contact_waterfall._TCO_REDIRECT_CACHE.clear()


def test_export_manual_social_sheet_skips_wa_freshness_and_defaults_no_paid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(exp.run_export)
    assert sig.parameters["allow_paid_fallback"].default is False
    assert "budget_guard_fn" in sig.parameters

    verified_path = tmp_path / "verified.json"
    verified_path.write_text(
        json.dumps(
            {
                "verified": [
                    {
                        "channel": "WA Business",
                        "tier": "Tier-1",
                        "geo": "UAE",
                        "category": "D2C",
                        "company": "WaSkipCo",
                        "person_name": "Nadia",
                        "contact_url": "https://wa.me/971501112233",
                        "x_url": "https://x.com/wa_brand_x",
                        "why_icp": "D2C бренд",
                        "first_touch": "Hi Nadia, SoftUGC note",
                    },
                    {
                        "channel": "X DM",
                        "tier": "Tier-1",
                        "geo": "US",
                        "category": "SaaS",
                        "company": "ActiveXCo",
                        "person_name": "Sam",
                        "contact_url": "https://x.com/active_brand",
                        "x_url": "https://x.com/active_brand",
                        "why_icp": "B2C SaaS",
                        "first_touch": "Hi Sam, SoftUGC note",
                    },
                ],
                "rejected": [],
                "stats": {},
            }
        ),
        encoding="utf-8",
    )

    freshness_calls: list[tuple[str, str]] = []

    def tracking_freshness(plat: str, handle: str):
        freshness_calls.append((plat, handle))
        return {"fresh": True, "status": "fresh", "last_post_age_days": 5.0}

    json_out_path = tmp_path / "exported_verified.json"
    res = exp.run_export(
        from_verified_json=verified_path,
        json_out=json_out_path,
        dry_run=True,
        max_post_age_days=60,
        check_freshness=True,
        freshness_fn=tracking_freshness,
        token="test-tok",
    )
    assert freshness_calls == [("x", "active_brand")]
    exported_verified = json.loads(json_out_path.read_text(encoding="utf-8"))["verified"]
    sheet_rows = exp.rows_for_sheet(exported_verified)
    why_idx = exp.SHEET_HEADERS.index("Почему ЦА (кратко)")
    comp_idx = exp.SHEET_HEADERS.index("Бренд / Компания")
    sheet_by_comp = {row[comp_idx]: row[why_idx] for row in sheet_rows[1:]}
    assert "[post:" not in sheet_by_comp["WaSkipCo"]
    assert "[post: 5d ago]" in sheet_by_comp["ActiveXCo"]
    assert res["stats"]["stale_social_rejected"] == 0

    # Also verify treg_social_leads._live_x_call + search_reddit respect DB-backed monid budget guard
    db_path = tmp_path / "social_monid_guard.db"
    sconn = connect(db_path)
    init_db(sconn)
    sconn.close()
    monkeypatch.setenv("MONID_FREE_SOCIAL", "1")
    monkeypatch.setenv("MONID_PAID_SOCIAL_FALLBACK", "1")
    monkeypatch.setenv("MONID_ENRICH", "1")
    monkeypatch.setenv("CRMTG_DB_PATH", str(db_path))
    monkeypatch.setattr(mfs, "check_monid_ready", lambda *a, **kw: True)
    monkeypatch.setattr(treg_social_leads, "check_monid_ready", lambda *a, **kw: True)
    monkeypatch.setattr(mfs, "run_monid_free_status", lambda *a, **kw: (429, None))
    monkeypatch.setattr(
        mfs,
        "_run_monid_cli",
        lambda prov, ep, **kw: {
            "posts": [{"authorUsername": "rd_buyer", "permalink": "/r/SaaS/comments/1/x/", "selftext": "https://rdbuyer.io"}]
        },
    )
    monkeypatch.setattr(treg_social_leads, "call_status", lambda *a, **kw: (500, None))

    st_x, body_x = treg_social_leads._live_x_call("need ugc")
    assert st_x == 200 and isinstance(body_x, dict)
    rd_res_paid = treg_social_leads.search_reddit("SaaS", "UGC")
    assert isinstance(rd_res_paid, dict)

    check_conn = connect(db_path)
    rows_ledger = check_conn.execute(
        "SELECT provider, endpoint, cost_usd FROM enrichment_ledger WHERE provider = 'monid' ORDER BY id"
    ).fetchall()
    check_conn.close()
    assert [(r["provider"], r["endpoint"]) for r in rows_ledger] == [
        ("monid", mfs.EP_PAID_X_SEARCH),
        ("monid", mfs.EP_PAID_REDDIT_SEARCH),
    ]


def test_resolve_budget_db_path_uses_default_db_and_crmtg_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CRMTG_DB_PATH", raising=False)
    monkeypatch.delenv("CRMTG_DB", raising=False)

    default_db = tmp_path / "default_crm.db"
    c1 = connect(default_db)
    init_db(c1)
    c1.close()

    monkeypatch.setattr("app.db.DEFAULT_DB", default_db)
    assert treg_social_leads._resolve_budget_db_path() == default_db

    alt_db = tmp_path / "crmtg_env.db"
    c2 = connect(alt_db)
    init_db(c2)
    c2.close()

    monkeypatch.setenv("CRMTG_DB", str(alt_db))
    assert treg_social_leads._resolve_budget_db_path() == alt_db

    monkeypatch.setenv("CRMTG_DB_PATH", str(default_db))
    assert treg_social_leads._resolve_budget_db_path() == default_db


def test_direct_leadgen_script_execution_without_pythonpath() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    for rel_script in (
        "leadgen/treg_social_leads.py",
        "leadgen/follower_graph_leads.py",
        "leadgen/monid_free_social.py",
    ):
        proc = subprocess.run(
            [sys.executable, str(repo_root / rel_script), "--help"],
            cwd=str(repo_root),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"{rel_script} failed: {proc.stderr}"

    sys_py3 = shutil.which("python3")
    if sys_py3 and Path(sys_py3).resolve() != Path(sys.executable).resolve():
        for rel_script in ("leadgen/treg_social_leads.py", "leadgen/monid_free_social.py"):
            proc3 = subprocess.run(
                [sys_py3, str(repo_root / rel_script), "--help"],
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert proc3.returncode == 0, f"python3 {rel_script} failed: {proc3.stderr}"

    # Verify running scripts directly resolves leadgen.monid_free_social from this checkout (even with .pth present)
    probe_code = (
        "import runpy, sys, pathlib; "
        "script = pathlib.Path(sys.argv[1]); "
        "sys.path[0] = str(script.parent); "
        "runpy.run_path(str(script), run_name='not_main'); "
        "print(pathlib.Path(sys.modules['leadgen.monid_free_social'].__file__).resolve())"
    )
    for rel_script in (
        "leadgen/treg_social_leads.py",
        "leadgen/follower_graph_leads.py",
        "leadgen/social_freshness.py",
    ):
        probe = subprocess.run(
            [sys.executable, "-c", probe_code, str(repo_root / rel_script)],
            cwd=str(repo_root),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert probe.returncode == 0, f"probe {rel_script} failed: {probe.stderr}"
        resolved_mod = Path(probe.stdout.strip().splitlines()[-1]).resolve()
        assert resolved_mod == (repo_root / "leadgen" / "monid_free_social.py").resolve()


def test_tg_identity_bridge_x_profile_prefers_free_sft_then_falls_back(monkeypatch) -> None:
    from leadgen import monid_client, tg_identity_bridge

    free_calls: list[tuple[str, str]] = []
    paid_calls: list[tuple[str, str, dict]] = []

    def _fake_free(handle: str, *, lane: str = "contact_waterfall", **kwargs):
        free_calls.append((handle, lane))
        return {"username": handle, "description": "Telegram: @free_founder"}

    def _fake_paid(provider: str, endpoint: str, *, query=None, **kwargs):
        paid_calls.append((provider, endpoint, dict(query or {})))
        return {"username": (query or {}).get("username", ""), "description": "t.me/paid_founder"}

    monkeypatch.setattr(mfs, "fetch_x_profile_free", _fake_free)
    monkeypatch.setattr(monid_client, "check_monid_ready", lambda *a, **kw: True)
    monkeypatch.setattr(monid_client, "run_monid", _fake_paid)

    res_free = tg_identity_bridge._default_x_profile("@founder_free", allow_paid=False)
    assert res_free == {"username": "founder_free", "description": "Telegram: @free_founder"}
    assert free_calls == [("founder_free", "tg_identity_bridge")]
    assert paid_calls == []

    # When free sft returns None, allow_paid=False must stop, allow_paid=True falls back to paid twitterdata.io
    monkeypatch.setattr(mfs, "fetch_x_profile_free", lambda *a, **kw: None)
    assert tg_identity_bridge._default_x_profile("founder_paid", allow_paid=False) is None
    assert paid_calls == []

    res_paid = tg_identity_bridge._default_x_profile("@founder_paid", allow_paid=True)
    assert res_paid == {"username": "founder_paid", "description": "t.me/paid_founder"}
    assert paid_calls == [("twitterdata.io", "/users", {"username": "founder_paid"})]
