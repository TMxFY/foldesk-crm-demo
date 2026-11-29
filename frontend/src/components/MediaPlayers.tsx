import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  CheckCheck,
  Download,
  FileText,
  Pause,
  Play,
  Sparkles,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import type { MessageItem } from "../types";
import { formatVoiceDuration } from "../utils/format";
import type { LightboxPhoto } from "./PhotoLightbox";

export interface ExtendedMediaMeta {
  duration?: number;
  waveform?: number[];
  filename?: string;
  file_name?: string;
  mime_type?: string;
  width?: number;
  height?: number;
  album_id?: string;
  size_bytes?: number;
  pages?: number;
  album_urls?: string[];
  photos?: Array<{ src: string; caption?: string }>;
  [key: string]: unknown;
}

export interface ExtendedMessageItem extends MessageItem {
  transcript_text?: string | null;
  transcript_status?: string | null;
  transcript_engine?: string | null;
  reactions?: Array<{ emoji: string; count: number; me: boolean; actors?: string[] }> | null;
  deleted_at?: string | null;
  deleted_by?: string | null;
  is_pinned?: boolean | number | null;
  forwarded_from?: string | null;
  media_meta?: ExtendedMediaMeta | null;
}

export function resolveMessageMediaUrl(dialogId: number, message: ExtendedMessageItem): string {
  const msgId = message.telegram_message_id || message.id || 0;
  if (message.media_url) return message.media_url;
  if (dialogId && msgId) return `/api/dialogs/${dialogId}/messages/${msgId}/media`;
  return "";
}

export function normalizeWaveform36(raw?: number[] | null, seed = 1): number[] {
  const bars = 36;
  if (Array.isArray(raw) && raw.length > 0) {
    return Array.from({ length: bars }, (_, idx) => {
      const srcIdx = Math.min(raw.length - 1, Math.floor((idx / bars) * raw.length));
      const v = Number(raw[srcIdx]);
      return Number.isFinite(v) ? Math.max(18, Math.min(100, Math.round(v))) : 36;
    });
  }
  const s = Math.abs(Number(seed) || 1);
  return Array.from({ length: bars }, (_, i) => {
    const wave = Math.sin((i + 1) * 0.55 + (s % 7)) * 22 + Math.cos((i + 2) * 0.31) * 14 + 52;
    return Math.max(20, Math.min(92, Math.round(wave)));
  });
}

