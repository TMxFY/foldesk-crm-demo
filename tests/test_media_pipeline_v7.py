from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from fastapi import HTTPException
import httpx
import pytest

from app.db import (
    AIRTABLE_PIPELINE_STAGES,
    clean_tg_username,
    init_db,
    is_newer_dialog_snapshot_unbacked,
    is_recipient_contacted_outreach,
    sql_norm_tg_username_expr,
)
from app.media_pipeline import (
    GROQ_TRANSCRIPTION_URL,
    OPENAI_TRANSCRIPTION_URL,
    MediaPipelineError,
    _resolve_binary,
    build_range_response,
    compute_audio_waveform,
    probe_media_duration,
    transcode_video_note_mp4,
    transcode_voice_to_ogg_opus,
    transcribe_media_whisper,
)


def _ffmpeg_bin() -> str:
    found = _resolve_binary("ffmpeg")
    assert found, "ffmpeg must be installed to run media pipeline tests"
    return found


def _ffprobe_json(file_bytes: bytes, ext: str) -> dict:
    ffprobe = _resolve_binary("ffprobe")
    assert ffprobe, "ffprobe must be installed to run media pipeline tests"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / f"sample{ext}"
        path.write_bytes(file_bytes)
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
    return json.loads(proc.stdout.decode("utf-8"))


def _make_wav_audio(duration: float = 1.0, *, freq: int = 440, volume: float = 0.6) -> bytes:
    ffmpeg = _ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "tone.wav"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={duration}",
                "-af",
                f"volume={volume}",
                "-ar",
                "24000",
                "-ac",
                "1",
                str(out_path),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        return out_path.read_bytes()


def _make_webm_audio(duration: float = 1.1) -> bytes:
    ffmpeg = _ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "voice.webm"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=520:duration={duration}",
                "-c:a",
                "libopus",
                "-f",
                "webm",
                str(out_path),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        return out_path.read_bytes()


def _make_webm_video(
    *,
    width: int = 640,
    height: int = 360,
    duration: float = 1.0,
    with_audio: bool = True,
) -> bytes:
    ffmpeg = _ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "clip.webm"
        cmd = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={width}x{height}:rate=24:duration={duration}",
        ]
        if with_audio:
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency=440:duration={duration}",
                    "-c:a",
                    "libopus",
                ]
            )
        cmd.extend(["-c:v", "libvpx", "-b:v", "256k", "-f", "webm", str(out_path)])
        subprocess.run(cmd, check=True, capture_output=True, timeout=25)
        return out_path.read_bytes()


def test_transcode_voice_to_ogg_opus_real_webm_and_wav():
    webm_bytes = _make_webm_audio(duration=1.1)
    ogg_from_webm = transcode_voice_to_ogg_opus(webm_bytes, ext_hint=".webm")
    assert ogg_from_webm.startswith(b"OggS")

    info = _ffprobe_json(ogg_from_webm, ".ogg")
    audio_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    assert len(audio_streams) == 1
    assert audio_streams[0]["codec_name"] == "opus"
    assert int(audio_streams[0]["channels"]) == 1
    assert str(audio_streams[0]["sample_rate"]) == "48000"

    # Valid OGG/Opus input passes cleanly and remains valid OGG/Opus
    ogg_pass = transcode_voice_to_ogg_opus(ogg_from_webm, ext_hint=".ogg")
    assert ogg_pass == ogg_from_webm

    # Real WAV also converts to OGG/Opus
    wav_bytes = _make_wav_audio(duration=0.8)
    ogg_from_wav = transcode_voice_to_ogg_opus(wav_bytes, ext_hint=".wav")
    assert ogg_from_wav.startswith(b"OggS")


def test_transcode_voice_rejects_corrupt_and_missing_ffmpeg(monkeypatch):
    with pytest.raises(MediaPipelineError):
        transcode_voice_to_ogg_opus(b"")

    # Truncated fake OggS header must never pass as valid audio
    with pytest.raises(MediaPipelineError):
        transcode_voice_to_ogg_opus(b"OggS\x00\x02not-real-opus-data", ext_hint=".ogg")

    wav_bytes = _make_wav_audio(duration=0.4)
    monkeypatch.setattr("app.media_pipeline._resolve_binary", lambda _name: None)
    with pytest.raises(MediaPipelineError):
        transcode_voice_to_ogg_opus(wav_bytes, ext_hint=".wav")


def test_compute_audio_waveform_real_audio_and_silence():
    ffmpeg = _ffmpeg_bin()
    with tempfile.TemporaryDirectory() as tmpdir:
        mod_wav = Path(tmpdir) / "modulated.wav"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1.2",
                "-af",
                "volume='if(lt(t,0.6),0.1,0.9)':eval=frame",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(mod_wav),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        bars = compute_audio_waveform(mod_wav.read_bytes(), bars=36)

    assert len(bars) == 36
    assert all(isinstance(v, int) and 18 <= v <= 100 for v in bars)
    assert max(bars[18:]) > min(bars[:18])
    assert max(bars) == 100

    # Silence returns flat minimum bars = 18
    silent_wav = _make_wav_audio(duration=0.5, volume=0.0)
    silent_bars = compute_audio_waveform(silent_wav, bars=36)
    assert silent_bars == [18] * 36

    with pytest.raises(MediaPipelineError):
        compute_audio_waveform(b"not-valid-audio-bytes")


