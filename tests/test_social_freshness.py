#!/usr/bin/env python3
"""Unit tests for social freshness gate (`social_freshness.py`, sheet export, and follower graph IG gate)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from app.db import connect, init_db, utc_now
from leadgen import export_manual_social_sheet as exp
from leadgen import follower_graph_leads as fg
from leadgen import social_freshness as sf
from leadgen.budget_guard import ensure_enrichment_ledger_table


def test_extract_latest_post_epoch_variants_and_empty_collection() -> None:
    assert sf.extract_latest_post_epoch({"posts": [{"createdUtc": 1765000000}, {"createdUtc": 1765100000}]}) == 1765100000
    assert sf.extract_latest_post_epoch({"data": {"tweets": [{"createdAt": "Tue Dec 08 12:00:00 +0000 2026"}]}}) == int(
        datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc).timestamp()
    )
    assert sf.extract_latest_post_epoch({"reels": [{"taken_at": 1764900000}]}) == 1764900000
    assert sf.extract_latest_post_epoch({"videos": [{"createTime": 1764800000000}]}) == 1764800000
    assert sf.extract_latest_post_epoch({"items": [{"postedAt": "2026-12-01T10:00:00Z"}]}) == int(
        datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    )
    assert sf.extract_latest_post_epoch({"posts": [{"created_utc": "1764700000"}]}) == 1764700000
    assert sf.extract_latest_post_epoch({"posts": [{"created_at": "2026-11-20T00:00:00+00:00"}]}) == int(
        datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc).timestamp()
    )
    assert sf.extract_latest_post_epoch({"posts": [{"timestamp": 1764600000}]}) == 1764600000
    assert sf.extract_latest_post_epoch({"posts": [{"taken_at_timestamp": 1765200000, "node": {"caption": "hi"}}, {"createdUtc": 1765100000, "data": {"id": "x"}}]}) == 1765200000
    rel_ep = sf.extract_latest_post_epoch({"videos": [{"publishedTime": "10 days ago"}]})
    assert isinstance(rel_ep, int) and rel_ep > 1_700_000_000
    # Must NOT treat profile account creation date as latest post when posts list is empty
    assert sf.extract_latest_post_epoch({"createdAt": "2012-01-01T00:00:00Z", "posts": []}) is None


def test_check_social_freshness_statuses_and_14d_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_path = tmp_path / "freshness_cache.json"
    monkeypatch.setenv("SOCIAL_FRESHNESS_CACHE_PATH", str(cache_path))
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    calls: list[tuple[str, str]] = []

    ts_15d = int((now - timedelta(days=15)).timestamp())
    ts_61d = int((now - timedelta(days=61)).timestamp())
    ts_4y = int((now - timedelta(days=1460)).timestamp())

    def fake_fetcher(platform: str, target: str) -> Any:
        calls.append((platform, target))
        if target == "fresh15d":
            return {"posts": [{"createdUtc": ts_15d}]}
        if target == "stale61d":
            return {"reels": [{"taken_at": ts_61d}]}
        if target == "stale4y":
            return {"videos": [{"createTime": ts_4y}]}
        if target == "ghost_empty":
            return {"reels": []}
        if target == "transient_429":
            return None
        if target == "boom":
            raise RuntimeError("network timeout")
        return {"posts": [{"text": "no timestamp"}]}

    # 1) 15d -> fresh across platforms
    for plat in ("x", "instagram", "tiktok", "youtube", "reddit"):
        res_fresh = sf.check_social_freshness(
            plat,
            "fresh15d",
            max_age_days=60,
            now=now,
            fetcher_fn=fake_fetcher,
        )
        assert res_fresh["fresh"] is True
        assert res_fresh["status"] == "fresh"
        assert res_fresh["last_post_age_days"] == pytest.approx(15.0, abs=0.1)
        assert res_fresh["cached"] is False

    # 2) Second check hits 14-day persistent JSON cache without calling fetcher_fn
    prev_calls = len(calls)
    res_cached = sf.check_social_freshness("x", "@fresh15d", max_age_days=60, now=now + timedelta(days=2), fetcher_fn=fake_fetcher)
    assert res_cached["cached"] is True
    assert res_cached["fresh"] is True
    assert res_cached["last_post_age_days"] == pytest.approx(17.0, abs=0.1)
    assert len(calls) == prev_calls

    # Cache dynamically flips to stale_post if enough days pass or max_age_days shrinks
    res_tighter = sf.check_social_freshness("x", "fresh15d", max_age_days=10, now=now, fetcher_fn=fake_fetcher)
    assert res_tighter["cached"] is True
    assert res_tighter["fresh"] is False
    assert res_tighter["status"] == "stale_post"

    # Cache expires after 14 days TTL -> re-fetches
    res_expired = sf.check_social_freshness("x", "fresh15d", max_age_days=60, now=now + timedelta(days=15), fetcher_fn=fake_fetcher)
    assert res_expired["cached"] is False
    assert len(calls) == prev_calls + 1

    # 3) 61d and 4y -> stale_post (rejected)
    res_61 = sf.check_social_freshness("instagram", "https://instagram.com/stale61d/", now=now, fetcher_fn=fake_fetcher)
    assert res_61["fresh"] is False and res_61["status"] == "stale_post"

    res_4y = sf.check_social_freshness("tiktok", "@stale4y", now=now, fetcher_fn=fake_fetcher)
    assert res_4y["fresh"] is False and res_4y["status"] == "stale_post"

    # 4) Explicit empty [] -> no_posts (rejected)
    res_empty = sf.check_social_freshness("instagram", "ghost_empty", now=now, fetcher_fn=fake_fetcher)
    assert res_empty["fresh"] is False and res_empty["status"] == "no_posts"

    # 5) Transient None / exception / missing timestamp -> unknown (fail-open, NOT cached)
    for unk_target in ("transient_429", "boom", "missing_ts"):
        res_u = sf.check_social_freshness("x", unk_target, now=now, fetcher_fn=fake_fetcher)
        assert res_u["fresh"] is True and res_u["status"] == "unknown"
        assert res_u["cached"] is False

    raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "x:transient_429" not in raw_cache
    assert "x:boom" not in raw_cache
    assert "instagram:ghost_empty" in raw_cache

    # 6) IG photo-only account (reels: [] + profile posts > 0) returns unknown (NOT no_posts, NOT cached)
    res_photo_only = sf.check_social_freshness(
        "instagram",
        "photo_only_brand",
        now=now,
        fetcher_fn=lambda _p, _h: {"reels": []},
        profile_fetcher_fn=lambda _h: {"handle": "photo_only_brand", "posts": 42},
    )
    assert res_photo_only["fresh"] is True
    assert res_photo_only["status"] == "unknown"
    raw_cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "instagram:photo_only_brand" not in raw_cache_after

    # IG reels: [] + profile posts == 0 -> confirmed no_posts (and cached)
    res_zero_posts = sf.check_social_freshness(
        "instagram",
        "zero_posts_brand",
        now=now,
        fetcher_fn=lambda _p, _h: {"reels": []},
        profile_fetcher_fn=lambda _h: {"handle": "zero_posts_brand", "posts": 0},
    )
    assert res_zero_posts["fresh"] is False
    assert res_zero_posts["status"] == "no_posts"
    raw_cache_after2 = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "instagram:zero_posts_brand" in raw_cache_after2

    # 7) Reddit allow_paid_fallback=False never calls search_reddit_anyapi
    reddit_anyapi_calls: list[str] = []
    monkeypatch.setattr(sf, "fetch_reddit_subreddit_posts_free", lambda *a, **kw: None)
    monkeypatch.setattr(sf, "search_reddit_anyapi", lambda *a, **kw: reddit_anyapi_calls.append("anyapi") or None)
    res_rd_free_only = sf.check_social_freshness("reddit", "r/SaaS", now=now, allow_paid_fallback=False)
    assert res_rd_free_only["status"] == "unknown"
    assert reddit_anyapi_calls == []


def test_filter_fresh_social_rows_batch_dedup_and_statuses(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    ts_fresh = int((now - timedelta(days=12)).timestamp())
    ts_stale = int((now - timedelta(days=90)).timestamp())
    fetched: list[tuple[str, str]] = []

    def fetcher(plat: str, handle: str) -> Any:
        fetched.append((plat, handle))
        if handle == "brand_fresh":
            return {"posts": [{"createdUtc": ts_fresh}]}
        if handle == "brand_stale":
            return {"reels": [{"taken_at": ts_stale}]}
        if handle == "brand_empty":
            return {"reels": []}
        return None

    rows = [
        {"company": "FreshX", "channel": "X", "contact_url": "https://x.com/brand_fresh"},
        {"company": "FreshXDup", "channel": "X", "x_url": "https://x.com/brand_fresh"},
        {"company": "StaleIG", "channel": "Instagram", "contact_url": "https://instagram.com/brand_stale"},
        {"company": "EmptyIG", "channel": "Instagram", "ig_url": "https://instagram.com/brand_empty"},
        {"company": "UnknownX", "channel": "X", "x_url": "https://x.com/brand_err"},
        {"company": "WhatsAppOnly", "channel": "WA (Non-US)", "contact_url": "https://wa.me/971501234567"},
    ]

    kept, dropped, stats = sf.filter_fresh_social_rows(
        rows,
        max_age_days=60,
        max_workers=2,
        fetcher_fn=fetcher,
        cache_path=tmp_path / "batch_cache.json",
        now=now,
    )
    assert [r["company"] for r in kept] == ["FreshX", "FreshXDup", "UnknownX", "WhatsAppOnly"]
    assert [r["company"] for r in dropped] == ["StaleIG", "EmptyIG"]
    assert kept[0]["freshness_status"] == "fresh"
    assert kept[0]["last_post_age_days"] == pytest.approx(12.0, abs=0.1)
    assert kept[2]["freshness_status"] == "unknown"
    assert kept[3]["freshness_status"] == "not_applicable"
    assert dropped[0]["freshness_status"] == "stale_post"
    assert dropped[1]["freshness_status"] == "no_posts"
    # brand_fresh deduplicated across 2 rows -> fetched once
    assert len([x for x in fetched if x == ("x", "brand_fresh")]) == 1
    assert stats["dropped"] == 2
    assert stats["kept"] == 4


def test_export_manual_social_sheet_freshness_gate_and_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "crm_fresh.db"
    conn = connect(db_path)
    init_db(conn)
    now_str = utc_now()
    conn.execute(
        """
        INSERT INTO leads (segment, status, lead_source, company, name, company_domain, phone, email, manual_action_url, description, created_at, updated_at)
        VALUES
          ('social_manual', 'new', 'meta_ads', 'FreshSkin', 'Founder', 'freshskin.co', '', '', 'https://x.com/freshskin', 'Skincare D2C brand', ?, ?),
          ('social_manual', 'new', 'meta_ads', 'DeadBrand', 'Founder', 'deadbrand.co', '', '', 'https://instagram.com/deadbrand', 'Old skincare D2C brand', ?, ?),
          ('social_manual', 'new', 'treg_apollo', 'WaBrand', 'Founder', 'wabrand.ae', '+971501112244', 'hi@wabrand.ae', 'https://wa.me/971501112244', 'GCC D2C brand', ?, ?)
        """,
        (now_str, now_str, now_str, now_str, now_str, now_str),
    )
    conn.commit()
    conn.close()

    def fake_llm(messages, **_kw):
        items = json.loads(messages[1]["content"].split("Verify these candidates:\n", 1)[1])
        return (
            json.dumps(
                [
                    {
                        "cand_id": it["cand_id"],
                        "is_real_icp": True,
                        "tier": "Tier-1",
                        "category": "D2C / E-com",
                        "why_icp": "D2C бренд",
                        "first_touch": f"Hey, saw {it['company']}. SoftUGC builds AI short-form on our owned account network (183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers). Want to see 3 demo reels for {it['company']}?",
                    }
                    for it in items
                ]
            ),
            "mock-model",
        )

    captured_puts: list[list[list[Any]]] = []

    def fake_http(method: str, url: str, _token: str, body: dict | None):
        if method == "GET":
            return {"properties": {"title": "CRM"}, "sheets": [{"properties": {"sheetId": 5, "title": exp.DEFAULT_TAB_NAME}}]}
        if method == "PUT":
            captured_puts.append(body["values"])
            return {"updatedCells": len(body["values"]) * len(exp.SHEET_HEADERS)}
        return {}

    def fake_freshness(plat: str, handle: str) -> dict[str, Any]:
        if handle == "deadbrand":
            return {"fresh": False, "status": "stale_post", "last_post_age_days": 140.0}
        return {"fresh": True, "status": "fresh", "last_post_age_days": 15.0}

    res = exp.run_export(
        db_path=db_path,
        dry_run=False,
        max_post_age_days=60,
        check_freshness=True,
        freshness_fn=fake_freshness,
        llm_chat_fn=fake_llm,
        http_fn=fake_http,
        token="test-tok",
    )
    assert res["stats"]["stale_social_rejected"] == 1
    assert res["export"]["written_rows"] == 2
    written = captured_puts[0]
    assert written[0] == exp.SHEET_HEADERS
    assert len(written[0]) == 16
    assert [r[9] for r in written[1:]] == ["WaBrand", "FreshSkin"]
    assert "[post:" not in written[1][13]
    assert "[post: 15d ago]" in written[2][13]

    # --skip-freshness-check / check_freshness=False keeps deadbrand
    res_skip = exp.run_export(
        db_path=db_path,
        dry_run=True,
        check_freshness=False,
        freshness_fn=fake_freshness,
        llm_chat_fn=fake_llm,
        http_fn=fake_http,
        token="test-tok",
    )
    assert res_skip["stats"]["stale_social_rejected"] == 0
    assert res_skip["export"]["written_rows"] == 3


def test_follower_graph_ig_freshness_gate_and_60d_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sig = inspect.signature(fg.collect_follower_leads)
    assert sig.parameters["max_post_age_days"].default == 60

    monkeypatch.setenv("SOCIAL_FRESHNESS_CACHE_PATH", str(tmp_path / "fg_fresh_cache.json"))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_enrichment_ledger_table(conn)

    now = datetime.now(timezone.utc)
    fresh_iso = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(days=80)).isoformat().replace("+00:00", "Z")

    def fake_treg(endpoint: str, **kwargs):
        if endpoint == fg.EP_IG_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "data": [
                            {
                                "username": "ig_fresh_brand",
                                "full_name": "Fresh Brand",
                                "biography": "Skincare D2C Riyadh https://freshig.sa",
                                "is_private": False,
                                "follower_count": 4500,
                                "profile_pic_url": "https://cdn.example.com/1.jpg",
                            },
                            {
                                "username": "ig_stale_brand",
                                "full_name": "Stale Brand",
                                "biography": "Skincare D2C Riyadh https://staleig.sa",
                                "is_private": False,
                                "follower_count": 4500,
                                "profile_pic_url": "https://cdn.example.com/2.jpg",
                            },
                            {
                                "username": "ig_empty_brand",
                                "full_name": "Empty Brand",
                                "biography": "Skincare D2C Riyadh https://emptyig.sa",
                                "is_private": False,
                                "follower_count": 4500,
                                "profile_pic_url": "https://cdn.example.com/3.jpg",
                            },
                        ],
                        "pagination_token": "",
                    }
                },
                0.002,
            )
        return 404, {}, 0.0

    def fake_free_monid(kind: str, handle: str, **kwargs):
        if kind == "ig_reels":
            if handle == "ig_fresh_brand":
                return {"reels": [{"id": "r1", "postedAt": fresh_iso}]}
            if handle == "ig_stale_brand":
                return {"reels": [{"id": "r2", "postedAt": stale_iso}]}
            if handle == "ig_empty_brand":
                return {"reels": []}
        if kind == "ig_profile" and handle == "ig_empty_brand":
            return {"handle": "ig_empty_brand", "posts": 0}
        return None

    leads, _state, stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("instagram",),
        seeds_x=(),
        seeds_ig=("seed_ig",),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=20,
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
        jev_cache_path=tmp_path / "jev.json",
        freshness_cache_path=tmp_path / "fg_fresh.json",
    )
    conn.close()

    assert [lead["instagram_handle"] for lead in leads] == ["ig_fresh_brand"]
    assert stats["dropped_inactive"] == 2


def test_export_wa_lead_not_dropped_on_stale_secondary_x_url(tmp_path: Path) -> None:
    db_path = tmp_path / "crm_wa_sec.db"
    conn = connect(db_path)
    init_db(conn)
    now_str = utc_now()
    conn.execute(
        """
        INSERT INTO leads (segment, status, lead_source, company, name, company_domain, phone, email, manual_action_url, secondary_contact_json, description, created_at, updated_at)
        VALUES
          ('social_manual', 'new', 'treg_apollo', 'WaBrand', 'Founder', 'wabrand.ae', '+971501112244', 'hi@wabrand.ae', 'https://wa.me/971501112244', '{"x_url": "https://x.com/stale_secondary"}', 'GCC D2C brand', ?, ?),
          ('social_manual', 'new', 'meta_ads', 'XStaleBrand', 'Founder', 'xstale.co', '', '', 'https://x.com/stale_primary', '{}', 'Skincare D2C brand', ?, ?)
        """,
        (now_str, now_str, now_str, now_str),
    )
    conn.commit()
    conn.close()

    def fake_llm(messages, **_kw):
        items = json.loads(messages[1]["content"].split("Verify these candidates:\n", 1)[1])
        return (
            json.dumps(
                [
                    {
                        "cand_id": it["cand_id"],
                        "is_real_icp": True,
                        "tier": "Tier-1",
                        "category": "D2C / E-com",
                        "why_icp": "D2C бренд",
                        "first_touch": f"Hey, saw {it['company']}. SoftUGC builds AI short-form on our owned account network (183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers). Want to see 3 demo reels for {it['company']}?",
                    }
                    for it in items
                ]
            ),
            "mock-model",
        )

    res = exp.run_export(
        db_path=db_path,
        dry_run=True,
        max_post_age_days=60,
        check_freshness=True,
        freshness_fn=lambda plat, handle: {"fresh": False, "status": "stale_post", "last_post_age_days": 150.0},
        llm_chat_fn=fake_llm,
        token="test-tok",
    )
    assert res["stats"]["stale_social_rejected"] == 1
    assert [r["company"] for r in res["verified_preview"]] == ["WaBrand"]


def test_follower_graph_freshness_x_free_only_ig_when_free_sft_disabled_and_empty_x_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_enrichment_ledger_table(conn)

    # 1) When free_sft is False (MONID_FREE_SOCIAL=0), IG freshness_fn STILL runs and drops stale IG
    monkeypatch.setenv("MONID_FREE_SOCIAL", "0")

    def treg_ig(endpoint: str, **kwargs):
        if endpoint == fg.EP_IG_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "data": [
                            {
                                "username": "ig_keep",
                                "full_name": "IG Keep",
                                "biography": "Skincare D2C Riyadh https://igkeep.sa",
                                "is_private": False,
                                "follower_count": 4000,
                                "profile_pic_url": "https://cdn.example.com/1.jpg",
                            },
                            {
                                "username": "ig_drop",
                                "full_name": "IG Drop",
                                "biography": "Skincare D2C Riyadh https://igdrop.sa",
                                "is_private": False,
                                "follower_count": 4000,
                                "profile_pic_url": "https://cdn.example.com/2.jpg",
                            },
                        ],
                        "pagination_token": "",
                    }
                },
                0.002,
            )
        return 404, {}, 0.0

    ig_leads, _, ig_stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("instagram",),
        seeds_x=(),
        seeds_ig=("seed_ig",),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=10,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        treg_call_fn=treg_ig,
        freshness_fn=lambda plat, h: {"fresh": False, "status": "stale_post", "last_post_age_days": 95.0}
        if h == "ig_drop"
        else {"fresh": True, "status": "fresh", "last_post_age_days": 5.0},
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_ig.json",
        freshness_cache_path=tmp_path / "fg_ig_fresh.json",
    )
    assert [l["instagram_handle"] for l in ig_leads] == ["ig_keep"]
    assert ig_stats["dropped_inactive"] == 1

    # 2) X in free_only_mode ($0 budget): checks X freshness via freshness_fn and drops stale X
    def free_x_only(kind: str, handle: str, **kwargs):
        if kind == "x_followers":
            return {
                "followers": [
                    {
                        "handle": "x_fresh_lead",
                        "displayName": "X Fresh",
                        "bio": "Building skincare D2C Riyadh https://xfresh.sa",
                        "followers": 3000,
                        "avatarUrl": "https://pbs.twimg.com/1.jpg",
                    },
                    {
                        "handle": "x_stale_lead",
                        "displayName": "X Stale",
                        "bio": "Building skincare D2C Riyadh https://xstale.sa",
                        "followers": 3000,
                        "avatarUrl": "https://pbs.twimg.com/2.jpg",
                    },
                ]
            }
        return None

    x_leads, _, x_stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("seed_x",),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=0.0,
        ofm_share_pct=0,
        max_followers_per_seed=10,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        free_monid_fn=free_x_only,
        freshness_fn=lambda plat, h: {"fresh": False, "status": "stale_post", "last_post_age_days": 120.0}
        if h == "x_stale_lead"
        else {"fresh": True, "status": "fresh", "last_post_age_days": 8.0},
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_x.json",
        freshness_cache_path=tmp_path / "fg_x_fresh.json",
    )
    assert [l["id"] for l in x_leads] == ["follower_graph:x:x_fresh_lead"]
    assert x_stats["dropped_inactive"] == 1

    # 3) EP_X_POSTS returning explicit 200 empty {"posts": []} drops candidate as no_posts
    def treg_empty_x_posts(endpoint: str, **kwargs):
        if endpoint == fg.EP_X_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "followers": [
                            {
                                "screen_name": "x_zero_posts",
                                "name": "Zero Posts",
                                "description": "D2C brand Riyadh https://zeroposts.sa",
                                "followers_count": 3000,
                                "location": "Riyadh, Saudi Arabia",
                            }
                        ],
                        "more_users": False,
                    }
                },
                0.001,
            )
        if endpoint == fg.EP_X_POSTS:
            return 200, {"posts": []}, 0.001
        return 404, {}, 0.0

    zp_leads, _, zp_stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("x",),
        seeds_x=("seed_x",),
        seeds_ig=(),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=10,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        treg_call_fn=treg_empty_x_posts,
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_zp.json",
        freshness_cache_path=tmp_path / "fg_zp_fresh.json",
    )
    conn.close()
    assert zp_leads == []
    assert zp_stats["dropped_inactive"] == 1


def test_ig_photo_profile_missing_posts_count_is_unknown_and_not_cached(tmp_path: Path) -> None:
    assert inspect.signature(sf.check_social_freshness).parameters["allow_paid_fallback"].default is False
    assert inspect.signature(sf.filter_fresh_social_rows).parameters["allow_paid_fallback"].default is False

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "ig_missing_posts_cache.json"

    res_missing = sf.check_social_freshness(
        "instagram",
        "photo_no_count",
        now=now,
        cache_path=cache_path,
        fetcher_fn=lambda _p, _t: {"reels": []},
        profile_fetcher_fn=lambda _p, _t: {"handle": "photo_no_count", "biography": "Skincare brand"},
    )
    assert res_missing["fresh"] is True
    assert res_missing["status"] == "unknown"
    assert not cache_path.exists()

    res_zero = sf.check_social_freshness(
        "instagram",
        "explicit_zero_brand",
        now=now,
        cache_path=cache_path,
        fetcher_fn=lambda _p, _t: {"reels": []},
        profile_fetcher_fn=lambda _p, _t: {"handle": "explicit_zero_brand", "posts": 0},
    )
    assert res_zero["fresh"] is False
    assert res_zero["status"] == "no_posts"
    assert cache_path.exists()


def test_ig_empty_posts_list_with_positive_posts_count_is_unknown_and_reused_in_follower_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "ig_empty_list_count42_cache.json"

    assert sf._extract_ig_posts_count({"posts": [], "postsCount": 42}) == 42
    res_42 = sf.check_social_freshness(
        "instagram",
        "apify_photo_brand",
        now=now,
        cache_path=cache_path,
        fetcher_fn=lambda _p, _t: {"reels": []},
        profile_fetcher_fn=lambda _p, _t: {"posts": [], "postsCount": 42},
    )
    assert res_42["fresh"] is True
    assert res_42["status"] == "unknown"
    assert not cache_path.exists()

    # In follower_graph_leads, previously fetched IG profile is reused on freshness check
    # even when freshness_fn returns raw {"reels": []}, avoiding duplicate profile fetches.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_enrichment_ledger_table(conn)

    prof_calls: list[str] = []

    def treg_followers_only(endpoint: str, **kwargs):
        if endpoint == fg.EP_IG_FOLLOWERS:
            return (
                200,
                {
                    "data": {
                        "data": [
                            {
                                "username": "ig_photo_reused",
                                "full_name": "Photo Brand",
                                "biography": "",
                                "is_private": False,
                                "follower_count": 4800,
                                "profile_pic_url": "https://cdn.example.com/p.jpg",
                            }
                        ],
                        "pagination_token": "",
                    }
                },
                0.002,
            )
        return 404, {}, 0.0

    def free_monid_once(kind: str, handle: str, **kwargs):
        if kind == "ig_profile":
            prof_calls.append(handle)
            return {
                "handle": handle,
                "bio": "D2C Skincare Riyadh https://photobrand.sa",
                "followers_count": 4800,
                "posts": [],
                "postsCount": 42,
            }
        return None

    leads, _state, stats = fg.collect_follower_leads(
        day=date(2026, 12, 8),
        state={},
        market_profile="gcc_december",
        platforms=("instagram",),
        seeds_x=(),
        seeds_ig=("seed_ig",),
        seeds_x_ofm=(),
        seeds_ig_ofm=(),
        budget_usd=1.0,
        ofm_share_pct=0,
        max_followers_per_seed=5,
        max_degree=1,
        fit_threshold=1.5,
        conn=conn,
        treg_call_fn=treg_followers_only,
        free_monid_fn=free_monid_once,
        freshness_fn=lambda _p, _h: {"reels": []},
        jev_direct_fn=lambda _: {
            "fit": 1.85,
            "enough": 0.95,
            "business_type": "d2c_physical",
            "role": "founder_exec",
            "is_gcc_mena": 0.95,
        },
        jev_cache_path=tmp_path / "jev_reused.json",
        freshness_cache_path=tmp_path / "fg_reused_fresh.json",
    )
    conn.close()

    assert prof_calls == ["ig_photo_reused"]
    assert [l["instagram_handle"] for l in leads] == ["ig_photo_reused"]
    assert stats["dropped_inactive"] == 0
