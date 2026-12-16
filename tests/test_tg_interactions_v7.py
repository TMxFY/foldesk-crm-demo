import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    Document,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    InputStickerSetEmpty,
    User,
)

from app.db import connect, init_db
from app.telegram_gateway import (
    GatewayError,
    TelethonGateway,
    _extract_message_media,
    _parse_schedule_date,
)
from tests.fake_gateway import FakeGateway
from app.tg_interactions import (
    _ensure_v7_schema,
    cancel_snooze_on_incoming_reply,
    compute_vlad_queue_counts,
    create_internal_note,
    dialog_matches_vlad_queue,
    enrich_lead_profile,
    execute_video_macro,
    list_dialog_presence,
    list_internal_notes,
    list_media_snippets,
    list_notifications,
    mark_notification_read,
    push_notification,
    set_dialog_chat_state,
    set_message_pinned,
    soft_delete_message,
    toggle_message_reaction,
    upsert_dialog_presence,
)


def _pack_5bit_waveform(values: list[int]) -> bytes:
    total_bits = len(values) * 5
    buf = bytearray((total_bits + 7) // 8)
    for idx, raw in enumerate(values):
        val = max(0, min(31, int(raw)))
        bit_offset = idx * 5
        byte_idx = bit_offset // 8
        shift = bit_offset % 8
        buf[byte_idx] |= (val << shift) & 0xFF
        if shift > 3:
            buf[byte_idx + 1] |= (val >> (8 - shift)) & 0xFF
    return bytes(buf)


def _seed_crm(conn):
    now = "2026-11-29T10:00:00"
    conn.execute(
        """
        INSERT INTO accounts (id, phone, session_path, status, created_at)
        VALUES (1, '+79990001122', 'data/sessions/test.session', 'connected', ?)
        """,
        (now,),
    )
    conn.execute(
        """
        INSERT INTO leads (id, account_id, telegram_user_id, username, name, status, amount, lead_source, created_at, updated_at)
        VALUES (10, 1, 5001, 'alice_founder', 'Alice Founder', 'talking', 7500, 'tg_ad_spy', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (id, account_id, peer_type, peer_id, username, title, last_from_peer, lead_id, created_at, updated_at)
        VALUES (100, 1, 'user', 5001, 'alice_founder', 'Alice Founder', 0, 10, ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO messages (id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at)
        VALUES (200, 100, 9001, 'in', 'Привет! Смотрим ваши кейсы на https://softugc-brand.example/brief и инсту https://instagram.com/alicebrand', ?, ?, ?)
        """,
        (now, now, now),
    )
    conn.commit()


def test_extract_media_waveform_sticker_gif_and_video_note():
    # 1) 5-bit Telethon waveform bitstream -> 36 bars in 15..100
    samples = [0, 5, 10, 15, 20, 25, 31] * 10  # 70 samples
    packed = _pack_5bit_waveform(samples)
    voice_doc = Document(
        id=1,
        access_hash=2,
        file_reference=b"",
        date=datetime.now(timezone.utc),
        mime_type="audio/ogg",
        size=1024,
        dc_id=2,
        attributes=[DocumentAttributeAudio(duration=12, voice=True, waveform=packed)],
    )
    voice_info = _extract_message_media(SimpleNamespace(document=voice_doc, voice=True))
    assert voice_info["media_type"] == "voice"
    assert voice_info["media_duration"] == 12
    wf = voice_info["media_waveform"]
    assert isinstance(wf, list)
    assert len(wf) == 36
    assert all(15 <= v <= 100 for v in wf)
    assert min(wf) == 15
    assert max(wf) == 100

    # 2) Stickers: .webp, .webm (with DocumentAttributeVideo!), .tgs
    for fname, mime, extra_attrs in (
        ("pack.webp", "image/webp", []),
        ("anim_vid.webm", "video/webm", [DocumentAttributeVideo(duration=2.0, w=512, h=512)]),
        ("lottie.tgs", "application/x-tgsticker", []),
    ):
        s_doc = Document(
            id=2,
            access_hash=3,
            file_reference=b"",
            date=datetime.now(timezone.utc),
            mime_type=mime,
            size=512,
            dc_id=2,
            attributes=[
                *extra_attrs,
                DocumentAttributeSticker(alt="🔥", stickerset=InputStickerSetEmpty()),
                DocumentAttributeFilename(file_name=fname),
            ],
        )
        s_info = _extract_message_media(SimpleNamespace(document=s_doc))
        assert s_info["media_type"] == "sticker"
        assert s_info["media_filename"] == fname

    # 3) Animated GIF (DocumentAttributeAnimated + DocumentAttributeVideo)
    gif_doc = Document(
        id=3,
        access_hash=4,
        file_reference=b"",
        date=datetime.now(timezone.utc),
        mime_type="video/mp4",
        size=2048,
        dc_id=2,
        attributes=[
            DocumentAttributeVideo(duration=3.0, w=320, h=240),
            DocumentAttributeAnimated(),
        ],
    )
    gif_info = _extract_message_media(SimpleNamespace(document=gif_doc))
    assert gif_info["media_type"] == "gif"

    # 4) Video note (round_message=True)
    vnote_doc = Document(
        id=4,
        access_hash=5,
        file_reference=b"",
        date=datetime.now(timezone.utc),
        mime_type="video/mp4",
        size=4096,
        dc_id=2,
        attributes=[DocumentAttributeVideo(duration=9.0, w=384, h=384, round_message=True)],
    )
    vnote_info = _extract_message_media(SimpleNamespace(document=vnote_doc))
    assert vnote_info["media_type"] == "video_note"
    assert vnote_info["media_duration"] == 9


def test_fake_gateway_interactions_and_schedule_date(tmp_path):
    gw = FakeGateway(
        history={
            5001: [
                {"telegram_message_id": 11, "text": "Исходное сообщение", "direction": "in"},
            ]
        }
    )

    async def _run():
        # Reactions
        r1 = await gw.send_reaction("s.session", 5001, 11, "🔥")
        assert r1["emoji"] == "🔥"
        assert gw.reaction_state[(5001, 11)] == "🔥"
        r2 = await gw.send_reaction("s.session", 5001, 11, None)
        assert r2["emoji"] is None
        assert gw.reaction_state[(5001, 11)] is None

        # Forward
        fwd = await gw.forward_message("s.session", 5001, 11, 5002)
        assert fwd["from_peer_id"] == 5001
        assert fwd["to_peer_id"] == 5002
        assert fwd["text"] == "Исходное сообщение"
        assert len(gw.forwarded) == 1
        assert len(gw.history[5002]) == 1

        # Pin & Unpin
        pin_res = await gw.pin_message("s.session", 5001, 11)
        assert pin_res["is_pinned"] is True
        assert gw.pinned_state[(5001, 11)] is True
        unpin_res = await gw.pin_message("s.session", 5001, 11, unpin=True)
        assert unpin_res["is_pinned"] is False
        assert gw.pinned_state[(5001, 11)] is False

        # Typing actions
        for act in ("typing", "record_audio", "record_round", "cancel"):
            t_res = await gw.send_typing_action("s.session", 5001, act)
            assert t_res["action"] == act
        assert [x["action"] for x in gw.typing_actions] == [
            "typing",
            "record_audio",
            "record_round",
            "cancel",
        ]
        with pytest.raises(GatewayError):
            await gw.send_typing_action("s.session", 5001, "unknown_action")

        # Schedule dates (ISO & when_online)
        s_iso = await gw.send_message(
            "s.session", 5001, "Отложенное", schedule_date="2026-12-01T15:30:00Z"
        )
        assert s_iso["schedule_date"] == "2026-12-01T15:30:00"
        s_online = await gw.send_message("s.session", 5001, "Когда онлайн", schedule_date="when_online")
        assert s_online["schedule_date"] == "when_online"

        media_file = tmp_path / "voice.ogg"
        media_file.write_bytes(b"OggS-real-test")
        s_media = await gw.send_media_message(
            "s.session",
            5001,
            str(media_file),
            media_type="voice",
            duration=4,
            schedule_date="when_online",
        )
        assert s_media["schedule_date"] == "when_online"
        assert _parse_schedule_date("when_online") == 0x7FFFFFFE

        with pytest.raises(GatewayError):
            await gw.send_message("s.session", 5001, "bad", schedule_date="not-a-date")

        # Delete
        del_res = await gw.delete_message("s.session", 5001, 11, revoke=True)
        assert del_res["deleted"] is True
        assert del_res["revoke"] is True
        assert all(m["telegram_message_id"] != 11 for m in gw.history[5001])

    asyncio.run(_run())


def test_telethon_gateway_bot_filter_and_tl_requests():
    gw = TelethonGateway()
    bot_user = User(id=777001, first_name="Bot", username="helper_bot", bot=True)
    human_user = User(id=777002, first_name="Human", username="real_lead", bot=False)

    def _ev(sender):
        async def _get_sender():
            return sender

        return SimpleNamespace(
            is_private=True,
            is_group=False,
            is_channel=False,
            message=SimpleNamespace(id=55, message="hi", out=False, date=datetime.now(timezone.utc)),
            get_sender=_get_sender,
        )

    assert asyncio.run(gw._private_payload(_ev(bot_user))) is None
    lead_payload = asyncio.run(gw._private_payload(_ev(human_user)))
    assert lead_payload is not None and lead_payload["telegram_user_id"] == 777002

    # Mock Telethon client to verify TL requests
    calls = []

    class _MockClient:
        async def __call__(self, req):
            calls.append(req)
            return SimpleNamespace(updates=[SimpleNamespace(id=888)])

        async def get_input_entity(self, target):
            return target

        async def delete_messages(self, target, ids, *, revoke=True):
            calls.append(("delete_messages", target, list(ids), revoke))

        async def pin_message(self, target, msg_id):
            calls.append(("pin_message", target, msg_id))

        async def unpin_message(self, target, msg_id):
            calls.append(("unpin_message", target, msg_id))

    async def _fake_open(session_path):
        return _MockClient(), False

    gw._open = _fake_open  # type: ignore[method-assign]

    async def _run_tl():
        await gw.send_reaction("s.session", 5001, 10, "❤️")
        await gw.forward_message("s.session", 5001, 10, 5002)
        await gw.delete_message("s.session", 5001, 10, revoke=True)
        await gw.pin_message("s.session", 5001, 10, unpin=False)
        await gw.pin_message("s.session", 5001, 10, unpin=True)
        await gw.send_typing_action("s.session", 5001, "record_round")

    asyncio.run(_run_tl())
    assert calls[0].__class__.__name__ == "SendReactionRequest"
    assert calls[1].__class__.__name__ == "ForwardMessagesRequest"
    assert calls[2] == ("delete_messages", 5001, [10], True)
    assert calls[3] == ("pin_message", 5001, 10)
    assert calls[4] == ("unpin_message", 5001, 10)
    assert calls[5].__class__.__name__ == "SetTypingRequest"


def test_interactions_reactions_soft_delete_pin_and_chat_state(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    _seed_crm(conn)

    # Reactions toggle on & off
    res1 = toggle_message_reaction(conn, 100, 9001, "🔥", actor="Владислав")
    assert res1["reactions"] == [{"emoji": "🔥", "count": 1, "me": True}]
    res2 = toggle_message_reaction(conn, 100, 9001, "❤️", actor="Владислав")
    assert res2["reactions"] == [
        {"emoji": "🔥", "count": 1, "me": True},
        {"emoji": "❤️", "count": 1, "me": True},
    ]
    res3 = toggle_message_reaction(conn, 100, 9001, "🔥", actor="Владислав")
    assert res3["reactions"] == [{"emoji": "❤️", "count": 1, "me": True}]

    # Pin / Unpin message
    pin1 = set_message_pinned(conn, 100, 9001, True)
    assert pin1["is_pinned"] is True
    assert conn.execute("SELECT is_pinned FROM messages WHERE id = 200").fetchone()[0] == 1
    pin0 = set_message_pinned(conn, 100, 9001, False)
    assert pin0["is_pinned"] is False

    # Dialog chat state
    st = set_dialog_chat_state(conn, 100, pinned=True, muted=True, archived=True)
    assert st["is_pinned_chat"] == 1
    assert st["muted"] == 1
    assert st["archived"] == 1
    st2 = set_dialog_chat_state(conn, 100, archived=False)
    assert st2["is_pinned_chat"] == 1
    assert st2["archived"] == 0

    # Soft delete preserves row for audit-log
    del_res = soft_delete_message(conn, 100, 9001, deleted_by="Влад")
    assert del_res["deleted"] is True
    row = conn.execute("SELECT id, deleted_at, deleted_by, text FROM messages WHERE id = 200").fetchone()
    assert row is not None
    assert row["deleted_at"] is not None
    assert row["deleted_by"] == "Влад"
    assert "softugc-brand.example" in row["text"]
    ev = conn.execute(
        "SELECT event_type FROM lead_events WHERE lead_id = 10 AND event_type = 'message_deleted'"
    ).fetchone()
    assert ev is not None


def test_internal_notes_notifications_presence_and_snippets(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    _seed_crm(conn)

    snippets = list_media_snippets(conn)
    shortcuts = {s["shortcut"] for s in snippets}
    assert {"/videos-macro", "/cases", "/pricing", "/call"}.issubset(shortcuts)
    for s in snippets:
        assert "creatoros" not in s["body"].lower()

    # Internal notes create mention notifications
    note = create_internal_note(
        conn, 100, "Влад", "Привет @Тим, посмотри бюджет и закинь @Влад апдейт", mentions=["Тим"]
    )
    assert "Тим" in note["mentions"]
    assert "Влад" in note["mentions"]
    notes = list_internal_notes(conn, 100)
    assert len(notes) == 1

    tim_notifs = list_notifications(conn, user_target="Тим", unread_only=True)
    assert len(tim_notifs) == 1
    assert tim_notifs[0]["kind"] == "mention"

    # Push extra notification & mark read
    extra = push_notification(conn, user_target="all", kind="reply", title="Новый ответ", body="Клиент ответил", dialog_id=100, lead_id=10)
    assert len(list_notifications(conn, user_target="Тим", unread_only=True)) == 2
    mark_notification_read(conn, extra["id"])
    assert len(list_notifications(conn, user_target="Тим", unread_only=True)) == 1
    mark_notification_read(conn, None)
    assert len(list_notifications(conn, user_target="Тим", unread_only=True)) == 0

    # Presence TTL
    upsert_dialog_presence(conn, 100, "Влад", action="typing")
    active = list_dialog_presence(conn, 100, ttl_seconds=45)
    assert len(active) == 1
    assert active[0]["user_name"] == "Влад"
    assert active[0]["action"] == "typing"

    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute("UPDATE dialog_presence SET updated_at = ? WHERE dialog_id = 100", (stale_ts,))
    conn.commit()
    assert list_dialog_presence(conn, 100, ttl_seconds=45) == []


def test_video_macro_snooze_auto_cancel_enrich_and_vlad_queues(tmp_path):
    conn = connect(tmp_path / "crm.db")
    init_db(conn)
    _seed_crm(conn)
    _ensure_v7_schema(conn)

    # Seed peer_profile + campaign Step 1 for enrich_lead_profile
    now = "2026-11-29T10:00:00"
    conn.execute(
        """
        INSERT INTO peer_profiles (account_id, peer_id, username, bio, personal_channel, is_premium, fetched_at, updated_at)
        VALUES (1, 5001, 'alice_founder', 'CMO at AliceBrand https://alicebrand.io', 'https://t.me/alice_channel', 1, ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO campaigns (id, name, account_id, daily_limit, status, created_at, updated_at)
        VALUES (5, 'Whales EN', 1, 20, 'running', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (campaign_id, lead_id, telegram_user_id, username, company, website, hook, step1_text, current_step, status, created_at, updated_at)
        VALUES (5, 10, 5001, 'alice_founder', 'AliceBrand', 'https://alicebrand.io', 'Saw your TikTok ads', 'Hey Alice, saw your TikTok ads...', 1, 'replied', ?, ?)
        """,
        (now, now),
    )
    conn.commit()

    enriched = enrich_lead_profile(conn, 10)
    assert enriched["bio"] == "CMO at AliceBrand https://alicebrand.io"
    assert enriched["is_premium"] is True
    assert enriched["telegram_channel"] == "https://t.me/alice_channel"
    assert enriched["instagram"] == "https://instagram.com/alicebrand"
    assert "https://softugc-brand.example/brief" in enriched["links"]
    assert enriched["step1_text"] == "Hey Alice, saw your TikTok ads..."
    assert enriched["campaign"]["campaign_name"] == "Whales EN"

    # Video macro sets videos_sent + snooze_until + lead_event
    macro = execute_video_macro(conn, 10, snooze_hours=24)
    assert macro["video_status"] == "videos_sent"
    assert macro["snooze_until"] is not None
    lead_row = conn.execute("SELECT video_status, videos_sent_at, snooze_until FROM leads WHERE id = 10").fetchone()
    assert lead_row["video_status"] == "videos_sent"
    assert lead_row["snooze_until"] is not None

    # Auto-cancel snooze on incoming client reply
    cancel_res = cancel_snooze_on_incoming_reply(conn, 100)
    assert cancel_res["cancelled_count"] == 1
    assert cancel_res["lead_ids"] == [10]
    assert conn.execute("SELECT snooze_until FROM leads WHERE id = 10").fetchone()["snooze_until"] is None

    # Vlad queues: waiting_videos, videos_sent, videos_silent_24h, whales
    ref_now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    silent_ts = (ref_now - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute(
        "UPDATE leads SET videos_sent_at = ?, snooze_until = NULL WHERE id = 10",
        (silent_ts,),
    )
    # Add second dialog waiting_videos (not whale)
    conn.execute(
        """
        INSERT INTO leads (id, account_id, telegram_user_id, username, name, status, amount, video_status, created_at, updated_at)
        VALUES (11, 1, 5002, 'bob_ecom', 'Bob Ecom', 'talking', 1200, 'waiting_videos', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (id, account_id, peer_type, peer_id, username, title, last_from_peer, unread_count, lead_id, created_at, updated_at)
        VALUES (101, 1, 'user', 5002, 'bob_ecom', 'Bob Ecom', 1, 2, 11, ?, ?)
        """,
        (now, now),
    )
    conn.commit()

    counts = compute_vlad_queue_counts(conn, now=ref_now)
    assert counts["all"] == 2
    assert counts["unread"] == 1
    assert counts["waiting_videos"] == 1
    assert counts["videos_sent"] == 1
    assert counts["videos_silent_24h"] == 1
    assert counts["whales"] == 1

    assert dialog_matches_vlad_queue(
        {"video_status": "videos_sent", "videos_sent_at": silent_ts, "last_from_peer": 0, "archived": 0},
        "videos_silent_24h",
        now=ref_now,
    ) is True
    assert dialog_matches_vlad_queue(
        {"video_status": "videos_sent", "videos_sent_at": silent_ts, "last_from_peer": 1, "archived": 0},
        "videos_silent_24h",
        now=ref_now,
    ) is False


def test_telethon_gateway_send_media_message_uses_scaled_media_timeout_and_metadata(tmp_path, monkeypatch):
    gw = TelethonGateway()
    gw._rpc_timeout = 25.0
    gw._media_upload_timeout = 180.0

    small_file = tmp_path / "small.pdf"
    small_file.write_bytes(b"%PDF-1.4 small")
    assert gw._media_upload_timeout_for(str(small_file)) >= 180.0

    big_file = tmp_path / "big.mp4"
    with open(big_file, "wb") as fh:
        fh.truncate(18 * 1024 * 1024)
    big_timeout = gw._media_upload_timeout_for(str(big_file))
    assert big_timeout >= 240.0
    assert big_timeout != gw._rpc_timeout

    wait_timeouts: list[float | None] = []
    orig_wait_for = asyncio.wait_for

    async def _spy_wait_for(aw, timeout=None):
        wait_timeouts.append(timeout)
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", _spy_wait_for)

    send_calls: list[tuple[tuple, dict]] = []

    class _FullClient:
        async def upload_file(self, *args, **kwargs):
            return None

        async def send_file(self, target, path, **kwargs):
            send_calls.append(((target, path), dict(kwargs)))
            return SimpleNamespace(id=701, message=kwargs.get("caption") or "", date=datetime.now(timezone.utc))

    class _MinimalClient:
        async def send_file(self, target, path, caption=None, voice_note=False, video_note=False):
            send_calls.append(((target, path), {"caption": caption, "voice_note": voice_note, "video_note": video_note}))
            return SimpleNamespace(id=702, message=caption or "", date=datetime.now(timezone.utc))

    current_client = [_FullClient()]

    async def _fake_open(session_path: str):
        return current_client[0], False

    gw._open = _fake_open  # type: ignore[method-assign]

    async def _run():
        res_vid = await gw.send_media_message(
            "s.session",
            5001,
            str(big_file),
            media_type="video",
            caption="Обзор",
            filename="Обзор SoftUGC.mp4",
        )
        assert res_vid["telegram_message_id"] == 701
        assert wait_timeouts[-1] == pytest.approx(big_timeout)
        vid_kw = send_calls[-1][1]
        assert vid_kw["supports_streaming"] is True
        assert isinstance(vid_kw["attributes"][0], DocumentAttributeFilename)
        assert vid_kw["attributes"][0].file_name == "Обзор SoftUGC.mp4"

        res_doc = await gw.send_media_message(
            "s.session",
            5001,
            str(small_file),
            media_type="document",
            filename="КП SoftUGC.docx",
        )
        assert res_doc["telegram_message_id"] == 701
        doc_kw = send_calls[-1][1]
        assert doc_kw["force_document"] is True
        assert doc_kw["attributes"][0].file_name == "КП SoftUGC.docx"

        # Minimal mock client without **kwargs must still succeed
        current_client[0] = _MinimalClient()
        res_min = await gw.send_media_message(
            "s.session",
            5001,
            str(small_file),
            media_type="document",
            filename="minimal.pdf",
        )
        assert res_min["telegram_message_id"] == 702

    asyncio.run(_run())
