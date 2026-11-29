from __future__ import annotations

import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Any

from fastapi import HTTPException, Response
import httpx


class MediaPipelineError(RuntimeError):
    """Raised when media transcoding or probing cannot process the input."""


_FALLBACK_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
_RANGE_RE = re.compile(r"^\s*bytes\s*=\s*(\d*)-(\d*)\s*$", re.IGNORECASE)

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OPENAI_TRANSCRIPTION_URL = "https://api.openai.com/openai/v1/audio/transcriptions"


def _resolve_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for directory in _FALLBACK_BIN_DIRS:
        candidate = Path(directory) / name
        if candidate.is_file():
            return str(candidate)
    return None


def _require_binary(name: str) -> str:
    binary = _resolve_binary(name)
    if not binary:
        raise MediaPipelineError(f"{name} binary is unavailable")
    return binary


def _sanitize_ext(ext_hint: str | None, default: str = ".bin") -> str:
    raw = str(ext_hint or "").strip().lower()
    if raw and not raw.startswith("."):
        raw = f".{raw}"
    if _SAFE_EXT_RE.match(raw):
        return raw
    return default


def _run_subprocess(cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaPipelineError(f"Media command timed out after {timeout}s") from exc
    except OSError as exc:
        raise MediaPipelineError(f"Failed to execute media command: {exc}") from exc


def _probe_media_info(file_path: Path) -> dict[str, Any] | None:
    ffprobe_bin = _resolve_binary("ffprobe")
    if not ffprobe_bin:
        return None
    proc = _run_subprocess(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ],
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_valid_ogg_opus(file_path: Path, raw_bytes: bytes, ffmpeg_bin: str) -> bool:
    if len(raw_bytes) <= 28 or raw_bytes[:4] != b"OggS":
        return False
    info = _probe_media_info(file_path)
    if info is not None:
        fmt = info.get("format") or {}
        fmt_name = str(fmt.get("format_name") or "").lower()
        streams = info.get("streams") or []
        has_opus = any(
            isinstance(s, dict)
            and s.get("codec_type") == "audio"
            and str(s.get("codec_name") or "").lower() == "opus"
            for s in streams
        )
        if "ogg" in fmt_name and has_opus:
            decode_check = _run_subprocess(
                [ffmpeg_bin, "-v", "error", "-i", str(file_path), "-f", "null", "-"],
                timeout=15,
            )
            return decode_check.returncode == 0
        return False
    return False


def transcode_voice_to_ogg_opus(raw_bytes: bytes, *, ext_hint: str = ".webm") -> bytes:
    """Convert raw audio bytes to OGG/Opus (48kHz mono 32kbps), preserving valid OGG/Opus."""
    payload = bytes(raw_bytes or b"")
    if not payload:
        raise MediaPipelineError("Empty audio payload")

    ffmpeg_bin = _require_binary("ffmpeg")
    safe_ext = _sanitize_ext(ext_hint, ".webm")

    with tempfile.TemporaryDirectory(prefix="crmtg_voice_") as tmpdir:
        tmp = Path(tmpdir)
        src_path = tmp / f"input{safe_ext}"
        dst_path = tmp / "output.ogg"
        src_path.write_bytes(payload)

        if _is_valid_ogg_opus(src_path, payload, ffmpeg_bin):
            return payload

        proc = _run_subprocess(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src_path),
                "-vn",
                "-c:a",
                "libopus",
                "-ar",
                "48000",
                "-ac",
                "1",
                "-b:a",
                "32k",
                "-f",
                "ogg",
                str(dst_path),
            ],
            timeout=30,
        )
        if proc.returncode != 0 or not dst_path.is_file():
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise MediaPipelineError(f"ffmpeg voice transcode failed: {err or 'unknown error'}")

        out_bytes = dst_path.read_bytes()
        if len(out_bytes) <= 28 or out_bytes[:4] != b"OggS":
            raise MediaPipelineError("ffmpeg produced invalid OGG/Opus output")
        return out_bytes