function formatFileSize(bytes?: number | null): string {
  const n = Number(bytes || 0);
  if (!n || n <= 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function pauseAllOtherMedia(except: HTMLMediaElement | null): void {
  document.querySelectorAll("audio, video").forEach((el) => {
    if (el !== except) {
      try {
        (el as HTMLMediaElement).pause();
      } catch {
        /* ignore */
      }
    }
  });
}

export function WhisperTranscriptBlock({
  message,
  inline = false,
  inlineSuffix,
  onTranscribe,
}: {
  message: ExtendedMessageItem;
  inline?: boolean;
  inlineSuffix?: React.ReactNode;
  onTranscribe?: (msgId: number) => Promise<void> | void;
}) {
  const [busy, setBusy] = useState(false);
  const msgId = Number(message.telegram_message_id || message.id || 0);
  const transcript = String(message.transcript_text || "").trim();
  const status = String(message.transcript_status || "").trim().toLowerCase();
  const engine = String(message.transcript_engine || "").trim();

  const handleTrigger = async (ev: React.MouseEvent) => {
    ev.stopPropagation();
    if (!onTranscribe || !msgId || busy) return;
    setBusy(true);
    try {
      await onTranscribe(msgId);
    } finally {
      setBusy(false);
    }
  };

  if (transcript) {
    return (
      <div className={inline ? "vnote-transcript-inline" : "whisper-box"}>
        <span className="whisper-head">
          {engine ? `Whisper · ${engine}` : "Whisper · auto"}
        </span>
        <span>{transcript}</span>
        {inlineSuffix ? <span className="vnote-inline-meta">{inlineSuffix}</span> : null}
      </div>
    );
  }

  if (status === "pending" || status === "processing" || busy) {
    return (
      <div className={inline ? "vnote-transcript-inline" : "whisper-box"}>
        <span className="whisper-head">Whisper · auto</span>
        <span className="whisper-status-muted">Расшифровываем...</span>
        {inlineSuffix ? <span className="vnote-inline-meta">{inlineSuffix}</span> : null}
      </div>
    );
  }

  if (onTranscribe && msgId > 0) {
    return (
      <div className={`${inline ? "vnote-transcript-inline" : "whisper-box"} whisper-trigger-only`}>
        <button
          type="button"
          className="whisper-retry-btn"
          onClick={handleTrigger}
        >
          <Sparkles size={11} aria-hidden="true" />
          Расшифровать
        </button>
        {inlineSuffix ? <span className="vnote-inline-meta">{inlineSuffix}</span> : null}
      </div>
    );
  }

  if (inline && inlineSuffix) {
    return <div className="vnote-meta-inline-only">{inlineSuffix}</div>;
  }

  return null;
}

export function VoiceMessagePlayer({
  dialogId,
  message,
  onTranscribe,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
  onTranscribe?: (msgId: number) => Promise<void> | void;
}) {
  const msgId = Number(message.telegram_message_id || message.id || 0);
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  const durationSec = Math.max(
    1,
    Number(message.media_duration || message.media_meta?.duration || 8) || 8,
  );
  const waveform = useMemo(
    () => normalizeWaveform36(message.media_meta?.waveform, msgId),
    [message.media_meta?.waveform, msgId],
  );

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [srcUrl, setSrcUrl] = useState<string>(mediaUrl);
  const [fallbackTried, setFallbackTried] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [rateIdx, setRateIdx] = useState(0);
  const [progressRatio, setProgressRatio] = useState(0);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [mediaDuration, setMediaDuration] = useState(durationSec);
  const [audioErr, setAudioErr] = useState(false);

  const rates = [1, 1.5, 2];

  useEffect(() => {
    setSrcUrl(mediaUrl);
    setFallbackTried(false);
    setAudioErr(false);
    setPlaying(false);
    setProgressRatio(0);
    setElapsedSec(0);
    setMediaDuration(durationSec);
  }, [durationSec, mediaUrl]);

  const handleTogglePlay = async (ev: React.MouseEvent) => {
    ev.stopPropagation();
    const audioEl = audioRef.current;
    if (!audioEl || !srcUrl) return;

    if (playing) {
      audioEl.pause();
      setPlaying(false);
      return;
    }

    pauseAllOtherMedia(audioEl);
    audioEl.volume = 1;
    audioEl.muted = false;
    audioEl.playbackRate = rates[rateIdx] || 1;
    try {
      await audioEl.play();
      setPlaying(true);
      setAudioErr(false);
    } catch {
      if (!fallbackTried && mediaUrl) {
        const playableUrl = `${mediaUrl}${mediaUrl.includes("?") ? "&" : "?"}playable=1`;
        setFallbackTried(true);
        setSrcUrl(playableUrl);
      } else {
        setPlaying(false);
        setAudioErr(true);
      }
    }
  };

  const handleSeek = (ev: React.MouseEvent<HTMLDivElement>) => {
    ev.stopPropagation();
    const audioEl = audioRef.current;
    if (!audioEl) return;
    const rect = ev.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    const ratio = Math.max(0, Math.min(0.995, (ev.clientX - rect.left) / rect.width));
    const dur = Number.isFinite(audioEl.duration) && audioEl.duration > 0 ? audioEl.duration : mediaDuration;
    if (dur > 0) {
      audioEl.currentTime = ratio * dur;
      setProgressRatio(ratio);
      setElapsedSec(ratio * dur);
    }
  };

  const handleCycleRate = (ev: React.MouseEvent) => {
    ev.stopPropagation();
    const next = (rateIdx + 1) % rates.length;
    setRateIdx(next);
    if (audioRef.current) {
      audioRef.current.playbackRate = rates[next];
    }
  };

  const activeBars = Math.ceil(progressRatio * waveform.length);
  const displayDur =
    progressRatio > 0
      ? `${formatVoiceDuration(elapsedSec)} / ${formatVoiceDuration(mediaDuration)}`
      : formatVoiceDuration(mediaDuration);

  return (
    <div className="voice-wrap">
      <div
        className={`voice-player voice-box${playing ? " is-playing" : ""}`}
        data-media-type={message.media_type || "voice"}
      >
        <button
          type="button"
          className="voice-play-btn"
          aria-label={playing ? "Пауза" : "Воспроизвести голосовое сообщение"}
          onClick={handleTogglePlay}
        >
          {playing ? <Pause size={14} fill="currentColor" aria-hidden="true" /> : <Play size={14} fill="currentColor" style={{ marginLeft: "2px" }} aria-hidden="true" />}
        </button>

        <div className="voice-mid">
          <div
            className="waveform-bars"
            role="slider"
            aria-label="Перемотка голосового сообщения"
            aria-valuemin={0}
            aria-valuemax={Math.round(mediaDuration)}
            aria-valuenow={Math.round(elapsedSec)}
            tabIndex={0}
            onClick={handleSeek}
          >
            {waveform.map((h, i) => (
              <span
                key={i}
                className={`wf-bar${i < activeBars && progressRatio > 0 ? " played is-active" : ""}`}
                style={{ height: `${Math.max(18, Math.min(100, Number(h) || 36))}%` }}
              />
            ))}
          </div>

          <div className="voice-sub">
            <span className="voice-time-txt voice-duration">
              {audioErr ? "Файл недоступен" : displayDur}
            </span>
            <button
              type="button"
              className="speed-btn voice-rate-btn"
              title="Скорость воспроизведения"
              onClick={handleCycleRate}
            >
              {`${rates[rateIdx]}x`}
            </button>
          </div>
        </div>

        {srcUrl ? (
          <audio
            ref={audioRef}
            preload="metadata"
            src={srcUrl}
            hidden
            onLoadedMetadata={() => {
              const el = audioRef.current;
              if (el && Number.isFinite(el.duration) && el.duration > 0) {
                setMediaDuration(el.duration);
              }
            }}
            onTimeUpdate={() => {
              const el = audioRef.current;
              if (!el || !Number.isFinite(el.duration) || el.duration <= 0) return;
              setMediaDuration(el.duration);
              setElapsedSec(el.currentTime);
              setProgressRatio(Math.min(1, el.currentTime / el.duration));
            }}
            onEnded={() => {
              setPlaying(false);
              setProgressRatio(0);
              setElapsedSec(0);
            }}
            onPause={() => setPlaying(false)}
            onPlay={() => setPlaying(true)}
            onError={() => {
              if (!fallbackTried && mediaUrl) {
                const playableUrl = `${mediaUrl}${mediaUrl.includes("?") ? "&" : "?"}playable=1`;
                setFallbackTried(true);
                setSrcUrl(playableUrl);
              } else {
                setPlaying(false);
                setAudioErr(true);
              }
            }}
          />
        ) : null}
      </div>

      <WhisperTranscriptBlock message={message} onTranscribe={onTranscribe} />
    </div>
  );
}

export function VideoNotePlayer({
  dialogId,
  message,
  timeLabel,
  isOut,
  onTranscribe,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
  timeLabel: string;
  isOut: boolean;
  onTranscribe?: (msgId: number) => Promise<void> | void;
}) {
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  const initialDur = Math.max(
    1,
    Number(message.media_duration || message.media_meta?.duration || 15) || 15,
  );
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [rateIdx, setRateIdx] = useState(0);
  const [progressRatio, setProgressRatio] = useState(0);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [durationSec, setDurationSec] = useState(initialDur);

  const rates = [1, 1.5, 2];
  const radius = 107;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - progressRatio);

  const togglePlay = async (ev: React.MouseEvent) => {
    ev.stopPropagation();
    const vid = videoRef.current;
    if (!vid || !mediaUrl) return;
    if (playing) {
      vid.pause();
      setPlaying(false);
      return;
    }
    pauseAllOtherMedia(vid);
    vid.playbackRate = rates[rateIdx] || 1;
    vid.muted = muted;
    try {
      await vid.play();
      setPlaying(true);
    } catch {
      setPlaying(false);
    }
  };

  const toggleMute = (ev: React.MouseEvent) => {
    ev.stopPropagation();
    const next = !muted;
    setMuted(next);
    if (videoRef.current) videoRef.current.muted = next;
  };

  const cycleRate = (ev: React.MouseEvent) => {
    ev.stopPropagation();
    const next = (rateIdx + 1) % rates.length;
    setRateIdx(next);
    if (videoRef.current) videoRef.current.playbackRate = rates[next];
  };

  const displayDur =
    playing || elapsedSec > 0 ? formatVoiceDuration(elapsedSec) : formatVoiceDuration(durationSec);

  return (
    <div className="vnote-wrap" data-media-type="video_note">
      <div
        className={`vnote-circle-box${playing ? " playing" : ""}`}
        onClick={togglePlay}
        role="button"
        tabIndex={0}
        aria-label={playing ? "Пауза видеокружка" : "Воспроизвести видеокружок"}
        onKeyDown={(ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            togglePlay(ev as unknown as React.MouseEvent);
          }
        }}
      >
        {mediaUrl ? (
          <video
            ref={videoRef}
            src={mediaUrl}
            playsInline
            muted={muted}
            preload="metadata"
            className="circle-photo"
            onLoadedMetadata={() => {
              const el = videoRef.current;
              if (el && Number.isFinite(el.duration) && el.duration > 0) {
                setDurationSec(el.duration);
              }
            }}
            onTimeUpdate={() => {
              const el = videoRef.current;
              if (!el || !Number.isFinite(el.duration) || el.duration <= 0) return;
              setDurationSec(el.duration);
              setElapsedSec(el.currentTime);
              setProgressRatio(Math.min(1, el.currentTime / el.duration));
            }}
            onEnded={() => {
              setPlaying(false);
              setProgressRatio(0);
              setElapsedSec(0);
            }}
            onPause={() => setPlaying(false)}
            onPlay={() => setPlaying(true)}
          />
        ) : (
          <div className="vnote-empty-circle">Нет видео</div>
        )}

        <svg className="vnote-ring-svg" viewBox="0 0 220 220" aria-hidden="true">
          <circle
            cx="110"
            cy="110"
            r={radius}
            fill="none"
            stroke="rgba(255,255,255,0.16)"
            strokeWidth="2.5"
          />
          <circle
            className="vnote-ring-progress"
            cx="110"
            cy="110"
            r={radius}
            fill="none"
            stroke="#1E7CF5"
            strokeWidth="2.5"
            strokeDasharray={circumference.toFixed(1)}
            strokeDashoffset={dashOffset.toFixed(1)}
            strokeLinecap="round"
          />
        </svg>

        <div className="vnote-overlay-play" aria-hidden="true">
          {playing ? (
            <Pause size={18} fill="currentColor" />
          ) : (
            <Play size={18} fill="currentColor" style={{ marginLeft: "2px" }} />
          )}
        </div>

        <div className="vnote-badge-bottom" onClick={(ev) => ev.stopPropagation()}>
          <span className="vnote-time-txt">{displayDur}</span>
          <span style={{ opacity: 0.45 }}>·</span>
          <button
            type="button"
            className="vnote-rate-btn"
            title="Скорость"
            onClick={cycleRate}
          >
            {`${rates[rateIdx]}x`}
          </button>
          <button
            type="button"
            className="vnote-mute-btn"
            title={muted ? "Включить звук" : "Выключить звук"}
            aria-label={muted ? "Включить звук" : "Выключить звук"}
            onClick={toggleMute}
          >
            {muted ? <VolumeX size={11} aria-hidden="true" /> : <Volume2 size={11} aria-hidden="true" />}
          </button>
        </div>
      </div>

      <WhisperTranscriptBlock
        message={message}
        inline
        inlineSuffix={
          timeLabel || isOut ? (
            <>
              {timeLabel ? <span>{timeLabel}</span> : null}
              {isOut ? (
                (() => {
                  const isRead = Boolean(message.is_read || message.read_at);
                  return (
                    <span
                      className={`msg-read-check${isRead ? " is-read" : ""}`}
                      title={
                        message.read_at
                          ? `Прочитано: ${message.read_at}`
                          : isRead
                            ? "Прочитано"
                            : "Отправлено (не прочитано)"
                      }
                    >
                      {isRead ? (
                        <CheckCheck size={14} strokeWidth={2.2} aria-hidden="true" />
                      ) : (
                        <Check size={13} strokeWidth={2} aria-hidden="true" />
                      )}
                    </span>
                  );
                })()
              ) : null}
            </>
          ) : undefined
        }
        onTranscribe={onTranscribe}
      />
    </div>
  );
}

