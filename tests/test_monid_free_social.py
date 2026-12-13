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


def test_treg_social_leads_live_x_and_reddit_monid_budget_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