def compute_audio_waveform(audio_bytes: bytes, bars: int = 36) -> list[int]:
    """Decode audio via ffmpeg to s16le mono 8kHz PCM and return normalized bar amplitudes [18..100]."""
    if bars < 1:
        raise ValueError("bars must be >= 1")
    payload = bytes(audio_bytes or b"")
    if not payload:
        raise MediaPipelineError("Empty audio payload")

    ffmpeg_bin = _require_binary("ffmpeg")

    with tempfile.TemporaryDirectory(prefix="crmtg_wave_") as tmpdir:
        src_path = Path(tmpdir) / "input.bin"
        src_path.write_bytes(payload)
        proc = _run_subprocess(
            [
                ffmpeg_bin,
                "-v",
                "error",
                "-i",
                str(src_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "8000",
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "pipe:1",
            ],
            timeout=20,
        )

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MediaPipelineError(f"ffmpeg waveform decode failed: {err or 'unknown error'}")

    pcm = proc.stdout
    sample_count = len(pcm) // 2
    if sample_count == 0:
        raise MediaPipelineError("Decoded audio contains no PCM samples")

    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * 2])
    rms_values: list[float] = []
    for idx in range(bars):
        start = int(idx * sample_count / bars)
        end = int((idx + 1) * sample_count / bars)
        if end <= start:
            end = min(sample_count, start + 1)
            start = max(0, end - 1)
        chunk = samples[start:end]
        mean_sq = sum(s * s for s in chunk) / len(chunk)
        rms_values.append(math.sqrt(mean_sq))

    max_rms = max(rms_values, default=0.0)
    if max_rms <= 1e-6:
        return [18] * bars

    waveform: list[int] = []
    for rms in rms_values:
        ratio = (rms / max_rms) ** 0.7
        val = int(round(18 + ratio * 82))
        waveform.append(max(18, min(100, val)))
    return waveform


def transcode_video_note_mp4(raw_bytes: bytes, *, ext_hint: str = ".webm") -> bytes:
    """Transcode video to square 384x384 center-cropped H.264/AAC MP4 with +faststart (<=60s)."""
    payload = bytes(raw_bytes or b"")
    if not payload:
        raise MediaPipelineError("Empty video payload")

    ffmpeg_bin = _require_binary("ffmpeg")
    safe_ext = _sanitize_ext(ext_hint, ".webm")

    with tempfile.TemporaryDirectory(prefix="crmtg_vnote_") as tmpdir:
        tmp = Path(tmpdir)
        src_path = tmp / f"input{safe_ext}"
        dst_path = tmp / "output.mp4"
        src_path.write_bytes(payload)

        vf = (
            "crop='min(iw,ih)':'min(iw,ih)':'(iw-min(iw,ih))/2':'(ih-min(iw,ih))/2',"
            "scale=384:384,setsar=1"
        )
        proc = _run_subprocess(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src_path),
                "-t",
                "60",
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-ac",
                "1",
                "-ar",
                "44100",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(dst_path),
            ],
            timeout=60,
        )
        if proc.returncode != 0 or not dst_path.is_file():
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise MediaPipelineError(f"ffmpeg video note transcode failed: {err or 'unknown error'}")

        out_bytes = dst_path.read_bytes()
        if len(out_bytes) < 32 or b"ftyp" not in out_bytes[:64]:
            raise MediaPipelineError("ffmpeg produced invalid MP4 output")
        return out_bytes


