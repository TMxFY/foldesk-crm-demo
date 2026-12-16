from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from app.db import INBOX_MEDIA_DIR, connect, init_db, utc_now
from app.digest import forward_urgent_notification_to_bot
from app.inbox import apply_incoming
from app.main import create_app
from tests.fake_gateway import FakeGateway


def _ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if Path(cand).is_file():
            return cand
    pytest.skip("ffmpeg binary not installed")


def _ffprobe_bin() -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe", "/usr/bin/ffprobe"):
        if Path(cand).is_file():
            return cand
    return None


def _make_sample_webm_audio(tmp_path: Path, name: str = "sample_voice.webm") -> bytes:
    ffmpeg = _ffmpeg_bin()
    out_path = tmp_path / name
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.45",
            "-c:a",
            "libopus",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path.read_bytes()


def _make_sample_webm_video(tmp_path: Path, name: str = "sample_round.webm") -> bytes:
    ffmpeg = _ffmpeg_bin()
    out_path = tmp_path / name
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=0.45:size=320x240:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=520:duration=0.45",
            "-c:v",
            "libvpx",
            "-c:a",
            "libopus",
            "-shortest",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path.read_bytes()


def _seed_v7_workspace(conn):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, health, created_at, updated_at
        ) VALUES (1, '+79161234567', 'data/sessions/v7_test_acc.session', 'connected', 900100, 'vlad_mgr', 'Влад', 'active', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO folders (id, account_id, telegram_folder_id, title, sync_enabled, created_at, updated_at)
        VALUES (10, 1, 77, 'VIP Клиенты', 1, ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, amount,
            company, folder_id, lead_source, video_status, created_at, updated_at
        ) VALUES
            (101, 1, 700101, 'alice_brand', 'Alice Brand', 'talking', 7500, 'GlowSkin', 10, 'tg_ad_spy', 'waiting_videos', ?, ?),
            (102, 1, 700102, 'bob_ecom', 'Bob Ecom', 'talking', 1800, 'FitDrop', NULL, 'yc_ph', 'none', ?, ?)
        """,
        (now, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO peer_profiles (
            account_id, peer_id, username, bio, personal_channel,
            is_premium, is_verified, fetched_at, updated_at
        ) VALUES (1, 700101, 'alice_brand', 'CMO @ GlowSkin D2C · https://glowskin.example/ugc', 'https://t.me/glowskin_news', 1, 0, ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            unread_count, last_message_at, last_message_preview, last_from_peer,
            lead_id, created_at, updated_at
        ) VALUES
            (201, 1, 'user', 700101, 'alice_brand', 'Alice Brand', 1, ?, 'Ждём примеры видосов', 1, 101, ?, ?),
            (202, 1, 'user', 700102, 'bob_ecom', 'Bob Ecom', 0, ?, 'Ок, посмотрим', 0, 102, ?, ?)
        """,
        (now, now, now, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES
            (301, 201, 8001, 'out', 'Привет! Собрали кейсы SoftUGC https://softugc.com/cases', '2026-11-28T10:00:00', ?, ?),
            (302, 201, 8002, 'in', 'Супер, ждём примеры роликов и инсту https://instagram.com/glowskin', '2026-11-28T10:05:00', ?, ?),
            (303, 201, 8003, 'out', 'Готовим подборку на 15 UGC', '2026-11-28T10:10:00', ?, ?)
        """,
        (now, now, now, now, now, now),
    )
    conn.commit()


@pytest.fixture()
def v7_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DISABLE_BOT_ALERTS", "1")
    monkeypatch.setenv("DISABLE_TG_WATCHES", "1")
    media_dir = tmp_path / "inbox_media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.inbox.INBOX_MEDIA_DIR", media_dir)
    monkeypatch.setattr("app.main.INBOX_MEDIA_DIR", media_dir)

    conn = connect(tmp_path / "v7_api.db")
    init_db(conn)
    _seed_v7_workspace(conn)

    gw = FakeGateway(
        dialogs=[
            {
                "telegram_user_id": 700101,
                "name": "Alice Brand",
                "username": "alice_brand",
                "last_message_preview": "Ждём примеры видосов",
            },
            {
                "telegram_user_id": 700102,
                "name": "Bob Ecom",
                "username": "bob_ecom",
                "last_message_preview": "Ок, посмотрим",
            },
        ],
        history={
            700101: [
                {
                    "telegram_message_id": 8001,
                    "direction": "out",
                    "text": "Привет! Собрали кейсы SoftUGC",
                    "sent_at": "2026-11-28T10:00:00",
                },
                {
                    "telegram_message_id": 8002,
                    "direction": "in",
                    "text": "Супер, ждём примеры роликов",
                    "sent_at": "2026-11-28T10:05:00",
                },
                {
                    "telegram_message_id": 8003,
                    "direction": "out",
                    "text": "Готовим подборку на 15 UGC",
                    "sent_at": "2026-11-28T10:10:00",
                },
            ],
            700102: [],
        },
    )

    app = create_app(conn=conn, gateway=gw)
    with TestClient(app) as client:
        yield client, conn, gw, media_dir
    conn.close()


def test_multipart_voice_and_video_note_upload_with_range_206(v7_client, tmp_path):
    client, conn, gw, media_dir = v7_client

    # 1. Multipart voice upload -> OGG/Opus + waveform + duration + Range 206
    webm_audio = _make_sample_webm_audio(tmp_path)
    r_voice = client.post(
        "/api/dialogs/201/media",
        files={"file": ("record.webm", webm_audio, "audio/webm")},
        data={
            "media_type": "voice",
            "caption": "Голосовое с разбором",
            "schedule_date": "when_online",
        },
    )
    assert r_voice.status_code == 200, r_voice.text
    voice_msg = r_voice.json()
    assert voice_msg["media_type"] == "voice"
    assert voice_msg["media_url"].startswith("/media/inbox/")
    assert voice_msg["media_url"].endswith(".ogg")
    assert voice_msg["media_duration"] >= 1
    assert voice_msg["scheduled_at"] == "when_online"
    assert isinstance(voice_msg["media_meta"], dict)
    wf = voice_msg["media_meta"].get("waveform")
    assert isinstance(wf, list) and len(wf) == 36
    assert all(18 <= v <= 100 for v in wf)

    stored_ogg = media_dir / Path(voice_msg["media_url"]).name
    ogg_bytes = stored_ogg.read_bytes()
    assert ogg_bytes[:4] == b"OggS"

    # Range 206 on /media/inbox/{filename}
    r_range_file = client.get(voice_msg["media_url"], headers={"Range": "bytes=0-63"})
    assert r_range_file.status_code == 206
    assert r_range_file.headers.get("accept-ranges") == "bytes"
    assert r_range_file.headers.get("content-range", "").startswith("bytes 0-63/")
    assert r_range_file.content == ogg_bytes[:64]

    # Range 206 on /api/dialogs/{id}/messages/{tg_mid}/media
    tg_mid = voice_msg["telegram_message_id"]
    r_range_msg = client.get(
        f"/api/dialogs/201/messages/{tg_mid}/media",
        headers={"Range": "bytes=10-49"},
    )
    assert r_range_msg.status_code == 206
    assert r_range_msg.headers.get("accept-ranges") == "bytes"
    assert r_range_msg.content == ogg_bytes[10:50]

    # 2. Multipart video_note upload via /media/upload alias -> square 384x384 H.264/AAC MP4
    webm_video = _make_sample_webm_video(tmp_path)
    r_vnote = client.post(
        "/api/dialogs/201/media/upload",
        files={"file": ("round.webm", webm_video, "video/webm")},
        data={"media_type": "video_note"},
    )
    assert r_vnote.status_code == 200, r_vnote.text
    vnote_msg = r_vnote.json()
    assert vnote_msg["media_type"] == "video_note"
    assert vnote_msg["media_url"].endswith(".mp4")
    mp4_file = media_dir / Path(vnote_msg["media_url"]).name
    mp4_bytes = mp4_file.read_bytes()
    assert b"ftyp" in mp4_bytes[:64]

    ffprobe = _ffprobe_bin()
    if ffprobe:
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,codec_name",
                "-print_format",
                "json",
                str(mp4_file),
            ],
            capture_output=True,
            check=True,
        )
        stream = json.loads(probe.stdout.decode("utf-8"))["streams"][0]
        assert stream["width"] == 384
        assert stream["height"] == 384
        assert stream["codec_name"] == "h264"


def test_messages_pagination_search_schedule_and_tg_interactions(v7_client, monkeypatch):
    client, conn, gw, media_dir = v7_client

    # 1. Scheduled message send
    r_sched = client.post(
        "/api/dialogs/201/messages",
        json={"text": "Отложенный фоллоу-ап", "schedule_date": "2026-12-01T14:00:00Z"},
    )
    assert r_sched.status_code == 200, r_sched.text
    sched_msg = r_sched.json()
    assert sched_msg["text"] == "Отложенный фоллоу-ап"
    assert sched_msg["schedule_date"] is not None
    assert gw.sent[-1]["schedule_date"] == "2026-12-01T14:00:00"

    # 2. Pagination upward with before_id
    r_page1 = client.get("/api/dialogs/201/messages?limit=2")
    assert r_page1.status_code == 200
    page1 = r_page1.json()
    assert len(page1) == 2
    oldest_id = page1[0]["id"]
    r_page2 = client.get(f"/api/dialogs/201/messages?before_id={oldest_id}&limit=2")
    assert r_page2.status_code == 200
    page2 = r_page2.json()
    assert len(page2) == 2
    assert all(m["id"] < oldest_id for m in page2)

    # 3. Reaction toggle on & off
    r_react_on = client.post("/api/dialogs/201/messages/8002/reaction", json={"emoji": "🔥"})
    assert r_react_on.status_code == 200
    assert r_react_on.json()["reactions"] == [{"emoji": "🔥", "count": 1, "me": True}]
    assert gw.reactions[-1]["emoji"] == "🔥"

    r_react_off = client.post("/api/dialogs/201/messages/8002/reactions", json={"emoji": "🔥"})
    assert r_react_off.status_code == 200
    assert r_react_off.json()["reactions"] == []
    assert gw.reactions[-1]["emoji"] is None

    # 4. Forward message to dialog 202
    r_fwd = client.post("/api/dialogs/201/messages/8002/forward", json={"target_dialog_id": 202})
    assert r_fwd.status_code == 200, r_fwd.text
    fwd_msg = r_fwd.json()
    assert fwd_msg["dialog_id"] == 202
    assert "Супер" in fwd_msg["text"]
    assert fwd_msg["forwarded_from"] == "Alice Brand"
    assert len(gw.forwarded) == 1

    # 5. Pin & unpin message
    r_pin = client.post("/api/dialogs/201/messages/8002/pin", json={"unpin": False})
    assert r_pin.status_code == 200
    assert r_pin.json()["is_pinned"] is True
    assert gw.pinned[-1]["is_pinned"] is True

    r_unpin = client.post("/api/dialogs/201/messages/8002/pin", json={"unpin": True})
    assert r_unpin.status_code == 200
    assert r_unpin.json()["is_pinned"] is False

    # 6. Transcribe voice message & search by transcript_text
    voice_path = media_dir / "dlg201_voice_stt.ogg"
    voice_path.write_bytes(b"OggS-test-stt-payload")
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text,
            media_url, media_type, media_filename, sent_at, created_at, updated_at
        ) VALUES (399, 201, 8099, 'in', '', '/media/inbox/dlg201_voice_stt.ogg', 'voice', 'voice.ogg', '2026-11-28T10:15:00', ?, ?)
        """,
        (utc_now(), utc_now()),
    )
    conn.commit()
    monkeypatch.setattr(
        "app.inbox.transcribe_media_whisper",
        lambda data, filename="audio.ogg": {
            "status": "done",
            "text": "Нужен пакет на тридцать уникроликов для тиктока",
            "engine": "groq:whisper-large-v3-turbo",
        },
    )
    r_stt = client.post("/api/dialogs/201/messages/8099/transcribe")
    assert r_stt.status_code == 200, r_stt.text
    stt_body = r_stt.json()
    assert stt_body["status"] == "done"
    assert "тридцать уникроликов" in stt_body["transcript_text"]

    r_search = client.get("/api/dialogs/201/messages?q=уникроликов")
    assert r_search.status_code == 200
    found_msgs = r_search.json()
    assert len(found_msgs) == 1
    assert found_msgs[0]["telegram_message_id"] == 8099

    # 7. Soft delete with revoke=1
    r_del = client.delete("/api/dialogs/201/messages/8003?revoke=1")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert gw.deleted[-1]["msg_id"] == 8003
    assert gw.deleted[-1]["revoke"] is True
    del_row = conn.execute("SELECT deleted_at, deleted_by FROM messages WHERE telegram_message_id = 8003").fetchone()
    assert del_row["deleted_at"] is not None
    assert del_row["deleted_by"]


def test_notes_notifications_macro_snooze_queues_presence_and_enrich(v7_client, monkeypatch):
    client, conn, gw, _ = v7_client

    # 1. Internal notes -> creates @mention notification + TG bot mirror respects Gate C
    r_note = client.post(
        "/api/dialogs/201/notes",
        json={"body": "@vlad_teammate посмотри этого кита GlowSkin"},
    )
    assert r_note.status_code == 200, r_note.text
    note = r_note.json()
    assert "vlad_teammate" in note["mentions"]

    r_notes_list = client.get("/api/dialogs/201/notes")
    assert r_notes_list.status_code == 200
    assert len(r_notes_list.json()) == 1

    r_notifs = client.get("/api/notifications?unread_only=1")
    assert r_notifs.status_code == 200
    notifs = r_notifs.json()
    assert any(n["kind"] == "mention" and n["dialog_id"] == 201 for n in notifs)
    mention_notif = next(n for n in notifs if n["kind"] == "mention")

    # Test forward_urgent_notification_to_bot directly with fake opener & Gate C bot filter
    sent_bot_calls: list[dict] = []

    class _FakeResp:
        status = 200
        def read(self):
            return json.dumps({"ok": True, "result": {"message_id": 555}}).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def _fake_opener(req, timeout=15):
        sent_bot_calls.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.delenv("DISABLE_BOT_ALERTS", raising=False)
    monkeypatch.setenv("BOT_TOKEN", "123456:fake-token")
    monkeypatch.setenv("BOT_CHAT_ID", "999888777")
    fwd_res = forward_urgent_notification_to_bot(conn, mention_notif["id"], opener=_fake_opener)
    assert fwd_res["ok"] is True
    assert "https://crm.softugc.com/?dialog_id=201#inbox" in sent_bot_calls[0]["text"]

    # Gate C: bot dialog must NEVER be mirrored
    conn.execute(
        """
        INSERT INTO dialogs (id, account_id, peer_type, peer_id, username, title, is_bot, created_at, updated_at)
        VALUES (299, 1, 'user', 799999, 'some_helper_bot', 'Helper Bot', 1, ?, ?)
        """,
        (utc_now(), utc_now()),
    )
    conn.commit()
    bot_skip = forward_urgent_notification_to_bot(
        conn, dialog_id=299, kind="urgent_reply", title="Bot", opener=_fake_opener
    )
    assert bot_skip["ok"] is False
    assert bot_skip["skipped"].startswith("ineligible:")

    # 2. Mark notifications read (single + all)
    r_read_one = client.post(f"/api/notifications/{mention_notif['id']}/read")
    assert r_read_one.status_code == 200
    r_unread_after = client.get("/api/notifications?unread_only=1")
    assert not any(n["id"] == mention_notif["id"] for n in r_unread_after.json())

    # 3. Video macro -> sets video_status='videos_sent' + snooze_until, cancelled on incoming reply
    r_macro = client.post("/api/leads/101/macro/videos", json={"snooze_hours": 24})
    assert r_macro.status_code == 200, r_macro.text
    assert r_macro.json()["video_status"] == "videos_sent"
    assert r_macro.json()["snooze_until"] is not None

    # Incoming reply auto-cancels snooze & creates urgent_reply notification
    apply_incoming(
        conn,
        1,
        {
            "peer_type": "user",
            "telegram_user_id": 700101,
            "username": "alice_brand",
            "name": "Alice Brand",
            "telegram_message_id": 8500,
            "direction": "in",
            "text": "Посмотрели видео, хотим обсудить!",
            "sent_at": utc_now(),
        },
    )
    lead_101 = conn.execute("SELECT snooze_until, video_status FROM leads WHERE id = 101").fetchone()
    assert lead_101["snooze_until"] is None
    assert lead_101["video_status"] == "videos_sent"
    r_notifs2 = client.get("/api/notifications?unread_only=1")
    assert any(n["kind"] == "urgent_reply" and n["dialog_id"] == 201 for n in r_notifs2.json())

    r_read_all = client.post("/api/notifications/read", json={})
    assert r_read_all.status_code == 200
    assert client.get("/api/notifications?unread_only=1").json() == []

    # 4. Vlad queues & folder_id in /api/inbox and /api/inbox/unified
    # Seed a 25h-silent videos_sent lead on dialog 202
    old_sent_at = (datetime.now(timezone.utc) - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute(
        "UPDATE leads SET video_status = 'videos_sent', videos_sent_at = ?, snooze_until = NULL WHERE id = 102",
        (old_sent_at,),
    )
    conn.execute("UPDATE dialogs SET last_from_peer = 0 WHERE id = 202")
    conn.commit()

    r_whales = client.get("/api/inbox?crm_only=1&with_counts=1&queue=whales")
    assert r_whales.status_code == 200
    whales_payload = r_whales.json()
    assert [d["id"] for d in whales_payload["dialogs"]] == [201]
    assert whales_payload["queue_counts"]["whales"] == 1
    assert whales_payload["queue_counts"]["videos_silent_24h"] == 1

    r_silent = client.get("/api/inbox/unified?crm_only=1&queue=videos_silent_24h")
    assert r_silent.status_code == 200
    assert [d["id"] for d in r_silent.json()["dialogs"]] == [202]

    r_folder = client.get("/api/inbox?crm_only=1&with_counts=1&folder_id=10")
    assert r_folder.status_code == 200
    assert [d["id"] for d in r_folder.json()["dialogs"]] == [201]

    # 5. Folders + Media Snippets + Typing + Presence + Chat State + Enrich
    assert len(client.get("/api/folders").json()) == 1
    assert len(client.get("/api/media-snippets").json()) >= 4

    r_typ = client.post("/api/dialogs/201/typing", json={"action": "record_audio"})
    assert r_typ.status_code == 200
    assert gw.typing_actions[-1]["action"] == "record_audio"

    r_pres = client.post("/api/dialogs/201/presence", json={"action": "typing", "user_name": "Влад"})
    assert r_pres.status_code == 200
    assert r_pres.json()["users"][0]["user_name"] == "Влад"

    r_cs = client.post("/api/dialogs/201/chat-state", json={"pinned": True, "muted": True, "archived": False})
    assert r_cs.status_code == 200
    assert r_cs.json()["is_pinned_chat"] == 1
    assert r_cs.json()["muted"] == 1

    r_enrich = client.post("/api/leads/101/enrich")
    assert r_enrich.status_code == 200, r_enrich.text
    enriched = r_enrich.json()
    assert enriched["is_premium"] is True
    assert enriched["instagram"] == "https://instagram.com/glowskin"
    assert "glowskin.example" in (enriched["website"] or "")
    assert enriched["who_is_summary"] is not None


def test_list_messages_works_on_readonly_sqlite_connection(tmp_path: Path):
    import sqlite3
    from app.inbox import list_messages

    db_file = tmp_path / "ro_audit.db"
    rw_conn = connect(db_file)
    init_db(rw_conn)
    now = utc_now()
    rw_conn.execute(
        "INSERT INTO accounts (id, phone, session_path, status, created_at, updated_at) VALUES (1, '+10000000001', 's1.session', 'connected', ?, ?)",
        (now, now),
    )
    rw_conn.execute(
        "INSERT INTO dialogs (id, account_id, peer_id, peer_type, title, username, unread_count, created_at, updated_at) VALUES (1, 1, 1001, 'user', 'RO Lead', 'rolead', 0, ?, ?)",
        (now, now),
    )
    rw_conn.execute(
        "INSERT INTO messages (id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at) VALUES (1, 1, 11, 'in', 'hello ro', ?, ?, ?)",
        (now, now, now),
    )
    rw_conn.commit()
    rw_conn.close()

    ro_conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    ro_conn.row_factory = sqlite3.Row
    try:
        rows = list_messages(ro_conn, 1, limit=10)
        assert len(rows) == 1
        assert rows[0]["text"] == "hello ro"
    finally:
        ro_conn.close()


def test_read_outbox_message_is_read_and_inbox_last_message_is_read(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (304, 201, 8004, 'out', 'Ещё одно исходящее после ответа', '2026-11-28T10:15:00', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        "UPDATE dialogs SET read_outbox_max_id = 8003, last_from_peer = 0 WHERE id = 201"
    )
    conn.commit()

    r_msgs = client.get("/api/dialogs/201/messages?fast=1")
    assert r_msgs.status_code == 200, r_msgs.text
    by_tg_id = {m["telegram_message_id"]: m for m in r_msgs.json()}
    assert by_tg_id[8001]["is_read"] is True
    assert by_tg_id[8001]["read_at"] is None
    assert by_tg_id[8002]["is_read"] is True
    assert by_tg_id[8003]["is_read"] is True
    assert by_tg_id[8003]["read_at"] is None
    assert by_tg_id[8004]["is_read"] is False
    assert by_tg_id[8004]["read_at"] is None

    r_inbox = client.get("/api/inbox?crm_only=1")
    assert r_inbox.status_code == 200, r_inbox.text
    dlg_201 = next(d for d in r_inbox.json() if d["id"] == 201)
    assert dlg_201["read_outbox_max_id"] == 8003
    assert dlg_201["last_message_is_read"] is False

    conn.execute("UPDATE dialogs SET read_outbox_max_id = 8004 WHERE id = 201")
    conn.commit()

    r_inbox2 = client.get("/api/inbox?crm_only=1")
    assert r_inbox2.status_code == 200
    dlg_201_after = next(d for d in r_inbox2.json() if d["id"] == 201)
    assert dlg_201_after["read_outbox_max_id"] == 8004
    assert dlg_201_after["last_message_is_read"] is True

    r_msgs2 = client.get("/api/dialogs/201/messages?fast=1")
    assert r_msgs2.status_code == 200
    by_tg_id2 = {m["telegram_message_id"]: m for m in r_msgs2.json()}
    assert by_tg_id2[8004]["is_read"] is True
    assert by_tg_id2[8004]["read_at"] is None


def test_dialog_messages_fast_returns_cached_without_awaiting_gateway(v7_client):
    import asyncio
    import time

    client, _, gw, _ = v7_client
    fetch_calls = 0

    async def _slow_fetch(session_path: str, peer_id: int, limit: int = 50):
        nonlocal fetch_calls
        fetch_calls += 1
        await asyncio.sleep(0.25)
        return []

    gw.fetch_messages = _slow_fetch

    t0 = time.monotonic()
    resp = client.get("/api/dialogs/201/messages?fast=1")
    elapsed = time.monotonic() - t0
    assert resp.status_code == 200, resp.text
    data = resp.json()
    cached_tg_ids = [
        m["telegram_message_id"] for m in data if m.get("telegram_message_id") is not None
    ]
    assert cached_tg_ids == [8001, 8002, 8003]
    assert elapsed < 0.2

    # Second fast call inside 60s cooldown must not start another background fetch
    resp2 = client.get("/api/dialogs/201/messages?fast=1")
    assert resp2.status_code == 200
    assert [
        m["telegram_message_id"]
        for m in resp2.json()
        if m.get("telegram_message_id") is not None
    ] == [8001, 8002, 8003]
    time.sleep(0.3)
    assert fetch_calls <= 1


def test_campaigns_include_recipients_flag(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()
    r_camp = client.post(
        "/api/campaigns",
        json={
            "name": "Perf Flag Campaign",
            "account_id": 1,
            "daily_limit": 25,
            "steps": [{"step_order": 1, "delay_hours": 0, "template_text": "Привет!"}],
        },
    )
    assert r_camp.status_code == 200, r_camp.text
    cid = r_camp.json()["id"]

    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, last_sent_at, created_at, updated_at
        ) VALUES
            (?, 101, 700101, 'alice_brand', 'Alice Brand', 'pending', 0, NULL, ?, ?),
            (?, 102, 700102, 'bob_ecom', 'Bob Ecom', 'replied', 1, ?, ?, ?),
            (?, NULL, 700103, 'carol_ugc', 'Carol UGC', 'in_progress', 1, ?, ?, ?)
        """,
        (cid, now, now, cid, now, now, now, cid, now, now, now),
    )
    conn.commit()

    r_fast = client.get("/api/campaigns?include_recipients=0")
    assert r_fast.status_code == 200, r_fast.text
    camp_fast = next(c for c in r_fast.json() if c["id"] == cid)
    assert camp_fast["recipients"] == []
    assert camp_fast["total_recipients"] == 3
    assert camp_fast["pending_count"] == 1
    assert camp_fast["replied_count"] == 1
    assert camp_fast["sent_today"] == 2

    r_full = client.get("/api/campaigns")
    assert r_full.status_code == 200, r_full.text
    camp_full = next(c for c in r_full.json() if c["id"] == cid)
    assert len(camp_full["recipients"]) == 3


def test_cloud_persistence_skips_presence_typing_and_enforces_vps_cooldown(
    v7_client, monkeypatch
):
    import asyncio
    import time
    from types import SimpleNamespace
    from app.cloud_persistence import schedule_cloud_backup

    client, _, _, _ = v7_client
    backup_calls: list[object] = []
    monkeypatch.setattr(
        "app.cloud_persistence.schedule_cloud_backup",
        lambda app, delay_seconds=1.5: backup_calls.append(app),
    )

    seq_before = int(getattr(client.app.state, "_db_write_seq", 0))
    assert client.post("/api/dialogs/201/typing", json={"action": "typing"}).status_code == 200
    assert (
        client.post(
            "/api/dialogs/201/presence",
            json={"action": "viewing", "user_name": "Влад"},
        ).status_code
        == 200
    )
    assert backup_calls == []
    assert int(getattr(client.app.state, "_db_write_seq", 0)) == seq_before

    assert (
        client.post("/api/dialogs/201/chat-state", json={"pinned": True}).status_code
        == 200
    )
    assert len(backup_calls) == 1
    assert int(getattr(client.app.state, "_db_write_seq", 0)) == seq_before + 1

    # Verify real schedule_cloud_backup enforces 300s VPS cooldown
    monkeypatch.delenv("CLOUD_BACKUP_MIN_INTERVAL_SEC", raising=False)
    monkeypatch.setattr("app.cloud_persistence.is_ephemeral_runtime", lambda: False)
    monkeypatch.setattr("app.cloud_persistence.is_vps_runtime", lambda: True)
    monkeypatch.setattr(
        "app.main.should_enable_live_tg_runtime", lambda *_args, **_kwargs: True
    )
    monkeypatch.setattr(
        "app.cloud_persistence.check_tg_runtime_lease_owned", lambda *_: False
    )

    recorded_waits: list[float] = []
    orig_sleep = asyncio.sleep

    async def _fake_sleep(sec):
        recorded_waits.append(float(sec))
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    async def _run_cooldown_check():
        fake_app = SimpleNamespace(
            state=SimpleNamespace(
                tg_lease_ready=True,
                conn=None,
                gateway=None,
                cloud_backup_task=None,
                _last_cloud_backup_mono=time.monotonic(),
            )
        )
        schedule_cloud_backup(fake_app, delay_seconds=1.5)
        assert fake_app.state.cloud_backup_task is not None
        await fake_app.state.cloud_backup_task

    asyncio.run(_run_cooldown_check())
    assert len(recorded_waits) == 1
    assert recorded_waits[0] >= 295.0


def test_index_html_uses_dynamic_asset_version_cache_buster(v7_client, tmp_path, monkeypatch):
    import re
    from app.main import _compute_static_asset_version

    client, _, _, _ = v7_client
    expected_v = _compute_static_asset_version()
    assert re.fullmatch(r"[0-9a-f]{10}", expected_v), f"Unexpected asset_v: {expected_v!r}"

    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "20261122acc2" not in html
    assert "20261124waveb" not in html
    assert f'/static/app.css?v={expected_v}' in html
    assert f'/static/inbox-v2/inbox-v2.css?v={expected_v}' in html
    assert f'/static/app.js?v={expected_v}' in html
    assert f'/static/inbox-v2/inbox-v2.js?v={expected_v}' in html

    # Fallback to "v7" when static files do not exist
    monkeypatch.setattr("app.main.BASE", tmp_path / "missing_app_base")
    assert _compute_static_asset_version() == "v7"


def test_leads_and_profile_canonical_read_status(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()

    # Lead 101 (seeded): dialog 201 has last_from_peer=1 -> replied
    conn.execute("UPDATE dialogs SET read_outbox_max_id = 8003 WHERE id = 201")

    # Lead 102 (seeded): dialog 202 has last_from_peer=0 -> add outgoing msg 8101 & read_outbox_max_id=8101 -> read
    conn.execute("UPDATE dialogs SET read_outbox_max_id = 8101 WHERE id = 202")
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (310, 202, 8101, 'out', 'Привет Bob, кейсы SoftUGC', '2026-11-28T11:00:00', ?, ?)
        """,
        (now, now),
    )

    # Lead 103: outgoing msg 8202, read_outbox_max_id=8200 -> unread
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, created_at, updated_at
        ) VALUES (103, 1, 700103, 'charlie_unread', 'Charlie Unread', 'talking', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            unread_count, last_message_at, last_message_preview, last_from_peer,
            read_outbox_max_id, lead_id, created_at, updated_at
        ) VALUES (203, 1, 'user', 700103, 'charlie_unread', 'Charlie Unread', 0, ?, 'Отправили оффер', 0, 8200, 103, ?, ?)
        """,
        (now, now, now),
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (311, 203, 8202, 'out', 'Отправили оффер SoftUGC', '2026-11-28T11:05:00', ?, ?)
        """,
        (now, now),
    )

    # Lead 104: no dialog, no campaign -> not_sent
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, created_at, updated_at
        ) VALUES (104, 1, 700104, 'dana_new', 'Dana New', 'new', ?, ?)
        """,
        (now, now),
    )

    # Lead 105: outreach recipient with real read_at and step 1, no dialog -> read (read_at preserved)
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, created_at, updated_at
        ) VALUES (105, 1, 700105, 'evan_read_at', 'Evan ReadAt', 'talking', ?, ?)
        """,
        (now, now),
    )
    r_camp = client.post(
        "/api/campaigns",
        json={
            "name": "Read Status Camp",
            "account_id": 1,
            "daily_limit": 20,
            "steps": [{"step_order": 1, "delay_hours": 0, "template_text": "Привет!"}],
        },
    )
    assert r_camp.status_code == 200, r_camp.text
    cid = r_camp.json()["id"]
    real_read_at = "2026-11-29T12:00:00"
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, last_sent_at, read_at, created_at, updated_at
        ) VALUES (?, 105, 700105, 'evan_read_at', 'Evan ReadAt', 'in_progress', 1, ?, ?, ?, ?)
        """,
        (cid, now, real_read_at, now, now),
    )
    conn.commit()

    expected = {
        101: ("replied", True, 8003, None),
        102: ("read", True, 8101, None),
        103: ("unread", False, 8200, None),
        104: ("not_sent", None, 0, None),
        105: ("read", True, 0, real_read_at),
    }

    r_list = client.get("/api/leads")
    assert r_list.status_code == 200, r_list.text
    leads_by_id = {int(item["id"]): item for item in r_list.json()}
    for lid, (exp_status, exp_is_read, exp_outbox, exp_read_at) in expected.items():
        row = leads_by_id[lid]
        assert row["read_status"] == exp_status, (lid, row)
        assert row["last_message_is_read"] is exp_is_read, (lid, row)
        assert row["read_outbox_max_id"] == exp_outbox, (lid, row)
        assert row["read_at"] == exp_read_at, (lid, row)

        r_prof = client.get(f"/api/leads/{lid}/profile")
        assert r_prof.status_code == 200, r_prof.text
        prof_lead = r_prof.json()["lead"]
        assert prof_lead["read_status"] == exp_status, (lid, prof_lead)
        assert prof_lead["last_message_is_read"] is exp_is_read, (lid, prof_lead)
        assert prof_lead["read_outbox_max_id"] == exp_outbox, (lid, prof_lead)
        assert prof_lead["read_at"] == exp_read_at, (lid, prof_lead)


def test_campaign_recipients_is_read_from_outbox_and_read_at(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()

    # Dialog 202 (lead 102): read via read_outbox_max_id >= max outgoing tg_id (without read_at)
    conn.execute("UPDATE dialogs SET read_outbox_max_id = 8305, last_from_peer = 0 WHERE id = 202")
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (320, 202, 8301, 'out', 'Шаг 1 SoftUGC', '2026-11-28T12:00:00', ?, ?)
        """,
        (now, now),
    )

    # Dialog 204 (peer 700204): unread (max_out_tg_id=8402 > read_outbox_max_id=8400)
    conn.execute(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            unread_count, last_message_at, last_message_preview, last_from_peer,
            read_outbox_max_id, lead_id, created_at, updated_at
        ) VALUES (204, 1, 'user', 700204, 'frank_unread', 'Frank Unread', 0, ?, 'Шаг 1', 0, 8400, NULL, ?, ?)
        """,
        (now, now, now),
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES (321, 204, 8402, 'out', 'Шаг 1 SoftUGC', '2026-11-28T12:01:00', ?, ?)
        """,
        (now, now),
    )

    r_camp = client.post(
        "/api/campaigns",
        json={
            "name": "Recipient IsRead Check",
            "account_id": 1,
            "daily_limit": 25,
            "steps": [{"step_order": 1, "delay_hours": 0, "template_text": "Привет!"}],
        },
    )
    assert r_camp.status_code == 200, r_camp.text
    cid = r_camp.json()["id"]
    real_read_at = "2026-11-29T09:30:00"
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, last_sent_at, read_at, created_at, updated_at
        ) VALUES
            (?, 102, 700102, 'bob_ecom', 'Bob Ecom', 'in_progress', 1, ?, NULL, ?, ?),
            (?, NULL, 700204, 'frank_unread', 'Frank Unread', 'in_progress', 1, ?, NULL, ?, ?),
            (?, NULL, 700205, 'gina_read_at', 'Gina ReadAt', 'in_progress', 1, ?, ?, ?, ?),
            (?, NULL, 700206, 'hank_replied', 'Hank Replied', 'replied', 1, ?, NULL, ?, ?)
        """,
        (
            cid, now, now, now,
            cid, now, now, now,
            cid, now, real_read_at, now, now,
            cid, now, now, now,
        ),
    )
    conn.commit()

    r_get = client.get(f"/api/campaigns/{cid}")
    assert r_get.status_code == 200, r_get.text
    recs_by_uname = {r["username"]: r for r in r_get.json()["recipients"]}

    assert recs_by_uname["bob_ecom"]["is_read"] is True
    assert recs_by_uname["bob_ecom"]["read_at"] is None
    assert recs_by_uname["frank_unread"]["is_read"] is False
    assert recs_by_uname["frank_unread"]["read_at"] is None
    assert recs_by_uname["gina_read_at"]["is_read"] is True
    assert recs_by_uname["gina_read_at"]["read_at"] == real_read_at
    assert recs_by_uname["hank_replied"]["is_read"] is True
    assert recs_by_uname["hank_replied"]["read_at"] is None


def test_get_thread_refreshes_live_read_outbox_max_id(v7_client):
    import asyncio
    from types import SimpleNamespace
    from app.inbox import get_thread
    from app.telegram_gateway import TelethonGateway

    _, conn, gw, _ = v7_client
    conn.execute(
        "UPDATE dialogs SET read_outbox_max_id = 0, last_from_peer = 0 WHERE id = 201"
    )
    conn.commit()

    calls: list[tuple[str, object]] = []

    async def _fake_fetch_outbox(session_path: str, peer_id):
        calls.append((session_path, peer_id))
        return 8003

    gw.fetch_peer_read_outbox_max_id = _fake_fetch_outbox

    msgs = asyncio.run(get_thread(conn, 201, gw, limit=50))
    assert calls == [("data/sessions/v7_test_acc.session", 700101)]

    dlg_row = conn.execute(
        "SELECT read_outbox_max_id FROM dialogs WHERE id = 201"
    ).fetchone()
    assert int(dlg_row["read_outbox_max_id"]) == 8003

    by_tg_id = {m["telegram_message_id"]: m for m in msgs if m.get("telegram_message_id")}
    assert by_tg_id[8003]["is_read"] is True
    assert by_tg_id[8003]["read_at"] is None

    # Error in fetch_peer_read_outbox_max_id must never break message fetch
    async def _failing_fetch_outbox(session_path: str, peer_id):
        raise RuntimeError("transient rpc error")

    gw.fetch_peer_read_outbox_max_id = _failing_fetch_outbox
    msgs_after_err = asyncio.run(get_thread(conn, 201, gw, limit=50))
    assert any(m.get("telegram_message_id") == 8003 for m in msgs_after_err)

    # Verify TelethonGateway.fetch_peer_read_outbox_max_id calls GetPeerDialogsRequest cleanly
    tg_gw = TelethonGateway()
    seen_reqs: list[object] = []

    class _FakeTelethonClient:
        def is_connected(self):
            return True

        async def get_input_entity(self, target):
            return SimpleNamespace(user_id=int(target))

        async def __call__(self, req):
            seen_reqs.append(req)
            return SimpleNamespace(dialogs=[SimpleNamespace(read_outbox_max_id=9123)])

    async def _fake_open(session_path: str):
        return _FakeTelethonClient(), False

    tg_gw._open = _fake_open  # type: ignore[method-assign]
    outbox_val = asyncio.run(
        tg_gw.fetch_peer_read_outbox_max_id("data/sessions/test.session", 700101)
    )
    assert outbox_val == 9123
    assert len(seen_reqs) == 1
    assert type(seen_reqs[0]).__name__ == "GetPeerDialogsRequest"


def test_client_full_profile_recent_messages_is_read_and_no_fake_read_at(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()

    # Dialog 202 (lead 102): older out 8501 (read via outbox), newer out 8502 (unread),
    # and verify no fabricated read_at on any recent_messages entry.
    conn.execute(
        "UPDATE dialogs SET read_outbox_max_id = 8501, last_from_peer = 0 WHERE id = 202"
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES
            (340, 202, 8501, 'out', 'Шаг 1 SoftUGC', '2026-11-28T10:00:00', ?, ?),
            (341, 202, 8502, 'out', 'Шаг 2 SoftUGC', '2026-11-28T11:00:00', ?, ?)
        """,
        (now, now, now, now),
    )

    # Dialog 201 (lead 101): read_outbox_max_id=0, earlier out 8001 has later in 8002 -> is_read=True;
    # incoming 8002 -> is_read=False; out 8003 after in 8002 with outbox=0 and no newer snapshot -> is_read=False.
    conn.execute(
        """
        UPDATE dialogs
        SET read_outbox_max_id = 0,
            last_from_peer = 0,
            last_message_at = '2026-11-28T10:10:00',
            last_message_preview = 'Готовим подборку на 15 UGC'
        WHERE id = 201
        """
    )
    conn.commit()

    r_prof_102 = client.get("/api/leads/102/profile")
    assert r_prof_102.status_code == 200, r_prof_102.text
    msgs_102 = {
        int(m["telegram_message_id"]): m
        for m in r_prof_102.json()["recent_messages"]
        if m.get("telegram_message_id")
    }
    assert msgs_102[8501]["is_read"] is True
    assert msgs_102[8501].get("read_at") is None
    assert msgs_102[8502]["is_read"] is False
    assert msgs_102[8502].get("read_at") is None

    r_prof_101 = client.get("/api/leads/101/profile")
    assert r_prof_101.status_code == 200, r_prof_101.text
    msgs_101 = {
        int(m["telegram_message_id"]): m
        for m in r_prof_101.json()["recent_messages"]
        if m.get("telegram_message_id")
    }
    assert msgs_101[8001]["is_read"] is True
    assert msgs_101[8001].get("read_at") is None
    assert msgs_101[8002]["is_read"] is False
    assert msgs_101[8003]["is_read"] is False
    assert msgs_101[8003].get("read_at") is None