export function PhotoAlbumGrid({
  dialogId,
  message,
  onOpenLightbox,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
  onOpenLightbox: (photos: LightboxPhoto[], startIndex: number) => void;
}) {
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  const photos: LightboxPhoto[] = useMemo(() => {
    if (Array.isArray(message.media_meta?.photos) && message.media_meta.photos.length > 0) {
      return message.media_meta.photos.map((p) => ({
        src: p.src,
        caption: p.caption || message.text || undefined,
      }));
    }
    if (Array.isArray(message.media_meta?.album_urls) && message.media_meta.album_urls.length > 0) {
      return message.media_meta.album_urls.map((src) => ({
        src,
        caption: message.text || undefined,
      }));
    }
    return mediaUrl ? [{ src: mediaUrl, caption: message.text || undefined }] : [];
  }, [mediaUrl, message.media_meta?.album_urls, message.media_meta?.photos, message.text]);

  if (!photos.length) return null;

  if (photos.length === 1) {
    return (
      <button
        type="button"
        className="msg-inline-photo-link msg-photo-trigger"
        aria-label="Открыть фото крупно"
        onClick={(ev) => {
          ev.stopPropagation();
          onOpenLightbox(photos, 0);
        }}
      >
        <img src={photos[0].src} alt="" loading="lazy" className="msg-inline-photo" />
      </button>
    );
  }

  return (
    <div className="album-grid" data-media-type="album">
      {photos.slice(0, 6).map((photo, idx) => (
        <button
          key={`${photo.src}-${idx}`}
          type="button"
          className="album-item"
          aria-label={`Открыть фото ${idx + 1} из ${photos.length}`}
          onClick={(ev) => {
            ev.stopPropagation();
            onOpenLightbox(photos, idx);
          }}
        >
          <img src={photo.src} alt="" loading="lazy" />
        </button>
      ))}
    </div>
  );
}