def probe_media_duration(file_bytes: bytes, *, ext_hint: str = ".ogg") -> float | None:
    """Return media duration in seconds via ffprobe, or None if unavailable/invalid."""
    payload = bytes(file_bytes or b"")
    if not payload or not _resolve_binary("ffprobe"):
        return None

    safe_ext = _sanitize_ext(ext_hint, ".ogg")
    with tempfile.TemporaryDirectory(prefix="crmtg_probe_") as tmpdir:
        src_path = Path(tmpdir) / f"probe{safe_ext}"
        src_path.write_bytes(payload)
        info = _probe_media_info(src_path)

    if not info:
        return None

    candidates: list[Any] = [(info.get("format") or {}).get("duration")]
    for stream in info.get("streams") or []:
        if isinstance(stream, dict):
            candidates.append(stream.get("duration"))

    for raw_val in candidates:
        if raw_val is None:
            continue
        try:
            dur = float(raw_val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(dur) and dur >= 0.0:
            return round(dur, 3)
    return None


def _guess_audio_mime(filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    ext = Path(filename).suffix.lower()
    if ext == ".ogg":
        return "audio/ogg"
    if ext == ".webm":
        return "audio/webm"
    if ext == ".mp4":
        return "video/mp4"
    return "application/octet-stream"


def transcribe_media_whisper(file_bytes: bytes, *, filename: str = "audio.ogg") -> dict[str, Any]:
    """Transcribe audio/video via Groq Whisper or OpenAI Whisper, returning status without crashing."""
    groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not groq_key and not openai_key:
        return {"status": "unavailable", "text": None, "engine": None}

    payload = bytes(file_bytes or b"")
    if not payload:
        return {"status": "error", "text": None, "engine": None, "error": "empty audio payload"}

    providers: list[tuple[str, str, str, str]] = []
    if groq_key:
        providers.append(
            ("groq:whisper-large-v3-turbo", GROQ_TRANSCRIPTION_URL, groq_key, "whisper-large-v3-turbo")
        )
    if openai_key:
        providers.append(
            ("openai:whisper-1", OPENAI_TRANSCRIPTION_URL, openai_key, "whisper-1")
        )

    safe_name = Path(filename or "audio.ogg").name or "audio.ogg"
    mime_type = _guess_audio_mime(safe_name)
    last_engine: str | None = None
    last_error = "transcription failed"

    with httpx.Client(timeout=30.0) as client:
        for engine, url, api_key, model in providers:
            last_engine = engine
            try:
                resp = client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": (safe_name, payload, mime_type)},
                    data={"model": model},
                )
            except Exception as exc:
                last_error = str(exc)
                continue

            if resp.status_code != 200:
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                continue

            try:
                body = resp.json()
            except ValueError as exc:
                last_error = f"Invalid JSON response: {exc}"
                continue

            text = str(body.get("text") or "").strip()
            return {"status": "done", "text": text, "engine": engine}

    return {"status": "error", "text": None, "engine": last_engine, "error": last_error}


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    if file_size <= 0:
        return None
    spec = range_header.strip()
    if "," in spec:
        spec = spec.split(",", 1)[0].strip()
    match = _RANGE_RE.match(spec)
    if not match:
        return None
    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        return None

    if not start_s:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return (start, end)

    start = int(start_s)
    if start < 0 or start >= file_size:
        return None
    if not end_s:
        return (start, file_size - 1)

    end = min(int(end_s), file_size - 1)
    if end < start:
        return None
    return (start, end)


def build_range_response(
    file_path: Path,
    range_header: str | None,
    *,
    media_type: str,
    csp: str | None = None,
) -> Response:
    """Build an HTTP 200 or 206 Partial Content response supporting byte-range seeking."""
    target = Path(file_path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Медиафайл не найден")

    file_size = target.stat().st_size
    base_headers: dict[str, str] = {"Accept-Ranges": "bytes"}
    if csp:
        base_headers["Content-Security-Policy"] = csp

    if not range_header or not str(range_header).strip():
        data = target.read_bytes()
        base_headers["Content-Length"] = str(len(data))
        return Response(
            content=data,
            status_code=200,
            media_type=media_type,
            headers=base_headers,
        )

    parsed = _parse_byte_range(str(range_header), file_size)
    if parsed is None:
        headers_416 = {
            **base_headers,
            "Content-Range": f"bytes */{file_size}",
        }
        return Response(
            content=b"",
            status_code=416,
            headers=headers_416,
        )

    start, end = parsed
    length = end - start + 1
    with target.open("rb") as fh:
        fh.seek(start)
        chunk = fh.read(length)

    headers_206 = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(len(chunk)),
    }
    return Response(
        content=chunk,
        status_code=206,
        media_type=media_type,
        headers=headers_206,
    )