def test_enrich_lead_step2_unread_and_zero_max_out_strict_read_status(v7_client):
    client, conn, _, _ = v7_client
    now = utc_now()

    r_camp = client.post(
        "/api/campaigns",
        json={
            "name": "Step2 Strict Read Camp",
            "account_id": 1,
            "daily_limit": 20,
            "steps": [
                {"step_order": 1, "delay_hours": 0, "template_text": "Шаг 1 SoftUGC"},
                {"step_order": 2, "delay_hours": 24, "template_text": "Шаг 2 SoftUGC"},
            ],
        },
    )
    assert r_camp.status_code == 200, r_camp.text
    cid = r_camp.json()["id"]

    # Case A: Step 1 had rec_read_at and read_outbox_max_id=8601, but Step 2 sent tg_id=8605 (> 8601) -> MUST be unread
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, created_at, updated_at
        ) VALUES (111, 1, 700111, 'step2_unread', 'Step2 Unread', 'talking', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            unread_count, last_message_at, last_message_preview, last_from_peer,
            read_outbox_max_id, lead_id, created_at, updated_at
        ) VALUES (211, 1, 'user', 700111, 'step2_unread', 'Step2 Unread', 0, ?, 'Шаг 2', 0, 8601, 111, ?, ?)
        """,
        (now, now, now),
    )
    conn.execute(
        """
        INSERT INTO messages (
            id, dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
        ) VALUES
            (350, 211, 8601, 'out', 'Шаг 1 SoftUGC', '2026-11-28T10:00:00', ?, ?),
            (351, 211, 8605, 'out', 'Шаг 2 SoftUGC', '2026-11-29T10:00:00', ?, ?)
        """,
        (now, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO campaign_recipients (
            campaign_id, lead_id, telegram_user_id, username, name,
            status, current_step, last_sent_at, read_at, created_at, updated_at
        ) VALUES (?, 111, 700111, 'step2_unread', 'Step2 Unread', 'in_progress', 2, ?, '2026-11-28T12:00:00', ?, ?)
        """,
        (cid, now, now, now),
    )

    # Case B: max_out_tg_id == 0 (no outgoing message rows), read_outbox_max_id > 0, rec_read_at is None -> MUST NOT be "read"
    conn.execute(
        """
        INSERT INTO leads (
            id, account_id, telegram_user_id, username, name, status, created_at, updated_at
        ) VALUES (112, 1, 700112, 'no_out_msg', 'No Out Msg', 'talking', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        """
        INSERT INTO dialogs (
            id, account_id, peer_type, peer_id, username, title,
            unread_count, last_message_at, last_message_preview, last_from_peer,
            read_outbox_max_id, lead_id, created_at, updated_at
        ) VALUES (212, 1, 'user', 700112, 'no_out_msg', 'No Out Msg', 0, ?, 'Превью без сообщений', 0, 9999, 112, ?, ?)
        """,
        (now, now, now),
    )
    conn.commit()

    # Check cached path (/api/leads) AND uncached path (/api/leads/{id}/profile) for exact parity
    leads_by_id = {int(item["id"]): item for item in client.get("/api/leads").json()}

    assert leads_by_id[111]["read_status"] == "unread"
    assert leads_by_id[111]["last_message_is_read"] is False
    prof_111 = client.get("/api/leads/111/profile").json()["lead"]
    assert prof_111["read_status"] == "unread"
    assert prof_111["last_message_is_read"] is False

    assert leads_by_id[112]["read_status"] == "unread"
    assert leads_by_id[112]["last_message_is_read"] is False
    prof_112 = client.get("/api/leads/112/profile").json()["lead"]
    assert prof_112["read_status"] == "unread"
    assert prof_112["last_message_is_read"] is False


def test_get_thread_minimal_db_without_campaign_recipients_does_not_crash(tmp_path: Path):
    import asyncio
    import sqlite3
    from app.funnel_analytics import apply_read_outbox_update
    from app.inbox import get_thread

    conn = connect(tmp_path / "no_campaign_recipients.db")
    init_db(conn)
    now = utc_now()
    conn.execute(
        "INSERT INTO accounts (id, phone, session_path, status, created_at, updated_at) VALUES (1, '+10000000001', 'data/sessions/minimal.session', 'connected', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO dialogs (id, account_id, peer_type, peer_id, username, title, created_at, updated_at) VALUES (1, 1, 'user', 555001, 'min_peer', 'Minimal Peer', ?, ?)",
        (now, now),
    )
    conn.execute("DROP TABLE campaign_recipients")
    conn.commit()

    class _MinimalGateway:
        async def fetch_messages(self, session_path: str, peer_id, limit: int):
            return [
                {
                    "telegram_message_id": 42,
                    "direction": "out",
                    "text": "Привет SoftUGC",
                    "sent_at": "2026-11-29T10:00:00",
                }
            ]

        async def fetch_peer_read_outbox_max_id(self, session_path: str, peer_id):
            return 42

    try:
        msgs = asyncio.run(get_thread(conn, 1, _MinimalGateway(), limit=20))
        assert len(msgs) == 1
        assert msgs[0]["telegram_message_id"] == 42
        # Confirm direct apply_read_outbox_update indeed raises OperationalError
        # once outgoing message 42 is cached and campaign_recipients is missing.
        with pytest.raises(sqlite3.OperationalError):
            apply_read_outbox_update(conn, 1, 555001, 42)
    finally:
        conn.close()


def test_fetch_peer_read_outbox_max_id_invalid_peer_owned_close_and_lock_timeout():
    import asyncio
    from types import SimpleNamespace
    from app.telegram_gateway import TelethonGateway

    tg_gw = TelethonGateway()
    assert (
        asyncio.run(
            tg_gw.fetch_peer_read_outbox_max_id("data/sessions/test.session", "--123")
        )
        is None
    )

    # Verify owned=True calls _close AFTER releasing _session_lock (no deadlock)
    closed_paths: list[str] = []

    class _FakeClient:
        def is_connected(self):
            return True

        async def get_input_entity(self, target):
            return SimpleNamespace(user_id=int(target))

        async def __call__(self, req):
            return SimpleNamespace(dialogs=[SimpleNamespace(read_outbox_max_id=777)])

    async def _fake_open_owned(session_path: str):
        return _FakeClient(), True

    orig_close = tg_gw._close

    async def _spy_close(session_path: str):
        closed_paths.append(session_path)
        await orig_close(session_path)

    tg_gw._open = _fake_open_owned  # type: ignore[method-assign]
    tg_gw._close = _spy_close  # type: ignore[method-assign]

    async def _run_owned_and_timeout():
        res = await asyncio.wait_for(
            tg_gw.fetch_peer_read_outbox_max_id("data/sessions/owned.session", 700101),
            timeout=2.0,
        )
        assert res == 777
        assert closed_paths == ["data/sessions/owned.session"]

        # Verify waiting on a held _session_lock respects timeout_s cleanly
        tg_gw._rpc_timeout = 0.05
        lock = tg_gw._session_lock("data/sessions/locked.session")
        async with lock:
            timed_out = await asyncio.wait_for(
                tg_gw.fetch_peer_read_outbox_max_id("data/sessions/locked.session", 700101),
                timeout=1.0,
            )
            assert timed_out is None

    asyncio.run(_run_owned_and_timeout())


def test_login_html_uses_dynamic_asset_version_cache_buster(v7_client):
    import re
    from app.main import _compute_static_asset_version

    client, _, _, _ = v7_client
    expected_v = _compute_static_asset_version()
    assert re.fullmatch(r"[0-9a-f]{10}", expected_v), f"Unexpected asset_v: {expected_v!r}"

    resp = client.get("/login")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "20261124waveb" not in html
    assert "20261122acc2" not in html
    assert f'/static/app.css?v={expected_v}' in html


def test_multipart_document_upload_preserves_docx_cyrillic_filename_and_rfc2231(v7_client):
    from app.main import _parse_multipart_payload

    client, _, gw, media_dir = v7_client
    docx_bytes = b"PK\x03\x04fake-docx-payload"
    r_doc = client.post(
        "/api/dialogs/201/media/upload",
        files={
            "file": (
                "Презентация SoftUGC.docx",
                docx_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        data={"media_type": "document", "caption": "КП по формату"},
    )
    assert r_doc.status_code == 200, r_doc.text
    doc_msg = r_doc.json()
    assert doc_msg["media_type"] == "document"
    assert doc_msg["media_url"].endswith(".docx")
    assert doc_msg["media_filename"] == "Презентация SoftUGC.docx"
    assert (media_dir / Path(doc_msg["media_url"]).name).read_bytes() == docx_bytes
    assert gw.sent[-1]["filename"] == "Презентация SoftUGC.docx"

    # Direct fallback parser handles both raw UTF-8 and RFC 2231 filename*
    boundary = "----TestBoundary77"
    body_utf8 = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="media_type"\r\n\r\ndocument\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="Презентация SoftUGC.docx"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
        "DOCX\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    fields_u, files_u = _parse_multipart_payload(f"multipart/form-data; boundary={boundary}", body_utf8)
    assert fields_u["media_type"] == "document"
    assert files_u["file"][0] == "Презентация SoftUGC.docx"
    assert files_u["file"][2] == b"DOCX"

    body_2231 = (
        f"--{boundary}\r\n"
        "Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''%D0%9F%D1%80%D0%B5%D0%B7%D0%B5%D0%BD%D1%82%D0%B0%D1%86%D0%B8%D1%8F%20SoftUGC.docx\r\n"
        "Content-Type: application/octet-stream\r\n\r\n"
        "DOCX2231\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    _fields_r, files_r = _parse_multipart_payload(f"multipart/form-data; boundary={boundary}", body_2231)
    assert files_r["file"][0] == "Презентация SoftUGC.docx"
    assert files_r["file"][2] == b"DOCX2231"