export function InlineVideoPlayer({
  dialogId,
  message,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
}) {
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  if (!mediaUrl) return null;
  return (
    <div className="inline-video-wrap" data-media-type="video">
      <video
        src={mediaUrl}
        controls
        playsInline
        preload="metadata"
        className="inline-video-el"
        onPlay={(ev) => pauseAllOtherMedia(ev.currentTarget)}
      />
    </div>
  );
}

export function StickerOrGifMedia({
  dialogId,
  message,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
}) {
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  const mType = String(message.media_type || "").toLowerCase();
  const mime = String(message.media_mime || message.media_meta?.mime_type || "").toLowerCase();
  const fname = String(message.media_filename || message.media_meta?.filename || "").toLowerCase();
  const isVideoLoop =
    mime.includes("webm") ||
    mime.includes("mp4") ||
    fname.endsWith(".webm") ||
    fname.endsWith(".mp4");

  if (!mediaUrl) return null;

  return (
    <div
      className={mType === "sticker" ? "sticker-media-wrap" : "gif-media-wrap"}
      data-media-type={mType}
    >
      {isVideoLoop ? (
        <video
          src={mediaUrl}
          autoPlay
          loop
          muted
          playsInline
          className={mType === "sticker" ? "sticker-media-el" : "gif-media-el"}
        />
      ) : (
        <img
          src={mediaUrl}
          alt={mType === "sticker" ? "Стикер" : "GIF"}
          loading="lazy"
          className={mType === "sticker" ? "sticker-media-el" : "gif-media-el"}
        />
      )}
      {mType === "gif" || mType === "animation" ? (
        <span className="gif-corner-tag">GIF</span>
      ) : null}
    </div>
  );
}

