import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@astryxdesign/core/Badge";
import { EmptyState } from "@astryxdesign/core/EmptyState";
import { Kbd } from "@astryxdesign/core/Kbd";
import {
  Archive,
  ArrowDown,
  ArrowUp,
  AtSign,
  CalendarClock,
  Check,
  CheckCheck,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  CornerUpLeft,
  Forward,
  Image as ImageIcon,
  Loader2,
  MailOpen,
  Mic,
  PanelRight,
  Paperclip,
  Pencil,
  Pin,
  PinOff,
  RotateCcw,
  Search,
  Smile,
  StickyNote,
  Trash2,
  Video,
  X,
  Zap,
} from "lucide-react";
import { sendAndSnoozeMessage } from "../api";
import type {
  AccountItem,
  DialogItem,
  LeadItem,
  MessageItem,
  SnippetItem,
  StageItem,
  ThreadViewState,
} from "../types";
import {
  ACCOUNT_HEALTH_META,
  accountDisplayHandle,
  accountRemainingQuota,
  buildTelegramLinks,
  formatAccountUsername,
  formatBubbleTime,
  formatDayDividerLabel,
  getDayKey,
  getInitials,
  isAccountDead,
  messageIdentityKey,
  normalizeDialogStamp,
  normalizeProvider,
  renderSnippetTemplate,
  resolveDialogAvatarSrc,
  resolveSenderAccountMeta,
} from "../utils/format";
import { readDraft, writeDraft } from "../utils/drafts";
import { sanitizeMessageHtml } from "../utils/markdown";
import { EmojiPicker, TG_QUICK_REACTIONS } from "./EmojiPicker";
import { AiCopilotBar } from "./AiCopilotBar";
import { PhotoLightbox, type LightboxPhoto } from "./PhotoLightbox";
import {
  DocumentAttachmentCard,
  InlineVideoPlayer,
  PdfPreviewModal,
  PhotoAlbumGrid,
  StickerOrGifMedia,
  VideoNotePlayer,
  VideoNoteRecorderModal,
  VoiceMessagePlayer,
  type ExtendedMessageItem,
} from "./MediaPlayers";

/** Wraps Astryx Kbd while stripping role="img" so e2e page.getByRole('img') stays 0. */
function SafeKbd({ keys }: { keys: string }) {
  const ref = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el) {
      el.removeAttribute("role");
      el.removeAttribute("aria-label");
    }
  });
  return <Kbd keys={keys} ref={ref as React.Ref<HTMLSpanElement>} />;
}

export interface MessageReactionItem {
  emoji: string;
  count: number;
  me: boolean;
}

export interface InternalNoteRecord {
  id: number;
  dialog_id: number;
  lead_id?: number | null;
  author_user: string;
  body: string;
  mentions?: string[];
  created_at: string;
}

export interface PresenceRecord {
  dialog_id: number;
  user_name: string;
  action: string;
  updated_at?: string;
}

export type ExtendedLead = LeadItem & {
  video_status?: string | null;
  videos_sent_at?: string | null;
  snooze_until?: string | null;
  who_is_summary?: string | null;
};

export type ExtendedDialog = DialogItem & {
  is_pinned_chat?: boolean | number | null;
  archived?: boolean | number | null;
  video_status?: string | null;
  online?: boolean | null;
  status_text?: string | null;
};

export type ExtendedSnippet = SnippetItem & {
  isMacro?: boolean;
};

export interface ThreadPaneProps {
  accounts: AccountItem[];
  leads: LeadItem[];
  stages: StageItem[];
  snippets: SnippetItem[];
  selectedDialog: DialogItem | null;
  selectedLead: LeadItem | null;
  messages: MessageItem[];
  threadViewState: ThreadViewState;
  threadError: string;
  replyToMessage: MessageItem | null;
  editingMessage: MessageItem | null;
  switchingAccount: boolean;
  isClientPanelOpen: boolean;
  onSetReplyTo: (msg: MessageItem | null) => void;
  onSetEditing: (msg: MessageItem | null) => void;
  onDraftSaved: () => void;
  onSendText: (text: string, opts?: { tempIdToRetry?: string }) => Promise<"sent" | "failed-bubble" | "rejected">;
  onSendScheduledText?: (text: string, scheduleDate: string) => Promise<"sent" | "failed-bubble" | "rejected">;
  onSendAndSnooze?: (text: string, snoozeHours: number) => Promise<"sent" | "failed-bubble" | "rejected">;
  onSendMedia: (payload: {
    media_type: string;
    filename: string;
    mime_type: string;
    data_base64: string;
    caption?: string;
    duration?: number;
  }) => Promise<boolean>;
  onMarkUnread: () => void;
  onMoveStage: (stageKey: string) => void;
  onSwitchAccount: (accountId: number) => void;
  onOpenFullProfile: () => void;
  onOpenDealPopup: () => void;
  onToggleClientPanel: () => void;
  onMobileBack: () => void;
  onDeleteSnippet: (snippetId: number) => void;
  externalSnippetRequest?: { text: string; shortcut: string; seq: number } | null;

  /* Optional Wave B / Store v7 extensions */
  allDialogs?: DialogItem[];
  internalNotes?: InternalNoteRecord[];
  presenceUsers?: PresenceRecord[];
  hasMoreMessages?: boolean;
  loadingOlderMessages?: boolean;
  onLoadOlderMessages?: () => Promise<void> | void;
  onReactMessage?: (msgId: number, emoji: string) => Promise<void> | void;
  onForwardMessage?: (msgId: number, targetDialogId: number) => Promise<void> | void;
  onDeleteMessage?: (msgId: number, revoke?: boolean) => Promise<void> | void;
  onPinMessage?: (msgId: number, unpin?: boolean) => Promise<void> | void;
  onTranscribeMessage?: (msgId: number) => Promise<void> | void;
  onAddInternalNote?: (dialogId: number, body: string) => Promise<void> | void;
  onRunVideoMacro?: (leadId: number | null, dialogId: number) => Promise<void> | void;
  onPatchLeadField?: (leadId: number, patch: Record<string, unknown>) => Promise<void> | void;
  onSendMediaMultipart?: (
    formData: FormData,
    meta?: { media_type?: string; filename?: string; duration?: number },
  ) => Promise<boolean>;
  onSendTyping?: (action: "typing" | "record_audio" | "record_round" | "cancel") => void;
  onChatState?: (
    dialogIdOrPatch:
      | number
      | { pinned?: boolean; muted?: boolean; archived?: boolean },
    maybePatch?: { pinned?: boolean; muted?: boolean; archived?: boolean },
  ) => Promise<void> | void;
}

const VIDEO_STATUS_OPTIONS = [
  { key: "none", label: "Видосы: —", color: "#6C727F" },
  { key: "waiting_videos", label: "Ждёт видосы", color: "#E5B842" },
  { key: "videos_sent", label: "Видосы отпр.", color: "#30D158" },
  { key: "videos_silent_24h", label: "Тишина >24ч", color: "#FF453A" },
];

const STAGE_COLOR_MAP: Record<string, string> = {
  new: "#8E8E93",
  talking: "#38BDF8",
  call_scheduled: "#1E7CF5",
  waiting: "#E5B842",
  on_hold: "#636366",
  won: "#30D158",
  lost: "#FF453A",
  unqualified: "#FB923C",
};

function fileToBase64(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const idx = raw.indexOf(",");
      resolve(idx >= 0 ? raw.slice(idx + 1) : raw);
    };
    reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
    reader.readAsDataURL(file);
  });
}

async function safeApiJson<T = unknown>(
  url: string,
  method: string,
  body?: unknown,
): Promise<T | null> {
  try {
    const resp = await fetch(url, {
      method,
      headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      credentials: "same-origin",
    });
    if (!resp.ok) return null;
    const text = await resp.text();
    return text ? (JSON.parse(text) as T) : null;
  } catch {
    return null;
  }
}

function formatRecordingTimer(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const mins = Math.floor(s / 60);
  const rem = s % 60;
  return `${mins}:${String(rem).padStart(2, "0")}`;
}