def test_transcode_video_note_mp4_384x384_and_probe_duration():
    webm_clip = _make_webm_video(width=640, height=360, duration=1.2, with_audio=True)
    mp4_bytes = transcode_video_note_mp4(webm_clip, ext_hint=".webm")
    assert b"ftyp" in mp4_bytes[:64]

    info = _ffprobe_json(mp4_bytes, ".mp4")
    v_streams = [s for s in info["streams"] if s.get("codec_type") == "video"]
    a_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    assert len(v_streams) == 1
    assert int(v_streams[0]["width"]) == 384
    assert int(v_streams[0]["height"]) == 384
    assert v_streams[0]["codec_name"] == "h264"
    assert len(a_streams) == 1
    assert a_streams[0]["codec_name"] == "aac"

    dur = probe_media_duration(mp4_bytes, ext_hint=".mp4")
    assert dur is not None
    assert 0.8 <= dur <= 1.8

    # Video-only WebM (without audio track) also transcodes cleanly to 384x384 MP4
    video_only = _make_webm_video(width=360, height=640, duration=0.8, with_audio=False)
    mp4_silent = transcode_video_note_mp4(video_only, ext_hint=".webm")
    info_silent = _ffprobe_json(mp4_silent, ".mp4")
    vs_silent = [s for s in info_silent["streams"] if s.get("codec_type") == "video"]
    assert int(vs_silent[0]["width"]) == 384
    assert int(vs_silent[0]["height"]) == 384

    assert probe_media_duration(b"corrupt", ext_hint=".ogg") is None
    with pytest.raises(MediaPipelineError):
        transcode_video_note_mp4(b"corrupt-video-payload")


def test_transcribe_media_whisper_unavailable_and_mocked_http(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    res_unavail = transcribe_media_whisper(b"audio-bytes", filename="voice.ogg")
    assert res_unavail == {"status": "unavailable", "text": None, "engine": None}

    called: list[tuple[str, dict, dict]] = []

    def fake_post(self, url, headers=None, files=None, data=None):
        called.append((url, dict(headers or {}), dict(data or {})))
        if url == GROQ_TRANSCRIPTION_URL:
            return httpx.Response(200, json={"text": "Привет, скиньте кейсы"})
        return httpx.Response(200, json={"text": "fallback"})

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    monkeypatch.setattr(httpx.Client, "post", fake_post)
    res_groq = transcribe_media_whisper(b"ogg-bytes", filename="voice.ogg")
    assert res_groq["status"] == "done"
    assert res_groq["text"] == "Привет, скиньте кейсы"
    assert "whisper-large-v3-turbo" in str(res_groq["engine"])
    assert called[0][0] == GROQ_TRANSCRIPTION_URL
    assert called[0][2]["model"] == "whisper-large-v3-turbo"

    # Fallback to OpenAI when Groq fails
    called.clear()

    def fake_post_fallback(self, url, headers=None, files=None, data=None):
        called.append((url, dict(headers or {}), dict(data or {})))
        if url == GROQ_TRANSCRIPTION_URL:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, json={"text": "OpenAI transcript ok"})

    monkeypatch.setenv("OPENAI_API_KEY", "sk_test_key")
    monkeypatch.setattr(httpx.Client, "post", fake_post_fallback)
    res_oa = transcribe_media_whisper(b"ogg-bytes", filename="voice.ogg")
    assert res_oa["status"] == "done"
    assert res_oa["text"] == "OpenAI transcript ok"
    assert called[0][0] == GROQ_TRANSCRIPTION_URL
    assert called[1][0] == OPENAI_TRANSCRIPTION_URL
    assert called[1][2]["model"] == "whisper-1"