export function DocumentAttachmentCard({
  dialogId,
  message,
  onOpenPdfPreview,
}: {
  dialogId: number;
  message: ExtendedMessageItem;
  onOpenPdfPreview: (payload: { url: string; title: string; meta: string }) => void;
}) {
  const mediaUrl = resolveMessageMediaUrl(dialogId, message);
  const fileName =
    message.media_filename ||
    message.media_meta?.filename ||
    message.media_meta?.file_name ||
    "Документ";
  const mime = String(message.media_mime || message.media_meta?.mime_type || "").toLowerCase();
  const isPdf = mime.includes("pdf") || fileName.toLowerCase().endsWith(".pdf");
  const sizeStr = formatFileSize(message.media_meta?.size_bytes);
  const pagesStr = message.media_meta?.pages ? `${message.media_meta.pages} стр.` : "";
  const metaParts = [sizeStr, pagesStr, !sizeStr && !pagesStr ? mime || "Файл Telegram" : ""]
    .filter(Boolean)
    .join(" · ");

  return (
    <div
      className="doc-card media-attachment-card"
      data-media-type={message.media_type || "document"}
      role="button"
      tabIndex={0}
      onClick={(ev) => {
        ev.stopPropagation();
        if (!mediaUrl) return;
        if (isPdf) {
          onOpenPdfPreview({ url: mediaUrl, title: fileName, meta: metaParts });
        } else {
          window.open(mediaUrl, "_blank", "noopener,noreferrer");
        }
      }}
      onKeyDown={(ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          (ev.currentTarget as HTMLDivElement).click();
        }
      }}
    >
      <div className="doc-icon">
        <FileText size={18} aria-hidden="true" />
      </div>
      <div className="doc-info">
        <div className="doc-name">{fileName}</div>
        <div className="doc-meta">{metaParts}</div>
      </div>
      {mediaUrl ? (
        <a
          href={mediaUrl}
          download={fileName}
          target="_blank"
          rel="noreferrer noopener"
          className="doc-dl-icon"
          title="Скачать файл"
          aria-label={`Скачать ${fileName}`}
          onClick={(ev) => ev.stopPropagation()}
        >
          <Download size={14} aria-hidden="true" />
        </a>
      ) : null}
    </div>
  );
}