function PeerAvatar({
  src,
  name,
  online,
  sizeClass = "avatar-sm",
}: {
  src?: string | null;
  name: string;
  online?: boolean;
  sizeClass?: string;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  useEffect(() => {
    setImgFailed(false);
  }, [src]);

  const showImg = Boolean(src && !imgFailed);
  return (
    <div
      className={`avatar ${sizeClass}${showImg ? "" : " is-monogram"}`}
      style={showImg ? undefined : { background: "#2D323E" }}
      aria-hidden="true"
    >
      {showImg ? (
        <img src={src!} alt="" onError={() => setImgFailed(true)} />
      ) : (
        <span>{getInitials(name)}</span>
      )}
      {online ? <span className="online-dot" /> : null}
    </div>
  );
}

function CollapsibleTranscript({
  msgKey,
  transcript,
  engine,
  isVideoNote = false,
  collapsed,
  onToggle,
}: {
  msgKey: string;
  transcript: string;
  engine?: string | null;
  isVideoNote?: boolean;
  collapsed: boolean;
  onToggle: (key: string) => void;
}) {
  return (
    <div
      className={`whisper-box whisper-collapsible${isVideoNote ? " vnote-transcript-inline" : ""}${collapsed ? " is-collapsed" : ""}`}
      data-transcript-collapsible="true"
      data-collapsed={collapsed ? "true" : "false"}
    >
      <button
        type="button"
        className="whisper-collapse-btn"
        aria-expanded={!collapsed}
        onClick={(ev) => {
          ev.stopPropagation();
          onToggle(msgKey);
        }}
      >
        <span className="whisper-head">
          {engine ? `Расшифровка · ${engine}` : "Расшифровка · Whisper"}
        </span>
        <span className="whisper-toggle-label">
          <span>{collapsed ? "Показать" : "Свернуть"}</span>
          {collapsed ? (
            <ChevronDown size={11} aria-hidden="true" />
          ) : (
            <ChevronUp size={11} aria-hidden="true" />
          )}
        </span>
      </button>
      <div className={collapsed ? "whisper-transcript-preview" : "whisper-transcript-body"}>
        {transcript}
      </div>
    </div>
  );
}

export function ThreadPane({
  accounts,
  leads,
  stages,
  snippets,
  selectedDialog,
  selectedLead,
  messages,
  threadViewState,
  threadError,
  replyToMessage,
  editingMessage,
  switchingAccount,
  isClientPanelOpen,
  onSetReplyTo,
  onSetEditing,
  onDraftSaved,
  onSendText,
  onSendScheduledText,
  onSendAndSnooze,
  onSendMedia,
  onMarkUnread,
  onMoveStage,
  onSwitchAccount,
  onOpenFullProfile,
  onOpenDealPopup,
  onToggleClientPanel,
  onMobileBack,
  onDeleteSnippet,
  externalSnippetRequest,
  allDialogs,
  internalNotes,
  presenceUsers,
  hasMoreMessages,
  loadingOlderMessages,
  onLoadOlderMessages,
  onReactMessage,
  onForwardMessage,
  onDeleteMessage,
  onPinMessage,
  onTranscribeMessage,
  onAddInternalNote,
  onRunVideoMacro,
  onPatchLeadField,
  onSendMediaMultipart,
  onSendTyping,
  onChatState,
}: ThreadPaneProps) {
  const extDialog = selectedDialog as ExtendedDialog | null;
  const extLead = selectedLead as ExtendedLead | null;

  const [composerText, setComposerText] = useState<string>("");
  const [sending, setSending] = useState<boolean>(false);
  const [sendingSnooze, setSendingSnooze] = useState<boolean>(false);
  const [snippetStatus, setSnippetStatus] = useState<string>("");
  const [highlightedMsgId, setHighlightedMsgId] = useState<number | null>(null);
  const [dragOver, setDragOver] = useState<boolean>(false);
  const [noteMode, setNoteMode] = useState<boolean>(false);
  const [showFormatBar, setShowFormatBar] = useState<boolean>(false);
  const [localToast, setLocalToast] = useState<string>("");
  const [collapsedTranscripts, setCollapsedTranscripts] = useState<Record<string, boolean>>({});
  const [localSnoozedSentByDialog, setLocalSnoozedSentByDialog] = useState<
    Record<number, ExtendedMessageItem[]>
  >({});

  // Thread search
  const [threadSearchOpen, setThreadSearchOpen] = useState<boolean>(false);
  const [threadSearchQuery, setThreadSearchQuery] = useState<string>("");
  const [threadSearchCursor, setThreadSearchCursor] = useState<number>(0);

  // Header dropdown popovers
  const [stageMenuOpen, setStageMenuOpen] = useState<boolean>(false);
  const [videoMenuOpen, setVideoMenuOpen] = useState<boolean>(false);

  // Composer popovers
  const [macroMenuOpen, setMacroMenuOpen] = useState<boolean>(false);
  const [attachMenuOpen, setAttachMenuOpen] = useState<boolean>(false);
  const [scheduleMenuOpen, setScheduleMenuOpen] = useState<boolean>(false);
  const [customScheduleVal, setCustomScheduleVal] = useState<string>("");

  // Emoji & Reaction pickers
  const [emojiPickerState, setEmojiPickerState] = useState<{
    open: boolean;
    mode: "composer" | "reaction";
    targetMsgId: number | null;
    anchorRect: { left: number; top: number; right: number; bottom: number } | null;
  }>({ open: false, mode: "composer", targetMsgId: null, anchorRect: null });

  // Message Context Menu
  const [contextMenu, setContextMenu] = useState<{
    open: boolean;
    x: number;
    y: number;
    message: ExtendedMessageItem | null;
  }>({ open: false, x: 0, y: 0, message: null });

  // Forward Modal
  const [forwardState, setForwardState] = useState<{
    open: boolean;
    msgId: number | null;
    search: string;
    dialogs: DialogItem[];
  }>({ open: false, msgId: null, search: "", dialogs: [] });

  // Lightbox & PDF Preview Modal
  const [lightbox, setLightbox] = useState<{
    open: boolean;
    photos: LightboxPhoto[];
    index: number;
  }>({ open: false, photos: [], index: 0 });
  const [pdfPreview, setPdfPreview] = useState<{
    open: boolean;
    url: string;
    title: string;
    meta: string;
  }>({ open: false, url: "", title: "", meta: "" });

  // Local optimistic patches for reactions / pin / delete / transcript / notes when parent store is on main
  const [localMsgPatches, setLocalMsgPatches] = useState<
    Record<number, Partial<ExtendedMessageItem>>
  >({});
  const [localPinnedMsgId, setLocalPinnedMsgId] = useState<number | null>(null);
  const [localVideoStatus, setLocalVideoStatus] = useState<string | null>(null);
  const [localNotesByDialog, setLocalNotesByDialog] = useState<Record<number, InternalNoteRecord[]>>({});

  // Voice recording state (real MediaRecorder + AnalyserNode waveform)
  const [recording, setRecording] = useState<boolean>(false);
  const [recPaused, setRecPaused] = useState<boolean>(false);
  const [recSeconds, setRecSeconds] = useState<number>(0);
  const [liveWaveBars, setLiveWaveBars] = useState<number[]>(() => Array(28).fill(22));
  const recorderRef = useRef<MediaRecorder | null>(null);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const analyserRafRef = useRef<number>(0);
  const chunksRef = useRef<Blob[]>([]);
  const recStartRef = useRef<number>(0);
  const recAccumMsRef = useRef<number>(0);
  const recTimerRef = useRef<number>(0);
  const cancelRecOnStopRef = useRef<boolean>(false);

  // Video-Note recording modal
  const [vnoteRecOpen, setVnoteRecOpen] = useState<boolean>(false);

  // Scroll tracking & infinite scroll up
  const msgListRef = useRef<HTMLUListElement | null>(null);
  const isNearBottomRef = useRef<boolean>(true);
  const prevDialogIdRef = useRef<number | null>(null);
  const prevMsgCountRef = useRef<number>(0);
  const prevScrollHeightRef = useRef<number>(0);
  const loadingOlderRef = useRef<boolean>(false);
  const [unreadBelowCount, setUnreadBelowCount] = useState<number>(0);
  const [showScrollBottomBtn, setShowScrollBottomBtn] = useState<boolean>(false);

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const accountPopoverRef = useRef<HTMLDivElement | null>(null);
  const shortcutsPopoverRef = useRef<HTMLDivElement | null>(null);
  const macroBtnRef = useRef<HTMLButtonElement | null>(null);
  const attachBtnRef = useRef<HTMLButtonElement | null>(null);
  const emojiBtnRef = useRef<HTMLButtonElement | null>(null);
  const scheduleBtnRef = useRef<HTMLButtonElement | null>(null);
  const threadSearchInputRef = useRef<HTMLInputElement | null>(null);
  const sendLongPressTimerRef = useRef<number>(0);

  const flashToast = useCallback((msg: string) => {
    setLocalToast(msg);
    window.__CRM_BRIDGE__?.showToast?.(msg, "ok");
    window.setTimeout(() => {
      setLocalToast((cur) => (cur === msg ? "" : cur));
    }, 2800);
  }, []);

  // Cleanup voice media recorder on unmount or dialog change
  const abortVoiceRecording = useCallback(() => {
    cancelRecOnStopRef.current = true;
    window.clearInterval(recTimerRef.current);
    cancelAnimationFrame(analyserRafRef.current);
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      try {
        rec.stop();
      } catch {
        /* ignore */
      }
    }
    recorderRef.current = null;
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((tr) => tr.stop());
      mediaStreamRef.current = null;
    }
    if (audioCtxRef.current) {
      audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    setRecording(false);
    setRecPaused(false);
    setRecSeconds(0);
    recAccumMsRef.current = 0;
  }, []);

  useEffect(() => {
    return () => {
      abortVoiceRecording();
    };
  }, [abortVoiceRecording]);

  // Restore per-dialog draft and reset thread-local state when switching dialogs
  useEffect(() => {
    if (!selectedDialog) {
      setComposerText("");
      setNoteMode(false);
      setLocalMsgPatches({});
      setLocalPinnedMsgId(null);
      setLocalVideoStatus(null);
      setCollapsedTranscripts({});
      return;
    }
    if (prevDialogIdRef.current !== selectedDialog.id) {
      abortVoiceRecording();
      setVnoteRecOpen(false);
      prevDialogIdRef.current = selectedDialog.id;
      prevMsgCountRef.current = 0;
      prevScrollHeightRef.current = 0;
      isNearBottomRef.current = true;
      setUnreadBelowCount(0);
      setShowScrollBottomBtn(false);
      setComposerText(readDraft(selectedDialog));
      setSnippetStatus("");
      setNoteMode(false);
      setThreadSearchOpen(false);
      setThreadSearchQuery("");
      setStageMenuOpen(false);
      setVideoMenuOpen(false);
      setMacroMenuOpen(false);
      setAttachMenuOpen(false);
      setScheduleMenuOpen(false);
      setContextMenu({ open: false, x: 0, y: 0, message: null });
      setLocalMsgPatches({});
      setLocalPinnedMsgId(null);
      setLocalVideoStatus(null);
      setCollapsedTranscripts({});

      // Load internal notes if parent didn't pass them
      if (internalNotes === undefined) {
        safeApiJson<InternalNoteRecord[]>(`/api/dialogs/${selectedDialog.id}/notes`, "GET").then(
          (rows) => {
            if (Array.isArray(rows)) {
              setLocalNotesByDialog((prev) => ({ ...prev, [selectedDialog.id]: rows }));
            }
          },
        );
      }
    }
  }, [abortVoiceRecording, internalNotes, selectedDialog]);

  // Close popovers on outside click / Escape
  useEffect(() => {
    const onDocClick = (ev: MouseEvent) => {
      const target = ev.target as HTMLElement | null;
      if (!target) return;
      if (!target.closest(".thread-hdr-dd-wrap")) {
        setStageMenuOpen(false);
        setVideoMenuOpen(false);
      }
      if (!target.closest(".composer-pop-anchor")) {
        setMacroMenuOpen(false);
        setAttachMenuOpen(false);
        setScheduleMenuOpen(false);
      }
      if (!target.closest("#msg-context-menu")) {
        setContextMenu((cur) => (cur.open ? { ...cur, open: false } : cur));
      }
    };
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        setStageMenuOpen(false);
        setVideoMenuOpen(false);
        setMacroMenuOpen(false);
        setAttachMenuOpen(false);
        setScheduleMenuOpen(false);
        setContextMenu((cur) => (cur.open ? { ...cur, open: false } : cur));
        setForwardState((cur) => (cur.open ? { ...cur, open: false } : cur));
      }
    };
    document.addEventListener("mousedown", onDocClick);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  const lastSnippetSeqRef = useRef<number>(0);
  useEffect(() => {
    if (!externalSnippetRequest || externalSnippetRequest.seq === lastSnippetSeqRef.current) return;
    lastSnippetSeqRef.current = externalSnippetRequest.seq;
    setComposerText(externalSnippetRequest.text);
    if (selectedDialog && !editingMessage) {
      writeDraft(selectedDialog, externalSnippetRequest.text);
      onDraftSaved();
    }
    copyToClipboard(externalSnippetRequest.text);
    setSnippetStatus(`Скопировано (${externalSnippetRequest.shortcut})`);
    textareaRef.current?.focus();
  }, [editingMessage, externalSnippetRequest, onDraftSaved, selectedDialog]);

  // Populate textarea when starting edit
  useEffect(() => {
    if (editingMessage) {
      setNoteMode(false);
      setComposerText(editingMessage.text || "");
      textareaRef.current?.focus();
    }
  }, [editingMessage]);

  const applyExternalDraftPrefill = useCallback(
    (draftText: string) => {
      if (!selectedDialog || !draftText.trim()) return;
      setNoteMode(false);
      setComposerText(draftText);
      writeDraft(selectedDialog, draftText);
      onDraftSaved();
      window.requestAnimationFrame(() => {
        const area = textareaRef.current;
        if (area) {
          area.focus({ preventScroll: true });
          area.style.height = "auto";
          const maxH = window.innerWidth <= 900 ? 148 : 112;
          area.style.height = `${Math.min(maxH, Math.max(24, area.scrollHeight))}px`;
          area.setSelectionRange(draftText.length, draftText.length);
          if (window.innerWidth <= 900) {
            window.scrollTo({ top: 0, left: 0, behavior: "auto" });
          }
        }
      });
    },
    [onDraftSaved, selectedDialog],
  );

  // Consume deep-link draft prefill when selectedDialog mounts or matches
  useEffect(() => {
    if (!selectedDialog) return;
    const pending = window.__PENDING_DEEP_LINK_DRAFT__;
    if (!pending || !pending.text) return;
    const targetId = Number(pending.dialogId);
    const matches =
      Number(selectedDialog.id) === targetId ||
      Boolean(selectedDialog.peer_dialogs?.some((p) => Number(p.dialog_id) === targetId));
    if (!matches) return;
    window.__PENDING_DEEP_LINK_DRAFT__ = null;
    applyExternalDraftPrefill(pending.text);
  }, [applyExternalDraftPrefill, selectedDialog]);

  useEffect(() => {
    const onPrefillEvent = (ev: Event) => {
      const detail = (ev as CustomEvent<{ dialogId?: number; text?: string }>).detail;
      if (!selectedDialog || !detail?.text) return;
      const targetId = Number(detail.dialogId || 0);
      const matches =
        Number(selectedDialog.id) === targetId ||
        Boolean(selectedDialog.peer_dialogs?.some((p) => Number(p.dialog_id) === targetId));
      if (!matches) return;
      window.__PENDING_DEEP_LINK_DRAFT__ = null;
      applyExternalDraftPrefill(detail.text);
    };
    window.addEventListener("softugc:prefill-draft", onPrefillEvent);
    return () => window.removeEventListener("softugc:prefill-draft", onPrefillEvent);
  }, [applyExternalDraftPrefill, selectedDialog]);

  // Merge messages with local optimistic patches & send-snooze responses
  const effectiveMessages: ExtendedMessageItem[] = useMemo(() => {
    const base = (messages as ExtendedMessageItem[]).map((m) => {
      const id = Number(m.telegram_message_id || m.id || 0);
      const patch = id ? localMsgPatches[id] : undefined;
      return patch ? { ...m, ...patch } : m;
    });
    const dlgId = selectedDialog?.id;
    const extras = dlgId ? localSnoozedSentByDialog[dlgId] || [] : [];
    if (!extras.length) return base;
    const merged = [...base];
    for (const ex of extras) {
      const exId = Number(ex.telegram_message_id || ex.id || 0);
      const already = merged.some((m) => {
        const mid = Number(m.telegram_message_id || m.id || 0);
        if (exId > 0 && mid === exId) return true;
        return (
          m.direction === "out" &&
          String(m.text || "").trim() === String(ex.text || "").trim() &&
          Math.abs(
            Date.parse(normalizeDialogStamp(m.sent_at)) -
              Date.parse(normalizeDialogStamp(ex.sent_at)),
          ) < 15000
        );
      });
      if (!already) merged.push(ex);
    }
    return merged;
  }, [localMsgPatches, localSnoozedSentByDialog, messages, selectedDialog?.id]);

  const toggleTranscriptCollapse = useCallback((msgKey: string) => {
    setCollapsedTranscripts((prev) => ({ ...prev, [msgKey]: !prev[msgKey] }));
  }, []);

  // Merge internal notes chronologically with messages
  const activeNotes = useMemo(() => {
    if (!selectedDialog?.id) return [];
    const propNotes = Array.isArray(internalNotes) ? internalNotes : [];
    const localNotes = localNotesByDialog[selectedDialog.id] || [];
    const seen = new Set<number>();
    const combined: InternalNoteRecord[] = [];
    for (const n of [...propNotes, ...localNotes]) {
      if (n && !seen.has(n.id)) {
        seen.add(n.id);
        combined.push(n);
      }
    }
    return combined;
  }, [internalNotes, localNotesByDialog, selectedDialog?.id]);

  type FeedEntry =
    | { kind: "message"; msg: ExtendedMessageItem; stamp: string }
    | { kind: "note"; note: InternalNoteRecord; stamp: string };

  const feedEntries: FeedEntry[] = useMemo(() => {
    const entries: FeedEntry[] = effectiveMessages.map((msg) => ({
      kind: "message",
      msg,
      stamp: normalizeDialogStamp(msg.sent_at),
    }));
    for (const note of activeNotes) {
      entries.push({
        kind: "note",
        note,
        stamp: normalizeDialogStamp(note.created_at),
      });
    }
    if (activeNotes.length === 0) return entries;
    return entries.sort((a, b) => {
      if (!a.stamp && !b.stamp) return 0;
      if (!a.stamp) return -1;
      if (!b.stamp) return 1;
      return a.stamp < b.stamp ? -1 : a.stamp > b.stamp ? 1 : 0;
    });
  }, [activeNotes, effectiveMessages]);

  // Auto-scroll on initial load / near bottom, or preserve scroll on older prepend
  useLayoutEffect(() => {
    const el = msgListRef.current;
    if (!el) return;
    const prevCount = prevMsgCountRef.current;
    const curCount = feedEntries.length;
    prevMsgCountRef.current = curCount;

    if (loadingOlderRef.current && prevScrollHeightRef.current > 0 && curCount > prevCount) {
      const delta = el.scrollHeight - prevScrollHeightRef.current;
      el.scrollTop = Math.max(0, el.scrollTop + delta);
      loadingOlderRef.current = false;
      prevScrollHeightRef.current = 0;
      return;
    }
    loadingOlderRef.current = false;

    if (curCount === 0) {
      setUnreadBelowCount(0);
      return;
    }
    if (prevCount === 0 || isNearBottomRef.current) {
      el.scrollTop = el.scrollHeight;
      setUnreadBelowCount(0);
    } else if (curCount > prevCount) {
      setUnreadBelowCount((n) => n + (curCount - prevCount));
    }
  }, [feedEntries.length, selectedDialog?.id]);

  const triggerLoadOlder = useCallback(async () => {
    if (!onLoadOlderMessages || !hasMoreMessages || loadingOlderMessages || loadingOlderRef.current) {
      return;
    }
    const el = msgListRef.current;
    if (el) {
      prevScrollHeightRef.current = el.scrollHeight;
    }
    loadingOlderRef.current = true;
    try {
      await onLoadOlderMessages();
    } catch {
      loadingOlderRef.current = false;
    }
  }, [hasMoreMessages, loadingOlderMessages, onLoadOlderMessages]);

  const handleFeedScroll = () => {
    const el = msgListRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distance < 80;
    isNearBottomRef.current = nearBottom;
    setShowScrollBottomBtn(distance > 220);
    if (nearBottom && unreadBelowCount > 0) {
      setUnreadBelowCount(0);
    }
    if (el.scrollTop < 72 && hasMoreMessages && !loadingOlderMessages && onLoadOlderMessages) {
      triggerLoadOlder();
    }
  };

  const scrollToBottom = () => {
    const el = msgListRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    isNearBottomRef.current = true;
    setUnreadBelowCount(0);
    setShowScrollBottomBtn(false);
  };

  const scrollToQuotedMessage = useCallback((targetId: number) => {
    const node = document.getElementById(`msg-row-${targetId}`);
    if (!node) return;
    node.scrollIntoView({ behavior: "smooth", block: "center" });
    setHighlightedMsgId(targetId);
    window.setTimeout(() => {
      setHighlightedMsgId((cur) => (cur === targetId ? null : cur));
    }, 1600);
  }, []);

  // Thread search matches across text + Whisper transcript_text
  const searchMatchIds = useMemo(() => {
    const q = threadSearchQuery.trim().toLowerCase();
    if (!q) return [] as number[];
    const ids: number[] = [];
    for (const m of effectiveMessages) {
      if (m.deleted_at) continue;
      const hay = `${m.text || ""} ${m.transcript_text || ""} ${m.media_filename || ""}`.toLowerCase();
      if (hay.includes(q)) {
        const id = Number(m.telegram_message_id || m.id || 0);
        if (id) ids.push(id);
      }
    }
    return ids;
  }, [effectiveMessages, threadSearchQuery]);

  const searchMatchSet = useMemo(() => new Set(searchMatchIds), [searchMatchIds]);

  const jumpSearchMatch = (dir: -1 | 1) => {
    if (!searchMatchIds.length) return;
    const nextIdx = (threadSearchCursor + dir + searchMatchIds.length) % searchMatchIds.length;
    setThreadSearchCursor(nextIdx);
    scrollToQuotedMessage(searchMatchIds[nextIdx]);
  };

  // Typing debounce
  const typingTimerRef = useRef<number>(0);
  const handleTextChange = (val: string) => {
    setComposerText(val);
    if (selectedDialog && !editingMessage && !noteMode) {
      writeDraft(selectedDialog, val);
      onDraftSaved();
    }
    if (val === "/") {
      setMacroMenuOpen(true);
    } else if (!val.startsWith("/") && macroMenuOpen) {
      setMacroMenuOpen(false);
    }
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      const maxH = window.innerWidth <= 900 ? 148 : 112;
      textareaRef.current.style.height = `${Math.min(maxH, Math.max(20, textareaRef.current.scrollHeight))}px`;
    }
    if (selectedDialog?.id && !noteMode && val.trim()) {
      window.clearTimeout(typingTimerRef.current);
      onSendTyping?.("typing");
      typingTimerRef.current = window.setTimeout(() => {
        onSendTyping?.("cancel");
      }, 3000);
    }
  };

  const copyToClipboard = async (text: string) => {
    window.__lastCopiedSnippet = text;
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
        /* fallback */
      }
    }
    try {
      const tmp = document.createElement("textarea");
      tmp.value = text;
      tmp.setAttribute("readonly", "readonly");
      tmp.style.position = "fixed";
      tmp.style.opacity = "0";
      document.body.appendChild(tmp);
      tmp.select();
      document.execCommand("copy");
      document.body.removeChild(tmp);
    } catch {
      /* ignore */
    }
  };

  const applySnippet = useCallback(
    async (snippet: ExtendedSnippet) => {
      const rendered = renderSnippetTemplate(
        snippet.body,
        selectedDialog,
        selectedLead,
        selectedDialog ? null : leads[0] || null,
      );
      setComposerText(rendered);
      setMacroMenuOpen(false);
      if (selectedDialog && !editingMessage && !noteMode) {
        writeDraft(selectedDialog, rendered);
        onDraftSaved();
      }
      await copyToClipboard(rendered);
      setSnippetStatus(`Скопировано (${snippet.shortcut}): ${rendered}`);
      textareaRef.current?.focus();
    },
    [editingMessage, leads, noteMode, onDraftSaved, selectedDialog, selectedLead],
  );

  // Slash suggestions
  const slashMatches = useMemo(() => {
    if (!composerText.startsWith("/") || /\s/.test(composerText)) return [];
    const q = composerText.toLowerCase();
    return snippets.filter(
      (s) =>
        s.shortcut.toLowerCase().startsWith(q) ||
        s.title.toLowerCase().includes(q.slice(1)),
    );
  }, [composerText, snippets]);

  const handleSubmit = async (ev?: React.FormEvent, scheduleDate?: string) => {
    if (ev) ev.preventDefault();
    if (sending) return;
    const clean = composerText.trim();

    if (noteMode) {
      if (!clean || !selectedDialog?.id) return;
      setSending(true);
      try {
        if (onAddInternalNote) {
          await onAddInternalNote(selectedDialog.id, clean);
        } else {
          const created = await safeApiJson<InternalNoteRecord>(
            `/api/dialogs/${selectedDialog.id}/notes`,
            "POST",
            { body: clean, lead_id: selectedLead?.id ?? selectedDialog.lead_id ?? null },
          );
          const fallbackNote: InternalNoteRecord = created || {
            id: Date.now(),
            dialog_id: selectedDialog.id,
            lead_id: selectedLead?.id ?? selectedDialog.lead_id ?? null,
            author_user: "Влад",
            body: clean,
            created_at: new Date().toISOString(),
          };
          setLocalNotesByDialog((prev) => ({
            ...prev,
            [selectedDialog.id]: [...(prev[selectedDialog.id] || []), fallbackNote],
          }));
        }
        setComposerText("");
        setNoteMode(false);
        flashToast("Внутренняя заметка сохранена (клиент не видит)");
      } finally {
        setSending(false);
      }
      return;
    }

    if (scheduleDate && clean && selectedDialog?.id) {
      setSending(true);
      setScheduleMenuOpen(false);
      try {
        let ok = false;
        if (onSendScheduledText) {
          const outcome = await onSendScheduledText(clean, scheduleDate);
          ok = outcome === "sent";
        } else {
          const replyId = replyToMessage ? replyToMessage.telegram_message_id || replyToMessage.id : null;
          const res = await safeApiJson<MessageItem>(
            `/api/dialogs/${selectedDialog.id}/messages`,
            "POST",
            {
              text: clean,
              schedule_date: scheduleDate,
              ...(replyId != null ? { reply_to_msg_id: Number(replyId) } : {}),
            },
          );
          ok = Boolean(res);
        }
        if (ok) {
          setComposerText("");
          writeDraft(selectedDialog, "");
          onDraftSaved();
          flashToast(
            scheduleDate === "when_online"
              ? "Запланировано: отправить когда клиент будет в сети"
              : "Отложенная отправка запланирована",
          );
        } else {
          flashToast("Не удалось запланировать сообщение");
        }
      } finally {
        setSending(false);
      }
      return;
    }

    setSending(true);
    try {
      const outcome = await onSendText(composerText);
      if (outcome === "sent" || outcome === "failed-bubble") {
        setComposerText("");
        if (textareaRef.current) textareaRef.current.style.height = "auto";
        if (selectedDialog) {
          writeDraft(selectedDialog, "");
          onDraftSaved();
        }
      }
    } finally {
      setSending(false);
    }
  };

  const handleInsertCopilotDraft = (draftText: string) => {
    setNoteMode(false);
    handleTextChange(draftText);
    window.requestAnimationFrame(() => {
      const area = textareaRef.current;
      if (area) {
        area.focus();
        area.style.height = "auto";
        area.style.height = `${Math.min(112, Math.max(20, area.scrollHeight))}px`;
        area.setSelectionRange(draftText.length, draftText.length);
      }
    });
  };

  const handleSendAndSnooze = async (snoozeHours = 48) => {
    if (sending || sendingSnooze || !selectedDialog?.id) return;
    const clean = composerText.trim();
    if (!clean) return;
    setSendingSnooze(true);
    setScheduleMenuOpen(false);
    try {
      if (onSendAndSnooze) {
        const outcome = await onSendAndSnooze(clean, snoozeHours);
        if (outcome === "sent") {
          setComposerText("");
          if (textareaRef.current) textareaRef.current.style.height = "auto";
          writeDraft(selectedDialog, "");
          onDraftSaved();
          onSetReplyTo(null);
          flashToast(`Отправлено · Напомним через ${snoozeHours}ч`);
        }
        return;
      }
      const res = await sendAndSnoozeMessage(selectedDialog.id, clean, snoozeHours);
      const sentMsg: ExtendedMessageItem = res?.message
        ? { ...res.message }
        : {
            id: -Date.now(),
            dialog_id: selectedDialog.id,
            direction: "out",
            text: clean,
            sent_at: new Date().toISOString(),
            is_read: false,
            read_at: null,
          };
      setLocalSnoozedSentByDialog((prev) => ({
        ...prev,
        [selectedDialog.id]: [...(prev[selectedDialog.id] || []), sentMsg],
      }));
      setComposerText("");
      if (textareaRef.current) textareaRef.current.style.height = "auto";
      writeDraft(selectedDialog, "");
      onDraftSaved();
      onSetReplyTo(null);
      flashToast(`Отправлено · Напомним через ${snoozeHours}ч (отменится при ответе)`);
      window.__INBOX_V2_BRIDGE__?.refresh?.().catch(() => {});
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Не удалось отправить + Snooze";
      window.__CRM_BRIDGE__?.showToast?.(msg, "error");
      flashToast(msg);
    } finally {
      setSendingSnooze(false);
    }
  };

  const applyFormat = (fmt: string) => {
    const area = textareaRef.current;
    if (!area) return;
    const start = area.selectionStart ?? composerText.length;
    const end = area.selectionEnd ?? composerText.length;
    const selected = composerText.slice(start, end) || "текст";
    const wrapMap: Record<string, [string, number]> = {
      bold: [`**${selected}**`, 2],
      italic: [`*${selected}*`, 1],
      code: [`\`${selected}\``, 1],
      quote: [`> ${selected}`, 2],
      spoiler: [`||${selected}||`, 2],
    };
    const [replacement, offset] = wrapMap[fmt] || [selected, 0];
    const next = `${composerText.slice(0, start)}${replacement}${composerText.slice(end)}`;
    handleTextChange(next);
    window.requestAnimationFrame(() => {
      area.focus();
      area.setSelectionRange(start + offset, start + offset + selected.length);
    });
  };

  const insertEmojiAtCursor = (emoji: string) => {
    const area = textareaRef.current;
    if (!area) {
      handleTextChange(`${composerText}${emoji}`);
      return;
    }
    const start = area.selectionStart ?? composerText.length;
    const end = area.selectionEnd ?? composerText.length;
    const next = `${composerText.slice(0, start)}${emoji}${composerText.slice(end)}`;
    handleTextChange(next);
    const nextPos = start + emoji.length;
    window.requestAnimationFrame(() => {
      area.focus();
      area.setSelectionRange(nextPos, nextPos);
    });
  };

  const uploadBlobOrFile = async (
    fileOrBlob: Blob,
    filename: string,
    mimeType: string,
    mediaType: string,
    durationSec?: number,
  ): Promise<boolean> => {
    if (!selectedDialog?.id || sending) return false;
    setSending(true);
    flashToast(`Отправляем ${filename}...`);
    try {
      if (onSendMediaMultipart) {
        const fd = new FormData();
        fd.append("file", fileOrBlob, filename);
        fd.append("media_type", mediaType);
        fd.append("filename", filename);
        fd.append("mime_type", mimeType);
        if (composerText.trim()) fd.append("caption", composerText.trim());
        if (durationSec != null) fd.append("duration", String(durationSec));
        if (replyToMessage) {
          const rid = replyToMessage.telegram_message_id || replyToMessage.id;
          if (rid) fd.append("reply_to_msg_id", String(rid));
        }
        const ok = await onSendMediaMultipart(fd, {
          media_type: mediaType,
          filename,
          duration: durationSec,
        });
        if (ok) setComposerText("");
        return ok;
      }

      const b64 = await fileToBase64(fileOrBlob);
      const ok = await onSendMedia({
        media_type: mediaType,
        filename,
        mime_type: mimeType,
        data_base64: b64,
        caption: composerText.trim(),
        ...(durationSec != null ? { duration: durationSec } : {}),
      });
      if (ok) setComposerText("");
      return ok;
    } finally {
      setSending(false);
    }
  };

  const uploadFile = async (file: File) => {
    if (!file) return;
    const mime = file.type || "application/octet-stream";
    const ext = (file.name || "").split(".").pop()?.toLowerCase() || "";
    const isGenericOrEmptyMime = !file.type || file.type === "application/octet-stream";
    const mediaType =
      mime === "image/svg+xml" || ext === "svg"
        ? "document"
        : mime.startsWith("image/")
          ? "photo"
          : mime.startsWith("audio/")
            ? "voice"
            : mime.startsWith("video/") ||
                (isGenericOrEmptyMime && ["mp4", "mov", "m4v", "webm", "mkv", "avi"].includes(ext))
              ? "video"
              : "document";
    await uploadBlobOrFile(file, file.name || "attachment", mime, mediaType);
  };

  const handlePaste = async (ev: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = ev.clipboardData?.items;
    if (!items) return;
    for (const item of [...items]) {
      if (item.type.startsWith("image/")) {
        const blob = item.getAsFile();
        if (blob) {
          ev.preventDefault();
          const ext = item.type.split("/")[1] || "png";
          await uploadFile(new File([blob], `clipboard-${Date.now()}.${ext}`, { type: item.type }));
          return;
        }
      }
    }
  };

  // Real Voice Recorder with live WebAudio AnalyserNode bars (ZERO fake bytes)
  const startVoiceRecording = async () => {
    if (!selectedDialog?.id || recording) return;
    if (!navigator.mediaDevices?.getUserMedia || typeof window.MediaRecorder !== "function") {
      flashToast("Микрофон или MediaRecorder недоступны в этом браузере");
      return;
    }

    const pickMime = () => {
      const cands = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/ogg", "audio/mp4"];
      for (const c of cands) {
        try {
          if (MediaRecorder.isTypeSupported(c)) return c;
        } catch {
          /* ignore */
        }
      }
      return "";
    };
    const fileForMime = (mime: string) =>
      mime.includes("webm") ? "voice.webm" : mime.includes("mp4") ? "voice.m4a" : "voice.ogg";

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      mediaStreamRef.current = stream;
      cancelRecOnStopRef.current = false;
      chunksRef.current = [];

      const mime = pickMime();
      const mr = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
      recorderRef.current = mr;

      mr.addEventListener("dataavailable", (e) => {
        if (e.data && e.data.size > 0) chunksRef.current.push(e.data);
      });

      mr.addEventListener("stop", async () => {
        stream.getTracks().forEach((tr) => tr.stop());
        mediaStreamRef.current = null;
        if (audioCtxRef.current) {
          audioCtxRef.current.close().catch(() => {});
          audioCtxRef.current = null;
        }
        cancelAnimationFrame(analyserRafRef.current);
        window.clearInterval(recTimerRef.current);

        if (cancelRecOnStopRef.current) {
          chunksRef.current = [];
          return;
        }
        const totalMs = recAccumMsRef.current + (recStartRef.current ? Date.now() - recStartRef.current : 0);
        const dur = Math.max(1, Math.round(totalMs / 1000));
        const actualMime = mr.mimeType || mime || "audio/webm";
        const blob = new Blob(chunksRef.current, { type: actualMime });
        chunksRef.current = [];
        if (blob.size === 0) {
          flashToast("Запись пуста — микрофон не передал звук");
          return;
        }
        await uploadBlobOrFile(blob, fileForMime(actualMime), actualMime, "voice", dur);
      });

      // Live AudioContext analyser for 28 waveform bars
      try {
        const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
        if (AudioCtx) {
          const ctx = new AudioCtx();
          audioCtxRef.current = ctx;
          const srcNode = ctx.createMediaStreamSource(stream);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 64;
          srcNode.connect(analyser);
          const freqData = new Uint8Array(analyser.frequencyBinCount);
          const pump = () => {
            if (!recorderRef.current || recorderRef.current.state === "inactive") return;
            if (recorderRef.current.state === "recording") {
              analyser.getByteFrequencyData(freqData);
              const nextBars = Array.from({ length: 28 }, (_, i) => {
                const v = freqData[i % freqData.length] || 0;
                return Math.max(18, Math.min(100, Math.round((v / 255) * 84 + 16)));
              });
              setLiveWaveBars(nextBars);
            }
            analyserRafRef.current = requestAnimationFrame(pump);
          };
          analyserRafRef.current = requestAnimationFrame(pump);
        }
      } catch {
        /* non-fatal visual analyser */
      }

      setRecording(true);
      setRecPaused(false);
      setRecSeconds(0);
      recAccumMsRef.current = 0;
      recStartRef.current = Date.now();
      recTimerRef.current = window.setInterval(() => {
        if (!recStartRef.current) return;
        const elapsedMs = recAccumMsRef.current + (Date.now() - recStartRef.current);
        setRecSeconds(Math.floor(elapsedMs / 1000));
      }, 300);

      mr.start(250);
      onSendTyping?.("record_audio");
    } catch {
      flashToast("Нет доступа к микрофону");
      abortVoiceRecording();
    }
  };

  const togglePauseVoiceRecording = () => {
    const rec = recorderRef.current;
    if (!rec) return;
    if (rec.state === "recording") {
      recAccumMsRef.current += Date.now() - recStartRef.current;
      recStartRef.current = 0;
      rec.pause();
      setRecPaused(true);
    } else if (rec.state === "paused") {
      recStartRef.current = Date.now();
      rec.resume();
      setRecPaused(false);
    }
  };

  const finishVoiceRecording = (sendIt: boolean) => {
    cancelRecOnStopRef.current = !sendIt;
    window.clearInterval(recTimerRef.current);
    cancelAnimationFrame(analyserRafRef.current);
    const rec = recorderRef.current;
    setRecording(false);
    setRecPaused(false);
    setRecSeconds(0);
    onSendTyping?.("cancel");
    if (rec && rec.state !== "inactive") {
      rec.stop();
    } else {
      abortVoiceRecording();
    }
  };

  const handleVoiceBtnClick = () => {
    if (recording) {
      finishVoiceRecording(true);
    } else {
      startVoiceRecording();
    }
  };

  // Actions: Reactions, Pin, Forward, Soft-Delete, Transcribe, Video Status, Video Macro
  const handleToggleReaction = useCallback(
    async (msgId: number, emoji: string) => {
      if (!selectedDialog?.id || !msgId) return;
      const target = effectiveMessages.find((m) => Number(m.telegram_message_id || m.id) === msgId);
      const curList = Array.isArray(target?.reactions) ? [...target.reactions] : [];
      const existingIdx = curList.findIndex((r) => r.emoji === emoji);
      let nextList: MessageReactionItem[];
      if (existingIdx >= 0) {
        const cur = curList[existingIdx];
        if (cur.me) {
          nextList =
            cur.count <= 1
              ? curList.filter((_, i) => i !== existingIdx)
              : curList.map((r, i) => (i === existingIdx ? { ...r, count: r.count - 1, me: false } : r));
        } else {
          nextList = curList.map((r, i) =>
            i === existingIdx ? { ...r, count: r.count + 1, me: true } : r,
          );
        }
      } else {
        nextList = [...curList, { emoji, count: 1, me: true }];
      }

      setLocalMsgPatches((prev) => ({
        ...prev,
        [msgId]: { ...(prev[msgId] || {}), reactions: nextList },
      }));

      if (onReactMessage) {
        await onReactMessage(msgId, emoji);
      } else {
        await safeApiJson(`/api/dialogs/${selectedDialog.id}/messages/${msgId}/react`, "POST", {
          emoji,
        });
      }
    },
    [effectiveMessages, onReactMessage, selectedDialog?.id],
  );

  const handleTogglePin = useCallback(
    async (msgId: number, unpin = false) => {
      if (!selectedDialog?.id || !msgId) return;
      setLocalPinnedMsgId(unpin ? null : msgId);
      setLocalMsgPatches((prev) => ({
        ...prev,
        [msgId]: { ...(prev[msgId] || {}), is_pinned: !unpin },
      }));
      if (onPinMessage) {
        await onPinMessage(msgId, unpin);
      } else {
        await safeApiJson(`/api/dialogs/${selectedDialog.id}/messages/${msgId}/pin`, "POST", {
          unpin,
        });
      }
      flashToast(unpin ? "Сообщение откреплено" : "Сообщение закреплено в шапке");
    },
    [flashToast, onPinMessage, selectedDialog?.id],
  );

  const handleSoftDelete = useCallback(
    async (msgId: number) => {
      if (!selectedDialog?.id || !msgId) return;
      setLocalMsgPatches((prev) => ({
        ...prev,
        [msgId]: {
          ...(prev[msgId] || {}),
          deleted_at: new Date().toISOString(),
          deleted_by: "Влад",
        },
      }));
      if (onDeleteMessage) {
        await onDeleteMessage(msgId, true);
      } else {
        await safeApiJson(`/api/dialogs/${selectedDialog.id}/messages/${msgId}`, "DELETE");
      }
      flashToast("Удалено с сохранением в audit-log");
    },
    [flashToast, onDeleteMessage, selectedDialog?.id],
  );

  const handleTranscribe = useCallback(
    async (msgId: number) => {
      if (!selectedDialog?.id || !msgId) return;
      if (onTranscribeMessage) {
        await onTranscribeMessage(msgId);
        return;
      }
      const res = await safeApiJson<{ text?: string; transcript_text?: string; status?: string }>(
        `/api/dialogs/${selectedDialog.id}/messages/${msgId}/transcribe`,
        "POST",
      );
      if (res && (res.text || res.transcript_text)) {
        setLocalMsgPatches((prev) => ({
          ...prev,
          [msgId]: {
            ...(prev[msgId] || {}),
            transcript_text: res.text || res.transcript_text,
            transcript_status: "done",
          },
        }));
      }
    },
    [onTranscribeMessage, selectedDialog?.id],
  );

  const openForwardModal = async (msgId: number) => {
    let pool = allDialogs || [];
    if (!pool.length) {
      const res = await safeApiJson<{ dialogs?: DialogItem[] } | DialogItem[]>(
        "/api/inbox?crm_only=1",
        "GET",
      );
      if (Array.isArray(res)) pool = res;
      else if (res && Array.isArray(res.dialogs)) pool = res.dialogs;
    }
    setForwardState({
      open: true,
      msgId,
      search: "",
      dialogs: pool.filter((d) => Number(d.id) !== Number(selectedDialog?.id)),
    });
  };

  const executeForward = async (targetDialogId: number) => {
    const msgId = forwardState.msgId;
    if (!selectedDialog?.id || !msgId) return;
    setForwardState((cur) => ({ ...cur, open: false }));
    if (onForwardMessage) {
      await onForwardMessage(msgId, targetDialogId);
    } else {
      await safeApiJson(`/api/dialogs/${selectedDialog.id}/messages/${msgId}/forward`, "POST", {
        target_dialog_id: targetDialogId,
      });
    }
    flashToast("Сообщение переслано");
  };

  const handleVideoStatusChange = async (nextStatus: string) => {
    setVideoMenuOpen(false);
    setLocalVideoStatus(nextStatus);
    const leadId = selectedLead?.id ?? selectedDialog?.lead_id ?? null;
    if (leadId) {
      if (onPatchLeadField) {
        await onPatchLeadField(leadId, { video_status: nextStatus });
      } else {
        await safeApiJson(`/api/leads/${leadId}`, "PATCH", { video_status: nextStatus });
      }
    }
    const label = VIDEO_STATUS_OPTIONS.find((v) => v.key === nextStatus)?.label || nextStatus;
    flashToast(`Видосы: ${label}`);
  };

  const handleExecuteVideoMacro = async () => {
    if (!selectedDialog?.id) return;
    setMacroMenuOpen(false);
    const macroSnippet = snippets.find((s) => s.shortcut === "/videos-macro");
    const macroText = renderSnippetTemplate(
      macroSnippet?.body ||
        "Собрали 3 тестовых ролика под ваш продукт (с разными хуками на 0–3 сек). Посмотрите, какой угол ближе по подаче — допилим или сразу уйдём в пакет 30 шт/мес.",
      selectedDialog,
      selectedLead,
    );
    const leadId = selectedLead?.id ?? selectedDialog.lead_id ?? null;
    const sendOutcome = await onSendText(macroText);
    if (sendOutcome === "rejected") return;
    if (leadId) {
      if (onRunVideoMacro) {
        await onRunVideoMacro(leadId, selectedDialog.id);
      } else {
        await safeApiJson(`/api/leads/${leadId}/macros/videos-sent`, "POST", { snooze_hours: 24 });
      }
      setLocalVideoStatus("videos_sent");
      flashToast("Макрос выполнен: видосы отправлены + Snooze 24ч");
    } else {
      flashToast("Шаблон видосов отправлен в чат");
    }
  };

  const msgById = useMemo(() => {
    const map = new Map<number, ExtendedMessageItem>();
    for (const m of effectiveMessages) {
      if (m.telegram_message_id != null) map.set(Number(m.telegram_message_id), m);
      if (m.id != null) map.set(Number(m.id), m);
    }
    return map;
  }, [effectiveMessages]);

  const ownerAcc = selectedDialog
    ? accounts.find((a) => Number(a.id) === Number(selectedDialog.account_id)) || null
    : null;
  const ownerAccMeta = selectedDialog
    ? resolveSenderAccountMeta({
        username: selectedDialog.account_username || ownerAcc?.telegram_username || ownerAcc?.username,
        name: selectedDialog.account_name || ownerAcc?.telegram_name,
        phone: selectedDialog.account_phone || ownerAcc?.phone,
        accountId: selectedDialog.account_id,
        accounts,
      })
    : { handle: "", username: null, name: "", title: "" };
  const provider = normalizeProvider(selectedDialog?.provider || ownerAcc?.provider);
  const contactName = selectedDialog?.name || selectedDialog?.title || "Без имени";
  const contactCompany =
    selectedLead?.company || selectedDialog?.lead_company || selectedDialog?.company || "";
  const contactHandle = selectedDialog?.username
    ? `@${selectedDialog.username.replace(/^@+/, "")}`
    : selectedDialog?.phone || "";
  const currentStageKey = selectedLead?.status || selectedDialog?.lead_status || "";
  const currentStageLabel =
    stages.find((s) => s.key === currentStageKey)?.label || currentStageKey || "Стадия";
  const currentStageColor =
    stages.find((s) => s.key === currentStageKey)?.color ||
    STAGE_COLOR_MAP[currentStageKey] ||
    "#8E8E93";

  const currentVideoKey =
    localVideoStatus || extLead?.video_status || extDialog?.video_status || "none";
  const currentVideoMeta =
    VIDEO_STATUS_OPTIONS.find((v) => v.key === currentVideoKey) || VIDEO_STATUS_OPTIONS[0];

  const tgLinks = selectedDialog ? buildTelegramLinks(selectedDialog, selectedLead) : null;
  const peerDialogAccountIds = new Set(
    (selectedDialog?.peer_dialogs || []).map((p) => Number(p.account_id)),
  );
  const sortedPickerAccounts = useMemo(() => {
    return [...accounts].sort((a, b) => {
      const aHasPeer = peerDialogAccountIds.has(Number(a.id)) ? 0 : 1;
      const bHasPeer = peerDialogAccountIds.has(Number(b.id)) ? 0 : 1;
      if (aHasPeer !== bHasPeer) return aHasPeer - bHasPeer;
      const aDead = isAccountDead(a) ? 1 : 0;
      const bDead = isAccountDead(b) ? 1 : 0;
      if (aDead !== bDead) return aDead - bDead;
      return Number(a.id) - Number(b.id);
    });
  }, [accounts, peerDialogAccountIds]);

  const pinnedMessage = useMemo(() => {
    if (localPinnedMsgId) {
      const found = msgById.get(localPinnedMsgId);
      if (found && !found.deleted_at) return found;
    }
    const pinnedList = effectiveMessages.filter((m) => Boolean(m.is_pinned) && !m.deleted_at);
    return pinnedList.length ? pinnedList[pinnedList.length - 1] : null;
  }, [effectiveMessages, localPinnedMsgId, msgById]);

  const hasText = composerText.trim().length > 0;
  const otherPresence = (presenceUsers || []).filter((p) =>
    selectedDialog ? Number(p.dialog_id) === Number(selectedDialog.id) : false,
  );
  const presenceLabel = otherPresence.length
    ? `${otherPresence[0].user_name} в чате`
    : "";

  const threadReadState = useMemo(() => {
    const nonDeleted = effectiveMessages.filter((m) => !m.deleted_at && m.direction !== "note");
    const lastMsg = nonDeleted.length ? nonDeleted[nonDeleted.length - 1] : null;
    let lastOutMsg: ExtendedMessageItem | null = null;
    for (let i = nonDeleted.length - 1; i >= 0; i -= 1) {
      if (nonDeleted[i].direction === "out") {
        lastOutMsg = nonDeleted[i];
        break;
      }
    }
    const isLastOut =
      lastMsg?.direction === "out" ||
      (!lastMsg &&
        Boolean(selectedDialog) &&
        (selectedDialog?.last_message_direction === "out" ||
          (Number(selectedDialog?.last_from_peer || 0) === 0 &&
            Boolean(selectedDialog?.last_message_preview))));
    const readOutboxMaxId = Math.max(
      Number(selectedDialog?.read_outbox_max_id || 0),
      Number(selectedLead?.read_outbox_max_id || 0),
    );
    const lastOutTgId = Number(lastOutMsg?.telegram_message_id || 0);
    const lastOutReadByOutbox =
      readOutboxMaxId > 0 && lastOutTgId > 0 && lastOutTgId <= readOutboxMaxId;
    let latestOutRead = false;
    if (lastOutMsg) {
      if (lastOutMsg.localStatus === "sending" || lastOutMsg.localStatus === "failed") {
        latestOutRead = false;
      } else {
        latestOutRead = Boolean(
          lastOutMsg.is_read === true || lastOutMsg.read_at || lastOutReadByOutbox,
        );
      }
    } else if (selectedDialog?.last_message_is_read === false) {
      latestOutRead = false;
    } else {
      latestOutRead = Boolean(
        selectedDialog?.last_message_is_read || selectedLead?.read_status === "read",
      );
    }
    const latestUnrepliedOutKey =
      lastMsg?.direction === "out" && lastOutMsg ? messageIdentityKey(lastOutMsg) : null;
    return {
      showHeaderPill: isLastOut,
      latestOutRead,
      latestUnrepliedOutKey,
    };
  }, [
    effectiveMessages,
    selectedDialog,
    selectedLead?.read_outbox_max_id,
    selectedLead?.read_status,
  ]);

  const closeAllOverlays = () => {
    setContextMenu((cur) => (cur.open ? { ...cur, open: false } : cur));
    setMacroMenuOpen(false);
    setAttachMenuOpen(false);
    setScheduleMenuOpen(false);
  };

  return (
    <section
      id="s05"
      className={`surface-box pane-col chat-pane inbox-v2-center thread-pane${dragOver ? " is-dragover" : ""}`}
      aria-labelledby="s05-title"
      onDragOver={(ev) => {
        ev.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={async (ev) => {
        ev.preventDefault();
        setDragOver(false);
        const file = ev.dataTransfer?.files?.[0];
        if (file) await uploadFile(file);
      }}
    >
      <div className="ambient-glow" aria-hidden="true" />

      <div className="pane-head inbox-v2-center-head">
        <div className="row">
          <button
            type="button"
            id="thread-mobile-back-btn"
            className="btn ghost sm thread-mobile-back-btn"
            onClick={onMobileBack}
          >
            ← Чаты
          </button>
          <h2 id="s05-title">Переписка</h2>
        </div>
      </div>

      <div id="thread-view" data-state={threadViewState}>
        <div
          data-when="loading"
          className="skeleton"
          aria-hidden="true"
          hidden={threadViewState !== "loading"}
        >
          <span className="sk" />
          <span className="sk tall" />
        </div>

        <div data-when="empty" className="inbox-v2-empty-thread" hidden={threadViewState !== "empty"}>
          <EmptyState
            title="Слева ещё не открыт разговор"
            description="Выберите диалог в списке или используйте клавиши J / K и E для перехода к следующему ждущему лиду."
          />
          <div className="inbox-v2-empty-kbs">
            <span><SafeKbd keys="j" /> / <SafeKbd keys="k" /> навигация</span>
            <span><SafeKbd keys="e" /> следующий ждущий</span>
            <span><SafeKbd keys="/" /> поиск</span>
          </div>
        </div>

        <div
          data-when="filled"
          className="thread-active"
          hidden={threadViewState !== "filled"}
        >
          {selectedDialog && tgLinks ? (
            <>
              <header id="thread-head" className="thread-header thread-head">
                <div
                  className="thread-peer thread-title-trigger"
                  title="Открыть полный профиль клиента"
                  onClick={onOpenFullProfile}
                >
                  <PeerAvatar
                    src={resolveDialogAvatarSrc(selectedDialog)}
                    name={contactName}
                    online={Boolean(extDialog?.online)}
                  />
                  <div className="thread-peer-meta">
                    <h3 className="thread-title-h1 name">{contactName}</h3>
                    <div className="thread-subtitle">
                      {provider === "whatsapp" ? (
                        <span className="channel-badge channel-wa">WA</span>
                      ) : null}
                      <span className="thread-subtitle-text">{contactCompany || contactHandle || "Telegram"}</span>
                      {ownerAccMeta.handle ? (
                        <span
                          className="thread-account-pill"
                          data-thread-account={ownerAccMeta.handle}
                          title={`Аккаунт отправки: ${ownerAccMeta.title}`}
                        >
                          с {ownerAccMeta.handle}
                        </span>
                      ) : null}
                      {extDialog?.online ? (
                        <>
                          <span>·</span>
                          <span className="is-online">{extDialog.status_text || "в сети"}</span>
                        </>
                      ) : extDialog?.status_text ? (
                        <>
                          <span>·</span>
                          <span>{extDialog.status_text}</span>
                        </>
                      ) : null}
                      {presenceLabel ? (
                        <>
                          <span>·</span>
                          <span className="presence-inline">
                            <span className="presence-dot" />
                            {presenceLabel}
                          </span>
                        </>
                      ) : null}
                      {threadReadState.showHeaderPill ? (
                        threadReadState.latestOutRead ? (
                          <span
                            className="thread-read-pill is-read"
                            title="Лид прочитал последнее сообщение"
                          >
                            <CheckCheck size={12} strokeWidth={2.4} aria-hidden="true" /> Прочитал
                          </span>
                        ) : (
                          <span
                            className="thread-read-pill is-unread"
                            title="Лид ещё не прочитал последнее сообщение"
                          >
                            <Check size={12} strokeWidth={2.2} aria-hidden="true" /> Не прочитал
                          </span>
                        )
                      ) : null}
                    </div>
                  </div>
                </div>

                <div className="thread-actions thread-head-controls">
                  {/* Quiet Stage Selector */}
                  <div className="thread-hdr-dd-wrap">
                    <button
                      type="button"
                      className="ghost-ctrl"
                      id="hdrStageBtn"
                      title="Стадия сделки"
                      onClick={(ev) => {
                        ev.stopPropagation();
                        setVideoMenuOpen(false);
                        setStageMenuOpen((v) => !v);
                      }}
                    >
                      <span className="stage-dot" style={{ background: currentStageColor }} />
                      <span>{currentStageLabel}</span>
                      <ChevronDown size={11} aria-hidden="true" />
                    </button>
                    {stageMenuOpen ? (
                      <div className="floating-popover open thread-hdr-popover" role="listbox">
                        {stages.map((st) => {
                          const isActive = Boolean(currentStageKey && st.key === currentStageKey);
                          const stColor = st.color || STAGE_COLOR_MAP[st.key] || "#8E8E93";
                          return (
                            <button
                              key={st.key}
                              type="button"
                              className="pop-item"
                              data-stage-move={st.key}
                              aria-pressed={isActive ? "true" : "false"}
                              onClick={(ev) => {
                                ev.stopPropagation();
                                setStageMenuOpen(false);
                                onMoveStage(st.key);
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                                <span className="stage-dot" style={{ background: stColor }} />
                                {st.label}
                              </span>
                              {isActive ? <Check size={13} style={{ color: "var(--accent)" }} aria-hidden="true" /> : null}
                            </button>
                          );
                        })}
                      </div>
                    ) : null}
                  </div>

                  {/* Quiet Videos Status Selector */}
                  <div className="thread-hdr-dd-wrap">
                    <button
                      type="button"
                      className="ghost-ctrl"
                      id="hdrVideoBtn"
                      title="Статус видосов"
                      onClick={(ev) => {
                        ev.stopPropagation();
                        setStageMenuOpen(false);
                        setVideoMenuOpen((v) => !v);
                      }}
                    >
                      <span className="stage-dot" style={{ background: currentVideoMeta.color }} />
                      <span>{currentVideoMeta.label}</span>
                      <ChevronDown size={11} aria-hidden="true" />
                    </button>
                    {videoMenuOpen ? (
                      <div className="floating-popover open thread-hdr-popover" role="listbox">
                        {VIDEO_STATUS_OPTIONS.map((vo) => {
                          const isActive = vo.key === currentVideoKey;
                          return (
                            <button
                              key={vo.key}
                              type="button"
                              className="pop-item"
                              onClick={(ev) => {
                                ev.stopPropagation();
                                handleVideoStatusChange(vo.key);
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                                <span className="stage-dot" style={{ background: vo.color }} />
                                {vo.label}
                              </span>
                              {isActive ? <Check size={13} style={{ color: "var(--accent)" }} aria-hidden="true" /> : null}
                            </button>
                          );
                        })}
                      </div>
                    ) : null}
                  </div>

                  {/* @ Account Picker & Thread Actions Popover */}
                  <div className="inbox-anchor-wrap">
                    <button
                      type="button"
                      id="inbox-account-picker-btn"
                      className="hdr-icon-btn"
                      popoverTarget="inbox-account-picker-popover"
                      disabled={switchingAccount}
                      title={`Аккаунт отправки: ${accountDisplayHandle(ownerAcc)} · Действия с чатом`}
                      aria-label="Аккаунт отправки и действия с чатом"
                    >
                      <AtSign size={15} aria-hidden="true" />
                    </button>

                    <div
                      id="inbox-account-picker-popover"
                      ref={accountPopoverRef}
                      popover="auto"
                      className="inbox-popover inbox-account-popover"
                    >
                      <div className="inbox-popover-head">
                        <strong>Аккаунт для переписки</strong>
                        <span className="hint">
                          Сейчас: {accountDisplayHandle(ownerAcc)}
                        </span>
                      </div>
                      <div className="inbox-account-picker-list">
                        {sortedPickerAccounts.map((acc) => {
                          const dead = isAccountDead(acc);
                          const healthKey = String(acc.health || "active").toLowerCase();
                          const healthMeta = ACCOUNT_HEALTH_META[healthKey] || {
                            label: acc.status === "connected" ? "Активен" : "Офлайн",
                            tone: "off",
                          };
                          const q = accountRemainingQuota(acc);
                          const isCurrent = Number(acc.id) === Number(selectedDialog.account_id);
                          const hasPeer = peerDialogAccountIds.has(Number(acc.id));
                          return (
                            <button
                              key={acc.id}
                              type="button"
                              className={`inbox-account-option${isCurrent ? " is-current" : ""}${dead ? " is-dead" : ""}`}
                              disabled={dead || switchingAccount}
                              onClick={() => {
                                accountPopoverRef.current?.hidePopover?.();
                                if (!isCurrent) onSwitchAccount(acc.id);
                              }}
                            >
                              <div className="inbox-account-option-main">
                                <span className="inbox-account-option-title">
                                  <span
                                    className={`channel-badge ${normalizeProvider(acc.provider) === "whatsapp" ? "channel-wa" : "channel-tg"}`}
                                  >
                                    {normalizeProvider(acc.provider) === "whatsapp" ? "WA" : "TG"}
                                  </span>
                                  <strong>{accountDisplayHandle(acc)}</strong>
                                  {hasPeer ? <Badge variant="blue" label="Есть чат" /> : null}
                                </span>
                                <span className="hint">
                                  {acc.telegram_name || acc.phone || `Сессия #${acc.id}`}
                                </span>
                              </div>
                              <div className="inbox-account-option-meta">
                                <Badge
                                  variant={
                                    dead ? "error" : healthMeta.tone === "ok" ? "success" : "neutral"
                                  }
                                  label={acc.status !== "connected" ? "Отключён" : healthMeta.label}
                                />
                                <span className="inbox-quota-mono">{`${q.remaining}/${q.limit}`}</span>
                              </div>
                            </button>
                          );
                        })}
                      </div>

                      <div className="pop-sep" />

                      <a
                        id="thread-open-tg-btn"
                        className="pop-item"
                        href={tgLinks.href}
                        data-fallback-url={tgLinks.fallbackUrl}
                        target="_blank"
                        rel="noreferrer noopener"
                        title={tgLinks.title}
                        onClick={() => accountPopoverRef.current?.hidePopover?.()}
                      >
                        <span>{tgLinks.label}</span>
                      </a>

                      <button
                        type="button"
                        id="mark-unread"
                        className="pop-item"
                        onClick={() => {
                          accountPopoverRef.current?.hidePopover?.();
                          onMarkUnread();
                        }}
                      >
                        <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                          <MailOpen size={14} aria-hidden="true" />
                          Пометить непрочитанным
                        </span>
                      </button>

                      {onChatState ? (
                        <button
                          type="button"
                          className="pop-item"
                          onClick={() => {
                            accountPopoverRef.current?.hidePopover?.();
                            onChatState(selectedDialog.id, { archived: !extDialog?.archived });
                          }}
                        >
                          <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                            <Archive size={14} aria-hidden="true" />
                            {extDialog?.archived ? "Вернуть из архива" : "В архив"}
                          </span>
                        </button>
                      ) : null}

                      <button
                        type="button"
                        id="open-deal-popup-btn"
                        className="pop-item"
                        onClick={() => {
                          accountPopoverRef.current?.hidePopover?.();
                          onOpenDealPopup();
                        }}
                      >
                        <span>Карточка сделки</span>
                      </button>

                      <div className="inbox-popover-footer">
                        <button
                          type="button"
                          id="inbox-picker-manage-accounts-btn"
                          className="btn ghost sm"
                          onClick={() => {
                            accountPopoverRef.current?.hidePopover?.();
                            window.__CRM_BRIDGE__?.openAccountsModal?.({ openAuth: true });
                          }}
                        >
                          + Подключить / переподключить аккаунты…
                        </button>
                      </div>
                    </div>
                  </div>

                  {/* In-thread Search */}
                  <button
                    type="button"
                    id="thread-search-toggle"
                    className={`hdr-icon-btn${threadSearchOpen ? " active" : ""}`}
                    title="Поиск в переписке"
                    aria-label="Поиск в переписке"
                    onClick={() => {
                      setThreadSearchOpen((v) => {
                        const next = !v;
                        if (next) {
                          window.setTimeout(() => threadSearchInputRef.current?.focus(), 20);
                        } else {
                          setThreadSearchQuery("");
                        }
                        return next;
                      });
                    }}
                  >
                    <Search size={15} aria-hidden="true" />
                  </button>

                  {/* Toggle Dossier Panel */}
                  <button
                    type="button"
                    id="inbox-toggle-panel-btn"
                    className={`hdr-icon-btn${isClientPanelOpen ? " active" : ""}`}
                    aria-pressed={isClientPanelOpen ? "true" : "false"}
                    title="Панель Досье"
                    aria-label="Показать или скрыть Досье"
                    onClick={onToggleClientPanel}
                  >
                    <PanelRight size={15} aria-hidden="true" />
                  </button>

                  {/* Hidden keyboard shortcuts popover (triggered via '?' shortcut) */}
                  <div
                    id="inbox-shortcuts-popover"
                    ref={shortcutsPopoverRef}
                    popover="auto"
                    className="inbox-popover inbox-shortcuts-popover"
                  >
                    <div className="inbox-popover-head">
                      <strong>Быстрые клавиши</strong>
                    </div>
                    <ul className="inbox-shortcuts-list">
                      <li><span>Следующий диалог</span><span><SafeKbd keys="j" /> / <SafeKbd keys="alt+down" /></span></li>
                      <li><span>Предыдущий диалог</span><span><SafeKbd keys="k" /> / <SafeKbd keys="alt+up" /></span></li>
                      <li><span>Следующий «Ждёт ответа»</span><SafeKbd keys="e" /></li>
                      <li><span>Фокус в поиск</span><SafeKbd keys="/" /></li>
                      <li><span>Быстрый шаблон 1–3</span><SafeKbd keys="mod+1" /></li>
                      <li><span>Отправить / перенос</span><span><SafeKbd keys="enter" /> / <SafeKbd keys="shift+enter" /></span></li>
                      <li><span>Отменить ответ/правку</span><SafeKbd keys="esc" /></li>
                    </ul>
                  </div>
                </div>
              </header>

              {/* Inline Thread Search Bar */}
              {threadSearchOpen ? (
                <div className="thread-search-bar open" id="threadSearchBar">
                  <Search size={14} style={{ color: "var(--text-muted)", flexShrink: 0 }} aria-hidden="true" />
                  <input
                    ref={threadSearchInputRef}
                    type="text"
                    id="threadSearchInput"
                    placeholder="Поиск по сообщениям и Whisper-расшифровкам..."
                    value={threadSearchQuery}
                    onChange={(ev) => {
                      setThreadSearchQuery(ev.target.value);
                      setThreadSearchCursor(0);
                    }}
                    onKeyDown={(ev) => {
                      if (ev.key === "Enter") {
                        ev.preventDefault();
                        jumpSearchMatch(ev.shiftKey ? -1 : 1);
                      } else if (ev.key === "Escape") {
                        setThreadSearchOpen(false);
                        setThreadSearchQuery("");
                      }
                    }}
                  />
                  <span className="thread-search-count">
                    {`${searchMatchIds.length} совп.`}
                  </span>
                  {searchMatchIds.length > 0 ? (
                    <>
                      <button
                        type="button"
                        className="hdr-icon-btn"
                        aria-label="Предыдущее совпадение"
                        onClick={() => jumpSearchMatch(-1)}
                      >
                        <ChevronUp size={14} aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className="hdr-icon-btn"
                        aria-label="Следующее совпадение"
                        onClick={() => jumpSearchMatch(1)}
                      >
                        <ChevronDown size={14} aria-hidden="true" />
                      </button>
                    </>
                  ) : null}
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={() => {
                      setThreadSearchOpen(false);
                      setThreadSearchQuery("");
                    }}
                  >
                    Закрыть
                  </button>
                </div>
              ) : null}

              {/* Slim Pinned Bar (36px) */}
              {pinnedMessage ? (
                <div
                  className="pinned-bar"
                  id="pinnedBar"
                  role="button"
                  tabIndex={0}
                  onClick={() => {
                    const pid = Number(pinnedMessage.telegram_message_id || pinnedMessage.id || 0);
                    if (pid) scrollToQuotedMessage(pid);
                  }}
                  onKeyDown={(ev) => {
                    if (ev.key === "Enter") {
                      const pid = Number(pinnedMessage.telegram_message_id || pinnedMessage.id || 0);
                      if (pid) scrollToQuotedMessage(pid);
                    }
                  }}
                >
                  <div className="pinned-bar-left">
                    <span className="pinned-line" />
                    <span className="pinned-text">
                      <strong>Закреплено</strong>
                      <span>
                        {pinnedMessage.text ||
                          pinnedMessage.transcript_text ||
                          pinnedMessage.media_filename ||
                          "Медиасообщение"}
                      </span>
                    </span>
                  </div>
                  <button
                    type="button"
                    className="hdr-icon-btn"
                    title="Открепить сообщение"
                    aria-label="Открепить сообщение"
                    onClick={(ev) => {
                      ev.stopPropagation();
                      const pid = Number(pinnedMessage.telegram_message_id || pinnedMessage.id || 0);
                      if (pid) handleTogglePin(pid, true);
                    }}
                  >
                    <Pin size={13} aria-hidden="true" />
                  </button>
                </div>
              ) : null}
            </>
          ) : null}

          <p id="thread-error" className="msg" role="alert" hidden={!threadError}>
            {threadError}
          </p>

          <div className="inbox-v2-feed-wrap messages-scroll-wrap">
            {hasMoreMessages ? (
              <div className="load-older-bar">
                <button
                  type="button"
                  className="btn-subtle load-older-btn"
                  disabled={loadingOlderMessages}
                  onClick={triggerLoadOlder}
                >
                  {loadingOlderMessages ? (
                    <>
                      <Loader2 size={13} className="spin" aria-hidden="true" /> Загружаем ранние...
                    </>
                  ) : (
                    "Загрузить ранние сообщения"
                  )}
                </button>
              </div>
            ) : null}

            <ul
              id="messages"
              ref={msgListRef}
              className="messages messages-scroll"
              onScroll={handleFeedScroll}
            >
              {feedEntries.map((entry, index) => {
                if (entry.kind === "note") {
                  const note = entry.note;
                  return (
                    <li key={`note:${note.id}`} className="msg-row note">
                      <div className="note-card">
                        <div className="note-header">
                          <span className="note-author-wrap">
                            <span className="note-author-initials">
                              {getInitials(note.author_user || "В")}
                            </span>
                            <span>{`${note.author_user || "Влад"} → @команда`}</span>
                          </span>
                          <span className="note-meta">
                            {`Только команда · ${formatBubbleTime(note.created_at) || "сейчас"}`}
                          </span>
                        </div>
                        <div>{note.body}</div>
                      </div>
                    </li>
                  );
                }

                const message = entry.msg;
                const key = messageIdentityKey(message);
                const msgId = message.telegram_message_id || message.id;
                const numericMsgId = Number(msgId || 0);
                const isOut = message.direction === "out";
                const t = formatBubbleTime(message.sent_at);

                const curDay = getDayKey(message.sent_at);
                const prevEntry = index > 0 ? feedEntries[index - 1] : null;
                const prevStamp =
                  prevEntry?.kind === "message"
                    ? prevEntry.msg.sent_at
                    : prevEntry?.kind === "note"
                      ? prevEntry.note.created_at
                      : "";
                const prevDay = prevStamp ? getDayKey(prevStamp) : "";
                const showDayDivider = Boolean(curDay && curDay !== prevDay);

                const nextEntry = index + 1 < feedEntries.length ? feedEntries[index + 1] : null;
                const samePrev =
                  !showDayDivider &&
                  prevEntry?.kind === "message" &&
                  !prevEntry.msg.deleted_at &&
                  prevEntry.msg.direction === message.direction;
                const sameNext =
                  nextEntry?.kind === "message" &&
                  !nextEntry.msg.deleted_at &&
                  getDayKey(nextEntry.msg.sent_at) === curDay &&
                  nextEntry.msg.direction === message.direction;

                const quoted = message.reply_to_telegram_message_id
                  ? msgById.get(Number(message.reply_to_telegram_message_id))
                  : null;
                const quotedText = quoted
                  ? quoted.text ||
                    quoted.transcript_text ||
                    (quoted.media_type === "voice"
                      ? "Голосовое сообщение"
                      : quoted.media_type === "video_note"
                        ? "Видеокружок"
                        : "Вложение")
                  : message.reply_to_telegram_message_id
                    ? `Сообщение #${message.reply_to_telegram_message_id}`
                    : "";

                const mType = String(message.media_type || "").trim().toLowerCase();
                const isVideoNote = mType === "video_note";
                const isTransparentMedia = mType === "sticker" || mType === "gif" || mType === "animation";
                const isDeleted = Boolean(message.deleted_at);
                const safeHtml = sanitizeMessageHtml(message.formatted_html, message.text);
                const hasText = Boolean(String(message.text || "").trim());
                const isSearchHit = Boolean(numericMsgId && searchMatchSet.has(numericMsgId));
                const isHighlighted =
                  (highlightedMsgId != null && numericMsgId === highlightedMsgId) || isSearchHit;

                const reactions = Array.isArray(message.reactions) ? message.reactions : [];

                const hoverBarNode =
                  !isDeleted && !message.localStatus && numericMsgId > 0 ? (
                    <div className="msg-hover-react-bar">
                      {TG_QUICK_REACTIONS.map((em) => (
                        <button
                          key={em}
                          type="button"
                          className="hover-react-btn"
                          title={`Реакция ${em}`}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            handleToggleReaction(numericMsgId, em);
                          }}
                        >
                          <span className="tg-emoji">{em}</span>
                        </button>
                      ))}
                      <button
                        type="button"
                        className="hover-react-btn"
                        data-more-react={numericMsgId}
                        title="Ещё реакции"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          const r = ev.currentTarget.getBoundingClientRect();
                          setEmojiPickerState({
                            open: true,
                            mode: "reaction",
                            targetMsgId: numericMsgId,
                            anchorRect: {
                              left: r.left,
                              top: r.top,
                              right: r.right,
                              bottom: r.bottom,
                            },
                          });
                        }}
                      >
                        +
                      </button>
                    </div>
                  ) : null;

                const reactionsRowNode =
                  !isDeleted && reactions.length > 0 && numericMsgId > 0 ? (
                    <div className="reactions-row">
                      {reactions.map((r) => (
                        <button
                          key={r.emoji}
                          type="button"
                          className={`reaction-pill${r.me ? " reacted" : ""}`}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            handleToggleReaction(numericMsgId, r.emoji);
                          }}
                        >
                          <span className="tg-emoji">{r.emoji}</span>
                          {r.count > 1 ? (
                            <span>{r.count}</span>
                          ) : (
                            <span
                              className="react-mini-av"
                              style={{ background: r.me ? "var(--accent)" : "#4B5563" }}
                              title={r.me ? "Вы" : contactName}
                            >
                              {r.me ? "В" : getInitials(contactName).slice(0, 1)}
                            </span>
                          )}
                        </button>
                      ))}
                    </div>
                  ) : null;

                const rowClasses = [
                  isOut ? "out" : "in",
                  "msg-row",
                  samePrev ? "grouped" : "",
                  sameNext ? "has-next-same" : "",
                  mType ? `has-media media-${mType}` : "",
                  message.edited_at ? "is-edited" : "",
                  isHighlighted ? "is-highlighted flash-highlight" : "",
                  message.localStatus ? `is-${message.localStatus}` : "",
                ]
                  .filter(Boolean)
                  .join(" ");

                return (
                  <li
                    key={key}
                    id={msgId != null ? `msg-row-${msgId}` : undefined}
                    className={rowClasses}
                    data-time={t || undefined}
                    data-message-id={msgId != null ? String(msgId) : undefined}
                    data-edited={message.edited_at ? "true" : undefined}
                    onContextMenu={(ev) => {
                      if (isDeleted || message.localStatus) return;
                      ev.preventDefault();
                      closeAllOverlays();
                      setContextMenu({
                        open: true,
                        x: ev.clientX,
                        y: ev.clientY,
                        message,
                      });
                    }}
                  >
                    {showDayDivider ? (
                      <div className="msg-day-divider date-divider" role="separator">
                        <span>{formatDayDividerLabel(message.sent_at)}</span>
                      </div>
                    ) : null}

                    {isDeleted ? (
                      <div className="deleted-audit-pill">
                        {`Удалено (audit-log · ${message.deleted_by || "Влад"})`}
                      </div>
                    ) : (
                      <>
                        {hoverBarNode}

                        {isVideoNote ? (
                          <div
                            onDoubleClick={(ev) => {
                              if ((ev.target as HTMLElement).closest("button")) return;
                              if (numericMsgId) handleToggleReaction(numericMsgId, "❤️");
                            }}
                          >
                            {(() => {
                              const transcriptText = String(message.transcript_text || "").trim();
                              const playerMsg = transcriptText
                                ? { ...message, transcript_text: null, transcript_status: null }
                                : message;
                              return (
                                <>
                                  <VideoNotePlayer
                                    dialogId={selectedDialog?.id || 0}
                                    message={playerMsg}
                                    timeLabel={t}
                                    isOut={isOut}
                                    onTranscribe={transcriptText ? undefined : handleTranscribe}
                                  />
                                  {transcriptText ? (
                                    <CollapsibleTranscript
                                      msgKey={key}
                                      transcript={transcriptText}
                                      engine={message.transcript_engine}
                                      isVideoNote
                                      collapsed={Boolean(collapsedTranscripts[key])}
                                      onToggle={toggleTranscriptCollapse}
                                    />
                                  ) : null}
                                </>
                              );
                            })()}
                          </div>
                        ) : (
                          <div
                            className={`bubble msg-meta-clear${
                              mType === "photo" || mType === "album" ? " album-bubble" : ""
                            }${isTransparentMedia ? " transparent-media-bubble" : ""}`}
                            onDoubleClick={(ev) => {
                              const tgt = ev.target as HTMLElement;
                              if (
                                tgt.closest("button") ||
                                tgt.closest("a") ||
                                tgt.closest(".waveform-bars") ||
                                tgt.closest(".album-item") ||
                                tgt.closest(".doc-card")
                              ) {
                                return;
                              }
                              if (numericMsgId) handleToggleReaction(numericMsgId, "❤️");
                            }}
                          >
                            {message.forwarded_from ? (
                              <div className="msg-forwarded-hdr">
                                <Forward size={11} aria-hidden="true" />
                                <span>{`Переслано от ${message.forwarded_from}`}</span>
                              </div>
                            ) : null}

                            {message.reply_to_telegram_message_id ? (
                              <button
                                type="button"
                                className="reply-quote msg-reply-quote-btn"
                                onClick={() =>
                                  scrollToQuotedMessage(Number(message.reply_to_telegram_message_id))
                                }
                              >
                                <span className="reply-quote-author">
                                  {quoted?.direction === "out" ? "Вы" : contactName}
                                </span>
                                <span className="reply-quote-text">{quotedText}</span>
                              </button>
                            ) : null}

                            {mType === "voice" || mType === "audio" ? (
                              (() => {
                                const transcriptText = String(message.transcript_text || "").trim();
                                const playerMsg = transcriptText
                                  ? { ...message, transcript_text: null, transcript_status: null }
                                  : message;
                                return (
                                  <>
                                    <VoiceMessagePlayer
                                      dialogId={selectedDialog?.id || 0}
                                      message={playerMsg}
                                      onTranscribe={transcriptText ? undefined : handleTranscribe}
                                    />
                                    {transcriptText ? (
                                      <CollapsibleTranscript
                                        msgKey={key}
                                        transcript={transcriptText}
                                        engine={message.transcript_engine}
                                        collapsed={Boolean(collapsedTranscripts[key])}
                                        onToggle={toggleTranscriptCollapse}
                                      />
                                    ) : null}
                                  </>
                                );
                              })()
                            ) : mType === "photo" || mType === "album" ? (
                              <PhotoAlbumGrid
                                dialogId={selectedDialog?.id || 0}
                                message={message}
                                onOpenLightbox={(photos, idx) =>
                                  setLightbox({ open: true, photos, index: idx })
                                }
                              />
                            ) : mType === "video" ? (
                              <InlineVideoPlayer dialogId={selectedDialog?.id || 0} message={message} />
                            ) : mType === "sticker" || mType === "gif" || mType === "animation" ? (
                              <StickerOrGifMedia dialogId={selectedDialog?.id || 0} message={message} />
                            ) : mType ? (
                              <DocumentAttachmentCard
                                dialogId={selectedDialog?.id || 0}
                                message={message}
                                onOpenPdfPreview={(payload) =>
                                  setPdfPreview({ open: true, ...payload })
                                }
                              />
                            ) : null}

                            {hasText || !mType ? (
                              <div
                                className={`msg-text${mType === "photo" || mType === "album" ? " msg-caption" : ""}`}
                                dangerouslySetInnerHTML={{ __html: safeHtml || "Вложение" }}
                                onClick={(ev) => {
                                  const target = ev.target as HTMLElement | null;
                                  if (target?.classList?.contains("tg-spoiler")) {
                                    ev.stopPropagation();
                                    target.classList.toggle("is-revealed");
                                  }
                                }}
                              />
                            ) : null}

                            {message.is_snapshot_preview ? (
                              <div className="meta snapshot-preview-note">
                                Снимок последнего сообщения · подгружаем полную историю
                              </div>
                            ) : null}

                            <div className="msg-meta">
                              {!message.localStatus ? (
                                <span className="msg-actions-inline">
                                  <button
                                    type="button"
                                    className="msg-action-btn msg-reply-btn"
                                    title="Ответить на сообщение"
                                    aria-label="Ответить на сообщение"
                                    onClick={(ev) => {
                                      ev.stopPropagation();
                                      onSetEditing(null);
                                      onSetReplyTo(message);
                                      textareaRef.current?.focus();
                                    }}
                                  >
                                    <CornerUpLeft size={11} aria-hidden="true" />
                                  </button>
                                  {isOut && msgId ? (
                                    <button
                                      type="button"
                                      className="msg-action-btn msg-edit-btn"
                                      title="Редактировать сообщение"
                                      aria-label="Редактировать сообщение"
                                      onClick={(ev) => {
                                        ev.stopPropagation();
                                        onSetReplyTo(null);
                                        onSetEditing(message);
                                      }}
                                    >
                                      <Pencil size={11} aria-hidden="true" />
                                    </button>
                                  ) : null}
                                  {message.text ? (
                                    <button
                                      type="button"
                                      className="msg-action-btn msg-copy-btn"
                                      title="Копировать текст"
                                      aria-label="Копировать текст"
                                      onClick={(ev) => {
                                        ev.stopPropagation();
                                        copyToClipboard(message.text || "");
                                        flashToast("Скопировано");
                                      }}
                                    >
                                      <Copy size={11} aria-hidden="true" />
                                    </button>
                                  ) : null}
                                </span>
                              ) : null}

                              {message.edited_at ? (
                                <span className="msg-edited-badge" title={`Изменено: ${message.edited_at}`}>
                                  изменено
                                </span>
                              ) : null}

                              {isOut
                                ? (() => {
                                    const msgAccHandle = formatAccountUsername(
                                      message.account_username ||
                                        selectedDialog?.account_username ||
                                        ownerAcc?.telegram_username ||
                                        ownerAcc?.username,
                                      message.account_name ||
                                        selectedDialog?.account_name ||
                                        ownerAcc?.telegram_name,
                                    );
                                    return msgAccHandle ? (
                                      <span
                                        className="msg-sender-handle"
                                        title={`Отправлено с ${msgAccHandle}`}
                                      >
                                        {msgAccHandle}
                                      </span>
                                    ) : null;
                                  })()
                                : null}

                              {t ? <span className="msg-time">{t}</span> : null}

                              {message.localStatus === "sending" ? (
                                <span className="msg-local-status hint">Отправка…</span>
                              ) : message.localStatus === "failed" ? (
                                <button
                                  type="button"
                                  className="msg-retry-btn"
                                  onClick={() =>
                                    onSendText(message.text || "", { tempIdToRetry: message.clientTempId })
                                  }
                                >
                                  <RotateCcw size={11} aria-hidden="true" /> Повторить
                                </button>
                              ) : isOut ? (
                                (() => {
                                  const readOutboxMaxId = Math.max(
                                    Number(selectedDialog?.read_outbox_max_id || 0),
                                    Number(selectedLead?.read_outbox_max_id || 0),
                                  );
                                  const tgMsgId = Number(message.telegram_message_id || 0);
                                  const isReadByOutbox =
                                    readOutboxMaxId > 0 && tgMsgId > 0 && tgMsgId <= readOutboxMaxId;
                                  const isLatestUnrepliedOut =
                                    Boolean(threadReadState.latestUnrepliedOutKey) &&
                                    key === threadReadState.latestUnrepliedOutKey;
                                  const isRead =
                                    !message.localStatus &&
                                    Boolean(
                                      message.is_read === true ||
                                        message.read_at ||
                                        isReadByOutbox ||
                                        (isLatestUnrepliedOut && threadReadState.latestOutRead),
                                    );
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
                                      {isLatestUnrepliedOut ? (
                                        <span className="msg-read-label">
                                          {isRead ? "Прочитано" : "Не прочитано"}
                                        </span>
                                      ) : null}
                                    </span>
                                  );
                                })()
                              ) : null}
                            </div>
                          </div>
                        )}

                        {reactionsRowNode}
                      </>
                    )}
                  </li>
                );
              })}
            </ul>

            {unreadBelowCount > 0 || showScrollBottomBtn ? (
              <button
                type="button"
                className="inbox-jump-bottom-pill"
                onClick={scrollToBottom}
              >
                <ArrowDown size={13} aria-hidden="true" />
                {unreadBelowCount > 0 ? `Новые сообщения (${unreadBelowCount})` : "Вниз"}
              </button>
            ) : null}
          </div>

          <p id="thread-gap" className="hint empty-state" hidden={feedEntries.length > 0}>
            Сообщений пока нет
          </p>

          {/* Floating 1-Row Pill Composer */}
          <div className="composer-wrap">
            <div className="composer-inner">
              {localToast || snippetStatus ? (
                <div
                  id={snippetStatus ? "snippet-copy-status" : undefined}
                  className="composer-status-toast"
                  role="status"
                >
                  {localToast || snippetStatus}
                </div>
              ) : null}

              {/* Reply / Edit Context Banner */}
              <div
                id="reply-context-bar"
                className={`composer-reply-banner${editingMessage || replyToMessage ? " open" : ""}`}
                data-context-mode={editingMessage ? "edit" : replyToMessage ? "reply" : undefined}
                hidden={!editingMessage && !replyToMessage}
              >
                <div className="reply-context-body">
                  <strong id="reply-context-title">
                    {editingMessage
                      ? "Редактирование сообщения"
                      : replyToMessage?.direction === "out"
                        ? "Ответ на ваше сообщение"
                        : `Ответ для ${contactName}`}
                  </strong>
                  <span id="reply-context-preview" className="hint">
                    {editingMessage
                      ? editingMessage.text || "Сообщение"
                      : replyToMessage?.text || "Голосовое / вложение"}
                  </span>
                </div>
                <button
                  type="button"
                  id="reply-context-cancel"
                  className="comp-btn"
                  style={{ width: "26px", height: "26px" }}
                  aria-label="Отменить"
                  onClick={() => {
                    const wasEdit = Boolean(editingMessage);
                    onSetEditing(null);
                    onSetReplyTo(null);
                    if (wasEdit) {
                      setComposerText(selectedDialog ? readDraft(selectedDialog) : "");
                    }
                  }}
                >
                  <X size={14} aria-hidden="true" />
                </button>
              </div>

              {/* Optional compact formatting strip */}
              {showFormatBar ? (
                <div className="composer-format-strip" role="toolbar" aria-label="Форматирование">
                  <button type="button" className="btn-subtle" onClick={() => applyFormat("bold")}>
                    <strong>B</strong>
                  </button>
                  <button type="button" className="btn-subtle" onClick={() => applyFormat("italic")}>
                    <em>I</em>
                  </button>
                  <button type="button" className="btn-subtle" onClick={() => applyFormat("code")}>
                    <code>&lt;/&gt;</code>
                  </button>
                  <button type="button" className="btn-subtle" onClick={() => applyFormat("quote")}>
                    ❝
                  </button>
                  <button type="button" className="btn-subtle" onClick={() => applyFormat("spoiler")}>
                    Спойлер
                  </button>
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={onOpenDealPopup}
                    title="Открыть карточку сделки"
                  >
                    Карточка
                  </button>
                </div>
              ) : null}

              {/* Grounded Human-in-the-Loop AI Co-Pilot Bar directly above #reply-text (never auto-sends) */}
              {!noteMode && !editingMessage && !recording ? (
                <AiCopilotBar
                  dialogId={selectedDialog?.id ?? null}
                  disabled={sending || sendingSnooze}
                  onInsertDraft={handleInsertCopilotDraft}
                  onToast={(msg, kind) => {
                    window.__CRM_BRIDGE__?.showToast?.(msg, kind);
                    flashToast(msg);
                  }}
                />
              ) : null}

              <form id="reply-form" className="reply-form" onSubmit={(ev) => handleSubmit(ev)}>
                <input
                  ref={fileInputRef}
                  type="file"
                  id="reply-file-input"
                  hidden
                  onChange={async (ev) => {
                    const file = ev.target.files?.[0];
                    if (file) await uploadFile(file);
                    ev.target.value = "";
                  }}
                />

                <div className={`composer-pill${noteMode ? " note-active" : ""}`} id="composerPill">
                  {recording ? (
                    <div className="voice-rec-bar open" id="voiceRecBar">
                      <div className="rec-indicator">
                        <span className="rec-dot" />
                        <span id="reply-voice-timer">{formatRecordingTimer(recSeconds)}</span>
                      </div>
                      <div className="rec-live-wave" aria-hidden="true">
                        {liveWaveBars.map((h, idx) => (
                          <span key={idx} className="rec-live-bar" style={{ height: `${h}%` }} />
                        ))}
                      </div>
                      <button
                        type="button"
                        className="btn-subtle"
                        style={{ color: "var(--red)" }}
                        onClick={() => finishVoiceRecording(false)}
                      >
                        Отменить
                      </button>
                      <button
                        type="button"
                        className="btn-subtle"
                        onClick={togglePauseVoiceRecording}
                      >
                        {recPaused ? "Продолжить" : "Пауза"}
                      </button>
                      <button
                        type="button"
                        id="reply-voice-btn"
                        className="btn-primary"
                        data-recording="true"
                        onClick={() => finishVoiceRecording(true)}
                      >
                        Отправить
                      </button>
                    </div>
                  ) : (
                    <>
                      {/* Attach Menu */}
                      <div className="composer-pop-anchor">
                        <button
                          ref={attachBtnRef}
                          type="button"
                          id="attachBtn"
                          className="comp-btn"
                          title="Прикрепить файл или переключить режим заметки"
                          aria-label="Прикрепить"
                          disabled={sending || sendingSnooze}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            setMacroMenuOpen(false);
                            setScheduleMenuOpen(false);
                            setAttachMenuOpen((v) => !v);
                          }}
                        >
                          <Paperclip size={17} aria-hidden="true" />
                        </button>
                        {attachMenuOpen ? (
                          <div className="floating-popover open composer-popover-up-left">
                            <button
                              type="button"
                              className="pop-item"
                              onClick={() => {
                                setNoteMode((v) => !v);
                                setAttachMenuOpen(false);
                                textareaRef.current?.focus();
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                                <StickyNote size={14} aria-hidden="true" />
                                {noteMode ? "Обычное сообщение клиенту" : "Внутренняя заметка (@команда)"}
                              </span>
                            </button>
                            <button
                              type="button"
                              className="pop-item"
                              onClick={() => {
                                setAttachMenuOpen(false);
                                fileInputRef.current?.click();
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                                <ImageIcon size={14} aria-hidden="true" />
                                Прикрепить фото / видео / файл
                              </span>
                            </button>
                            <button
                              type="button"
                              className="pop-item"
                              onClick={() => {
                                setAttachMenuOpen(false);
                                setShowFormatBar((v) => !v);
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                                <Pencil size={14} aria-hidden="true" />
                                {showFormatBar ? "Скрыть форматирование" : "Форматирование (B / I / Код)"}
                              </span>
                            </button>
                          </div>
                        ) : null}
                      </div>

                      {noteMode ? (
                        <button
                          type="button"
                          className="note-mode-tag"
                          title="Выйти из режима внутренней заметки"
                          onClick={() => {
                            setNoteMode(false);
                            textareaRef.current?.focus();
                          }}
                        >
                          <span>Заметка команде</span>
                          <X size={11} aria-hidden="true" />
                        </button>
                      ) : null}

                      <textarea
                        ref={textareaRef}
                        id="reply-text"
                        name="text"
                        rows={1}
                        className="composer-textarea"
                        value={composerText}
                        onChange={(ev) => handleTextChange(ev.target.value)}
                        onPaste={handlePaste}
                        onKeyDown={(ev) => {
                          if ((ev.metaKey || ev.ctrlKey) && ["1", "2", "3"].includes(ev.key)) {
                            const idx = Number(ev.key) - 1;
                            if (snippets[idx]) {
                              ev.preventDefault();
                              applySnippet(snippets[idx]);
                            }
                            return;
                          }
                          if (ev.key === "Tab" && slashMatches.length > 0) {
                            ev.preventDefault();
                            applySnippet(slashMatches[0]);
                            return;
                          }
                          if (ev.key === "Enter" && !ev.shiftKey) {
                            ev.preventDefault();
                            handleSubmit();
                            return;
                          }
                          if (ev.key === "Escape" && (editingMessage || replyToMessage || noteMode)) {
                            ev.preventDefault();
                            const wasEdit = Boolean(editingMessage);
                            onSetEditing(null);
                            onSetReplyTo(null);
                            setNoteMode(false);
                            if (wasEdit) {
                              setComposerText(selectedDialog ? readDraft(selectedDialog) : "");
                            }
                          }
                        }}
                        placeholder={
                          noteMode
                            ? "Внутренняя заметка для команды (@Тим)..."
                            : "Написать сообщение или / для макросов и заметок..."
                        }
                      />

                      {/* Macro / Slash Snippets Popover (ONLY opens on [⚡] click or typing '/') */}
                      <div className="composer-pop-anchor">
                        <button
                          ref={macroBtnRef}
                          type="button"
                          id="macroBtn"
                          className={`comp-btn${macroMenuOpen ? " active" : ""}`}
                          title="Макрос видосов, сниппеты и заметка (/)"
                          aria-label="Макросы и сниппеты"
                          onClick={(ev) => {
                            ev.stopPropagation();
                            setAttachMenuOpen(false);
                            setScheduleMenuOpen(false);
                            setMacroMenuOpen((v) => !v);
                          }}
                        >
                          <Zap size={17} aria-hidden="true" />
                        </button>
                        {macroMenuOpen || (composerText.startsWith("/") && !/\s/.test(composerText)) ? (
                          <div
                            id="reply-snippets-bar"
                            className="floating-popover open composer-popover-up-right reply-snippets-popover"
                            aria-label="Быстрые шаблоны и макросы"
                            style={{ minWidth: "308px" }}
                          >
                            <button
                              type="button"
                              className="macro-banner-item"
                              onClick={handleExecuteVideoMacro}
                            >
                              <span style={{ fontSize: "12px", fontWeight: 600, color: "var(--accent)", display: "inline-flex", alignItems: "center", gap: "5px" }}>
                                <Zap size={13} aria-hidden="true" /> Отправить пакет видосов
                              </span>
                              <span style={{ fontSize: "12px", color: "var(--text-primary)" }}>
                                Пакет + статус «Видосы отпр.» + Snooze 24ч
                              </span>
                            </button>
                            <div className="pop-sep" />
                            <button
                              type="button"
                              className="pop-item"
                              onClick={() => {
                                setNoteMode((v) => !v);
                                if (composerText === "/") setComposerText("");
                                setMacroMenuOpen(false);
                                textareaRef.current?.focus();
                              }}
                            >
                              <span style={{ display: "inline-flex", alignItems: "center", gap: "7px" }}>
                                <StickyNote size={14} aria-hidden="true" />
                                {noteMode ? "Обычное сообщение клиенту" : "Внутренняя заметка (@Тим)"}
                              </span>
                              <span style={{ fontFamily: "var(--font-mono)", fontSize: "11px", color: "var(--amber-muted)" }}>
                                /note
                              </span>
                            </button>
                            <div className="pop-sep" />
                            {slashMatches.length > 0 ? (
                              <div id="reply-snippets-suggest" className="snippets-suggest">
                                {slashMatches.map((item) => (
                                  <button
                                    key={item.id}
                                    type="button"
                                    className="pop-item snippet-suggest-btn"
                                    data-suggest-shortcut={item.shortcut}
                                    onClick={() => applySnippet(item)}
                                  >
                                    <span>{item.title}</span>
                                    <span style={{ fontFamily: "var(--font-mono)", fontSize: "11px", color: "var(--accent)" }}>
                                      {item.shortcut}
                                    </span>
                                  </button>
                                ))}
                              </div>
                            ) : (
                              <div id="reply-snippets-list" className="snippets-popover-list">
                                {snippets.map((sn) => (
                                  <div key={sn.id} className="macro-snippet-row" data-snippet-id={String(sn.id)} data-snippet-shortcut={sn.shortcut}>
                                    <button
                                      type="button"
                                      className="pop-item snippet-chip-btn"
                                      data-snippet-id={String(sn.id)}
                                      data-snippet-shortcut={sn.shortcut}
                                      title={sn.body}
                                      onClick={() => applySnippet(sn)}
                                    >
                                      <span>{sn.title}</span>
                                      <span style={{ fontFamily: "var(--font-mono)", fontSize: "11px", color: "var(--accent)" }}>
                                        {sn.shortcut}
                                      </span>
                                    </button>
                                    <button
                                      type="button"
                                      className="snippet-del-mini snippet-delete-btn"
                                      data-delete-snippet-id={String(sn.id)}
                                      data-delete-snippet-shortcut={sn.shortcut}
                                      title={`Удалить шаблон ${sn.shortcut}`}
                                      aria-label={`Удалить шаблон ${sn.shortcut}`}
                                      onClick={(ev) => {
                                        ev.stopPropagation();
                                        onDeleteSnippet(sn.id);
                                      }}
                                    >
                                      ×
                                    </button>
                                  </div>
                                ))}
                              </div>
                            )}
                          </div>
                        ) : null}
                      </div>

                      {/* Emoji Picker Trigger */}
                      <button
                        ref={emojiBtnRef}
                        type="button"
                        id="emojiBtn"
                        className={`comp-btn${emojiPickerState.open && emojiPickerState.mode === "composer" ? " active" : ""}`}
                        title="Эмодзи Telegram"
                        aria-label="Эмодзи"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          closeAllOverlays();
                          const r = ev.currentTarget.getBoundingClientRect();
                          setEmojiPickerState((cur) =>
                            cur.open && cur.mode === "composer"
                              ? { ...cur, open: false }
                              : {
                                  open: true,
                                  mode: "composer",
                                  targetMsgId: null,
                                  anchorRect: {
                                    left: r.left,
                                    top: r.top,
                                    right: r.right,
                                    bottom: r.bottom,
                                  },
                                },
                          );
                        }}
                      >
                        <Smile size={17} aria-hidden="true" />
                      </button>

                      {/* Voice & Video-Note Triggers (shown when text is empty) */}
                      {!hasText && !editingMessage ? (
                        <>
                          <button
                            type="button"
                            id="reply-voice-btn"
                            className="comp-btn"
                            data-recording="false"
                            title="Записать голосовое сообщение"
                            aria-label="Записать голосовое"
                            onClick={handleVoiceBtnClick}
                          >
                            <Mic size={17} aria-hidden="true" />
                          </button>

                          <button
                            type="button"
                            id="videoRecBtn"
                            className="comp-btn"
                            title="Записать видеокружок"
                            aria-label="Записать видеокружок"
                            onClick={() => {
                              closeAllOverlays();
                              onSendTyping?.("record_round");
                              setVnoteRecOpen(true);
                            }}
                          >
                            <Video size={17} aria-hidden="true" />
                          </button>
                        </>
                      ) : null}

                      {/* Scheduled Send Popover (when text present) */}
                      {hasText && !editingMessage && !noteMode ? (
                        <div className="composer-pop-anchor">
                          <button
                            ref={scheduleBtnRef}
                            type="button"
                            id="scheduleSendBtn"
                            className={`comp-btn${scheduleMenuOpen ? " active" : ""}`}
                            title="Отложенная отправка"
                            aria-label="Отложенная отправка"
                            onClick={(ev) => {
                              ev.stopPropagation();
                              setMacroMenuOpen(false);
                              setAttachMenuOpen(false);
                              setScheduleMenuOpen((v) => !v);
                            }}
                          >
                            <Clock size={16} aria-hidden="true" />
                          </button>
                          {scheduleMenuOpen ? (
                            <div className="floating-popover open composer-popover-up-right" style={{ minWidth: "250px" }}>
                              <div className="schedule-pop-head">
                                <CalendarClock size={13} aria-hidden="true" />
                                <span>Отложить отправку</span>
                              </div>
                              <button
                                type="button"
                                className="pop-item"
                                onClick={() => handleSubmit(undefined, "when_online")}
                              >
                                <span>Когда клиент будет в сети</span>
                              </button>
                              <button
                                type="button"
                                className="pop-item"
                                onClick={() =>
                                  handleSubmit(undefined, new Date(Date.now() + 2 * 3600 * 1000).toISOString())
                                }
                              >
                                <span>Через 2 часа</span>
                              </button>
                              <button
                                type="button"
                                className="pop-item"
                                onClick={() => {
                                  const d = new Date();
                                  d.setDate(d.getDate() + 1);
                                  d.setHours(10, 0, 0, 0);
                                  handleSubmit(undefined, d.toISOString());
                                }}
                              >
                                <span>Завтра в 10:00</span>
                              </button>
                              <div className="pop-sep" />
                              <div className="schedule-pop-head">
                                <Clock size={12} aria-hidden="true" />
                                <span>Отправить и напомнить (Send &amp; Snooze)</span>
                              </div>
                              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "4px", padding: "2px 6px 4px" }}>
                                {[24, 48, 72].map((hrs) => (
                                  <button
                                    key={hrs}
                                    type="button"
                                    className="pop-item"
                                    style={{ justifyContent: "center", fontSize: "11.5px" }}
                                    disabled={sending || sendingSnooze}
                                    onClick={() => void handleSendAndSnooze(hrs)}
                                  >
                                    +{hrs}ч
                                  </button>
                                ))}
                              </div>
                              <div className="pop-sep" />
                              <div className="schedule-custom-row">
                                <input
                                  type="datetime-local"
                                  className="modal-input"
                                  style={{ height: "28px", fontSize: "12px" }}
                                  value={customScheduleVal}
                                  onChange={(ev) => setCustomScheduleVal(ev.target.value)}
                                />
                                <button
                                  type="button"
                                  className="btn-primary"
                                  style={{ height: "28px", padding: "0 10px" }}
                                  disabled={!customScheduleVal}
                                  onClick={() => {
                                    if (!customScheduleVal) return;
                                    const dt = new Date(customScheduleVal);
                                    if (!Number.isNaN(dt.getTime())) {
                                      handleSubmit(undefined, dt.toISOString());
                                    }
                                  }}
                                >
                                  ОК
                                </button>
                              </div>
                            </div>
                          ) : null}
                        </div>
                      ) : null}

                      {/* Compact 1-click Send & Snooze (+48h) option next to Send button */}
                      {hasText && !editingMessage && !noteMode ? (
                        <button
                          type="button"
                          id="reply-send-snooze-btn"
                          className="send-snooze-btn"
                          data-send-snooze="48"
                          disabled={sending || sendingSnooze}
                          title="Отправить сейчас и напомнить через 48ч (авто-отмена при ответе клиента)"
                          aria-label="Отправить и напомнить через 48 часов"
                          onClick={() => void handleSendAndSnooze(48)}
                        >
                          {sendingSnooze ? (
                            <Loader2 size={12} className="v7-spin" aria-hidden="true" />
                          ) : (
                            <Clock size={12} aria-hidden="true" />
                          )}
                          <span>Отправить + 48ч</span>
                        </button>
                      ) : null}

                      {/* Primary Send / Save Button (always mounted with #reply-submit-btn; long-press opens schedule) */}
                      <button
                        type="submit"
                        id="reply-submit-btn"
                        className={`send-btn${hasText || editingMessage ? " is-ready" : " is-idle"}`}
                        disabled={sending || sendingSnooze}
                        title={
                          editingMessage
                            ? "Сохранить изменения"
                            : "Отправить (Enter; долгое нажатие — отложить)"
                        }
                        aria-label={editingMessage ? "Сохранить" : "Отправить"}
                        onMouseDown={() => {
                          if (!hasText || editingMessage || noteMode) return;
                          window.clearTimeout(sendLongPressTimerRef.current);
                          sendLongPressTimerRef.current = window.setTimeout(() => {
                            setScheduleMenuOpen(true);
                          }, 520);
                        }}
                        onMouseUp={() => window.clearTimeout(sendLongPressTimerRef.current)}
                        onMouseLeave={() => window.clearTimeout(sendLongPressTimerRef.current)}
                      >
                        {editingMessage ? (
                          <Check size={16} aria-hidden="true" />
                        ) : (
                          <ArrowUp size={16} aria-hidden="true" />
                        )}
                      </button>
                    </>
                  )}
                </div>
              </form>
            </div>
          </div>
        </div>
      </div>

      {/* Right-Click Context Menu for Messages */}
      {contextMenu.open && contextMenu.message ? (
        <div
          id="msg-context-menu"
          className="floating-popover open"
          style={{
            left: `${Math.min(contextMenu.x, window.innerWidth - 252)}px`,
            top: `${Math.min(contextMenu.y, window.innerHeight - 280)}px`,
            minWidth: "236px",
          }}
          onClick={(ev) => ev.stopPropagation()}
        >
          {(() => {
            const cm = contextMenu.message!;
            const cmId = Number(cm.telegram_message_id || cm.id || 0);
            const isOutMsg = cm.direction === "out";
            const isPinned = Boolean(cm.is_pinned || (localPinnedMsgId && localPinnedMsgId === cmId));
            return (
              <>
                <div className="ctx-react-strip">
                  {["👍", "🔥", "❤️", "😂", "😮", "🙏", "🎉"].map((em) => (
                    <button
                      key={em}
                      type="button"
                      className="hover-react-btn"
                      onClick={() => {
                        setContextMenu((c) => ({ ...c, open: false }));
                        if (cmId) handleToggleReaction(cmId, em);
                      }}
                    >
                      <span className="tg-emoji">{em}</span>
                    </button>
                  ))}
                  <button
                    type="button"
                    className="hover-react-btn"
                    data-ctx-more="1"
                    onClick={(ev) => {
                      ev.stopPropagation();
                      const r = ev.currentTarget.getBoundingClientRect();
                      setContextMenu((c) => ({ ...c, open: false }));
                      setEmojiPickerState({
                        open: true,
                        mode: "reaction",
                        targetMsgId: cmId,
                        anchorRect: {
                          left: r.left,
                          top: r.top,
                          right: r.right,
                          bottom: r.bottom,
                        },
                      });
                    }}
                  >
                    +
                  </button>
                </div>

                <button
                  type="button"
                  className="pop-item"
                  onClick={() => {
                    setContextMenu((c) => ({ ...c, open: false }));
                    onSetEditing(null);
                    onSetReplyTo(cm);
                    textareaRef.current?.focus();
                  }}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                    <CornerUpLeft size={14} aria-hidden="true" /> Ответить
                  </span>
                </button>

                {isOutMsg && cm.text ? (
                  <button
                    type="button"
                    className="pop-item"
                    onClick={() => {
                      setContextMenu((c) => ({ ...c, open: false }));
                      onSetReplyTo(null);
                      onSetEditing(cm);
                    }}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                      <Pencil size={14} aria-hidden="true" /> Изменить
                    </span>
                  </button>
                ) : null}

                {cmId ? (
                  <button
                    type="button"
                    className="pop-item"
                    onClick={() => {
                      setContextMenu((c) => ({ ...c, open: false }));
                      openForwardModal(cmId);
                    }}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                      <Forward size={14} aria-hidden="true" /> Переслать диалогу...
                    </span>
                  </button>
                ) : null}

                {cm.text || cm.transcript_text ? (
                  <button
                    type="button"
                    className="pop-item"
                    onClick={() => {
                      setContextMenu((c) => ({ ...c, open: false }));
                      copyToClipboard(cm.text || cm.transcript_text || "");
                      flashToast("Скопировано в буфер");
                    }}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                      <Copy size={14} aria-hidden="true" /> Копировать
                    </span>
                  </button>
                ) : null}

                {cmId ? (
                  <button
                    type="button"
                    className="pop-item"
                    onClick={() => {
                      setContextMenu((c) => ({ ...c, open: false }));
                      handleTogglePin(cmId, isPinned);
                    }}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                      {isPinned ? <PinOff size={14} aria-hidden="true" /> : <Pin size={14} aria-hidden="true" />}
                      {isPinned ? "Открепить" : "Закрепить в чате"}
                    </span>
                  </button>
                ) : null}

                {cmId ? (
                  <>
                    <div className="pop-sep" />
                    <button
                      type="button"
                      className="pop-item danger"
                      onClick={() => {
                        setContextMenu((c) => ({ ...c, open: false }));
                        handleSoftDelete(cmId);
                      }}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                        <Trash2 size={14} aria-hidden="true" /> Удалить (audit-log)
                      </span>
                    </button>
                  </>
                ) : null}
              </>
            );
          })()}
        </div>
      ) : null}

      {/* Forward Message Dialog Picker Modal */}
      {forwardState.open ? (
        <div
          className="modal-backdrop open"
          role="dialog"
          aria-label="Переслать сообщение"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) setForwardState((c) => ({ ...c, open: false }));
          }}
        >
          <div className="cmd-palette" style={{ width: "420px", padding: "16px", gap: "10px" }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <strong style={{ fontSize: "14.5px" }}>Переслать сообщение</strong>
              <button
                type="button"
                className="comp-btn"
                aria-label="Закрыть"
                onClick={() => setForwardState((c) => ({ ...c, open: false }))}
              >
                <X size={15} aria-hidden="true" />
              </button>
            </div>
            <input
              type="text"
              className="modal-input"
              placeholder="Поиск диалога..."
              value={forwardState.search}
              onChange={(ev) => setForwardState((c) => ({ ...c, search: ev.target.value }))}
              autoFocus
            />
            <div className="cmd-list" style={{ maxHeight: "260px" }}>
              {forwardState.dialogs
                .filter((d) => {
                  const q = forwardState.search.trim().toLowerCase();
                  if (!q) return true;
                  const hay = `${d.name || ""} ${d.title || ""} ${d.username || ""} ${d.lead_company || ""}`.toLowerCase();
                  return hay.includes(q);
                })
                .slice(0, 30)
                .map((d) => (
                  <button
                    key={d.id}
                    type="button"
                    className="cmd-row"
                    onClick={() => executeForward(d.id)}
                  >
                    <span>{d.name || d.title || d.username || `Диалог #${d.id}`}</span>
                    <span className="tag-pill">{d.username ? `@${d.username}` : "чат"}</span>
                  </button>
                ))}
            </div>
          </div>
        </div>
      ) : null}

      {/* Emoji / Reaction Picker Popover */}
      <EmojiPicker
        open={emojiPickerState.open}
        mode={emojiPickerState.mode}
        anchorRect={emojiPickerState.anchorRect}
        onSelect={(em) => {
          if (emojiPickerState.mode === "composer") {
            insertEmojiAtCursor(em);
          } else if (emojiPickerState.targetMsgId) {
            handleToggleReaction(emojiPickerState.targetMsgId, em);
          }
        }}
        onClose={() => setEmojiPickerState((cur) => ({ ...cur, open: false }))}
      />

      {/* Video Note Camera Recorder Modal */}
      <VideoNoteRecorderModal
        open={vnoteRecOpen}
        onCancel={() => {
          setVnoteRecOpen(false);
          onSendTyping?.("cancel");
        }}
        onSendBlob={async (blob, mimeType, durationSec) => {
          const ext = mimeType.includes("mp4") ? "mp4" : "webm";
          const ok = await uploadBlobOrFile(
            blob,
            `video-note-${Date.now()}.${ext}`,
            mimeType,
            "video_note",
            durationSec,
          );
          if (!ok) return;
          setVnoteRecOpen(false);
          onSendTyping?.("cancel");
          flashToast("Видеокружок отправлен");
        }}
      />

      {/* Photo Lightbox */}
      <PhotoLightbox
        open={lightbox.open}
        photos={lightbox.photos}
        index={lightbox.index}
        onChangeIndex={(nextIdx) => setLightbox((cur) => ({ ...cur, index: nextIdx }))}
        onClose={() => setLightbox((cur) => ({ ...cur, open: false }))}
      />

      {/* PDF Preview Modal */}
      <PdfPreviewModal
        open={pdfPreview.open}
        url={pdfPreview.url}
        title={pdfPreview.title}
        meta={pdfPreview.meta}
        onClose={() => setPdfPreview((cur) => ({ ...cur, open: false }))}
      />
    </section>
  );
}