def test_build_range_response_full_partial_and_416(tmp_path):
    media_file = tmp_path / "sample.mp4"
    payload = bytes(range(256)) * 4  # 1024 bytes
    media_file.write_bytes(payload)

    full_resp = build_range_response(
        media_file,
        None,
        media_type="video/mp4",
        csp="sandbox",
    )
    assert full_resp.status_code == 200
    assert full_resp.headers["accept-ranges"] == "bytes"
    assert full_resp.headers["content-length"] == "1024"
    assert full_resp.headers["content-security-policy"] == "sandbox"
    assert full_resp.body == payload

    # Explicit byte slice (e.g. Safari probe bytes=0-1 or mid-file seek)
    part_resp = build_range_response(media_file, "bytes=10-109", media_type="video/mp4")
    assert part_resp.status_code == 206
    assert part_resp.headers["accept-ranges"] == "bytes"
    assert part_resp.headers["content-range"] == "bytes 10-109/1024"
    assert part_resp.headers["content-length"] == "100"
    assert part_resp.body == payload[10:110]

    # Open-ended range
    tail_resp = build_range_response(media_file, "bytes=900-", media_type="video/mp4")
    assert tail_resp.status_code == 206
    assert tail_resp.headers["content-range"] == "bytes 900-1023/1024"
    assert tail_resp.body == payload[900:]

    # Suffix range
    suffix_resp = build_range_response(media_file, "bytes=-64", media_type="video/mp4")
    assert suffix_resp.status_code == 206
    assert suffix_resp.headers["content-range"] == "bytes 960-1023/1024"
    assert suffix_resp.body == payload[-64:]

    # Out-of-bounds / invalid ranges -> 416
    for bad_range in ("bytes=2000-", "bytes=200-100", "bytes=invalid", "items=0-5"):
        err_resp = build_range_response(media_file, bad_range, media_type="video/mp4")
        assert err_resp.status_code == 416
        assert err_resp.headers["content-range"] == "bytes */1024"

    with pytest.raises(HTTPException) as exc_info:
        build_range_response(tmp_path / "missing.mp4", None, media_type="video/mp4")
    assert exc_info.value.status_code == 404


def test_db_v7_migrations_idempotency_and_media_snippets_seed():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    init_db(conn)
    # Second init_db must be completely idempotent
    init_db(conn)

    def _cols(table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    lead_cols = _cols("leads")
    for col in (
        "video_status",
        "videos_sent_at",
        "who_is_summary",
        "snooze_until",
        "snooze_cancel_on_reply",
    ):
        assert col in lead_cols

    msg_cols = _cols("messages")
    for col in (
        "transcript_text",
        "transcript_status",
        "transcript_engine",
        "reactions_json",
        "deleted_at",
        "deleted_by",
        "is_pinned",
    ):
        assert col in msg_cols

    dlg_cols = _cols("dialogs")
    assert "is_pinned_chat" in dlg_cols
    assert "archived" in dlg_cols

    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    for tbl in ("internal_notes", "media_snippets", "notifications", "dialog_presence"):
        assert tbl in tables

    assert _cols("internal_notes") == {
        "id",
        "dialog_id",
        "lead_id",
        "author_user",
        "body",
        "mentions_json",
        "created_at",
    }
    assert _cols("media_snippets") == {
        "id",
        "shortcut",
        "title",
        "body",
        "attachments_json",
        "macro_actions_json",
        "created_at",
    }
    assert _cols("notifications") == {
        "id",
        "user_target",
        "kind",
        "dialog_id",
        "lead_id",
        "title",
        "body",
        "read_at",
        "tg_sent_at",
        "created_at",
    }
    assert _cols("dialog_presence") == {
        "dialog_id",
        "user_name",
        "action",
        "updated_at",
    }

    # Check seeded media_snippets (strictly SoftUGC, 0 CreatorOS, 0 Foldesk, 0 fake leads)
    snippets = conn.execute("SELECT * FROM media_snippets ORDER BY id ASC").fetchall()
    shortcuts = [r["shortcut"] for r in snippets]
    assert shortcuts == ["/videos-macro", "/cases", "/pricing", "/call"]
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 0

    by_shortcut = {r["shortcut"]: dict(r) for r in snippets}
    for row in snippets:
        blob = f"{row['title']} {row['body']} {row['macro_actions_json'] or ''}".lower()
        assert "creatoros" not in blob
        assert "foldesk" not in blob

    assert "gutz156" in by_shortcut["/cases"]["body"]
    assert "kurilozakutilo" in by_shortcut["/cases"]["body"]
    assert "SoftUGC" in by_shortcut["/cases"]["body"]
    macro = json.loads(by_shortcut["/videos-macro"]["macro_actions_json"])
    assert macro["set_video_status"] == "videos_sent"
    assert macro["snooze_hours"] == 24

    # AIRTABLE_PIPELINE_STAGES includes unqualified ("Неквал")
    assert len(AIRTABLE_PIPELINE_STAGES) == 8
    assert [k for k, _, _, _ in AIRTABLE_PIPELINE_STAGES] == [
        "new",
        "talking",
        "call_scheduled",
        "waiting",
        "on_hold",
        "won",
        "lost",
        "unqualified",
    ]

    # Re-running init_db with non-empty media_snippets must not overwrite or duplicate
    conn.execute("DELETE FROM media_snippets WHERE shortcut = '/call'")
    conn.commit()
    init_db(conn)
    after_shortcuts = [
        r["shortcut"]
        for r in conn.execute("SELECT shortcut FROM media_snippets ORDER BY id ASC").fetchall()
    ]
    assert after_shortcuts == ["/videos-macro", "/cases", "/pricing"]

    # Gate M helpers still intact
    assert clean_tg_username("https://t.me/SoftUGC_Test") == "SoftUGC_Test"
    assert "lower" in sql_norm_tg_username_expr("username").lower()
    assert callable(is_recipient_contacted_outreach)
    assert callable(is_newer_dialog_snapshot_unbacked)
    conn.close()