export function PdfPreviewModal({
  open,
  url,
  title,
  meta,
  onClose,
}: {
  open: boolean;
  url: string;
  title: string;
  meta: string;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, open]);

  if (!open) return null;

  return (
    <div
      className="modal-backdrop open"
      id="pdfModal"
      role="dialog"
      aria-label={`Предпросмотр ${title}`}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="cmd-palette pdf-preview-modal">
        <div className="pdf-modal-head">
          <div style={{ minWidth: 0 }}>
            <strong className="pdf-modal-title" id="pdfModalTitle">
              {title}
            </strong>
            <div className="pdf-modal-meta">{meta || "PDF документ"}</div>
          </div>
          <div className="pdf-modal-actions">
            {url ? (
              <a
                href={url}
                download={title}
                target="_blank"
                rel="noreferrer noopener"
                className="btn-subtle"
              >
                <Download size={13} aria-hidden="true" /> Скачать
              </a>
            ) : null}
            <button type="button" className="btn-subtle" id="closePdfBtn" onClick={onClose}>
              <X size={13} aria-hidden="true" /> Закрыть
            </button>
          </div>
        </div>
        <div className="pdf-modal-frame-wrap">
          {url ? (
            <iframe title={title} src={url} className="pdf-modal-iframe" />
          ) : (
            <div className="pdf-modal-empty">Файл недоступен для предпросмотра</div>
          )}
        </div>
      </div>
    </div>
  );
}

export function VideoNoteRecorderModal({
  open,
  onSendBlob,
  onCancel,
}: {
  open: boolean;
  onSendBlob: (blob: Blob, mimeType: string, durationSec: number) => Promise<void>;
  onCancel: () => void;
}) {
  const videoPreviewRef = useRef<HTMLVideoElement | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const startTimeRef = useRef<number>(0);
  const timerRef = useRef<number>(0);

  const [seconds, setSeconds] = useState(0);
  const [errorMsg, setErrorMsg] = useState("");
  const [sending, setSending] = useState(false);

  const stopStream = useCallback(() => {
    window.clearInterval(timerRef.current);
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      try {
        rec.stop();
      } catch {
        /* ignore */
      }
    }
    recorderRef.current = null;
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
  }, []);

  const startCapture = useCallback(async () => {
    stopStream();
    setErrorMsg("");
    setSeconds(0);
    chunksRef.current = [];

    if (!navigator.mediaDevices?.getUserMedia || typeof window.MediaRecorder !== "function") {
      setErrorMsg("Камера или MediaRecorder недоступны в этом браузере");
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 480 }, height: { ideal: 480 }, facingMode: "user" },
        audio: true,
      });
      streamRef.current = stream;
      if (videoPreviewRef.current) {
        videoPreviewRef.current.srcObject = stream;
        videoPreviewRef.current.play().catch(() => {});
      }
      const cands = ["video/mp4", "video/webm;codecs=vp9,opus", "video/webm;codecs=vp8,opus", "video/webm"];
      let pickedMime = "";
      for (const c of cands) {
        try {
          if (MediaRecorder.isTypeSupported(c)) {
            pickedMime = c;
            break;
          }
        } catch {
          /* ignore */
        }
      }
      const mr = new MediaRecorder(stream, pickedMime ? { mimeType: pickedMime } : undefined);
      recorderRef.current = mr;
      mr.addEventListener("dataavailable", (ev) => {
        if (ev.data && ev.data.size > 0) chunksRef.current.push(ev.data);
      });
      startTimeRef.current = Date.now();
      mr.start(250);
      timerRef.current = window.setInterval(() => {
        const elapsed = Math.min(60, Math.floor((Date.now() - startTimeRef.current) / 1000));
        setSeconds(elapsed);
        if (elapsed >= 60 && recorderRef.current && recorderRef.current.state === "recording") {
          recorderRef.current.pause();
          window.clearInterval(timerRef.current);
        }
      }, 250);
    } catch {
      setErrorMsg("Нет доступа к веб-камере или микрофону");
    }
  }, [stopStream]);

  useEffect(() => {
    if (open) {
      startCapture();
    } else {
      stopStream();
    }
    return () => stopStream();
  }, [open, startCapture, stopStream]);

  if (!open) return null;

  const circ = 508.9;
  const dashOffset = circ * (1 - Math.min(60, seconds) / 60);

  const handleFinishSend = async () => {
    if (sending) return;
    const rec = recorderRef.current;
    const dur = Math.max(1, Math.round((Date.now() - startTimeRef.current) / 1000));
    if (!rec) {
      onCancel();
      return;
    }
    setSending(true);
    window.clearInterval(timerRef.current);
    const finalize = async () => {
      const mime = rec.mimeType || "video/webm";
      const blob = new Blob(chunksRef.current, { type: mime });
      stopStream();
      if (blob.size > 0) {
        await onSendBlob(blob, mime, Math.min(60, dur));
      } else {
        setErrorMsg("Запись пуста — проверьте камеру и микрофон");
        setSending(false);
        return;
      }
      setSending(false);
    };
    if (rec.state !== "inactive") {
      rec.addEventListener("stop", () => {
        finalize().catch(() => setSending(false));
      }, { once: true });
      rec.stop();
    } else {
      await finalize();
    }
  };

  return (
    <div className="vnote-rec-modal open" id="vnoteRecModal" role="dialog" aria-label="Запись видеокружка">
      <div className="vnote-rec-title">
        <span className="rec-dot" />
        <span>
          Запись кружка · <span className="vnote-rec-timer">{formatVoiceDuration(seconds)}</span> / 1:00
        </span>
      </div>

      <div className="vnote-rec-circle">
        {errorMsg ? (
          <div className="vnote-rec-error">{errorMsg}</div>
        ) : (
          <video ref={videoPreviewRef} autoPlay muted playsInline className="vnote-rec-video" />
        )}
        <svg width="168" height="168" viewBox="0 0 168 168" className="vnote-rec-ring-svg" aria-hidden="true">
          <circle cx="84" cy="84" r="81" fill="none" stroke="rgba(255,255,255,0.20)" strokeWidth="3" />
          <circle
            id="vnoteRecRing"
            cx="84"
            cy="84"
            r="81"
            fill="none"
            stroke="#1E7CF5"
            strokeWidth="3"
            strokeDasharray={String(circ)}
            strokeDashoffset={String(dashOffset)}
            strokeLinecap="round"
          />
        </svg>
      </div>

      <div className="vnote-rec-actions">
        <button
          type="button"
          className="btn-subtle"
          id="vnoteRetakeBtn"
          disabled={sending}
          onClick={() => startCapture()}
        >
          Заново
        </button>
        <button
          type="button"
          className="btn-subtle"
          id="vnoteCancelBtn"
          disabled={sending}
          onClick={() => {
            stopStream();
            onCancel();
          }}
        >
          Отмена
        </button>
        <button
          type="button"
          className="btn-primary"
          id="vnoteSendBtn"
          disabled={sending || Boolean(errorMsg)}
          onClick={handleFinishSend}
        >
          {sending ? "Отправка..." : "Отправить"}
        </button>
      </div>
    </div>
  );
}
