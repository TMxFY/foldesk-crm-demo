import { useEffect, useMemo, useState } from "react";
import { Avatar } from "@astryxdesign/core/Avatar";
import {
  Check,
  CheckCheck,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  FileText,
  Mic,
  RefreshCw,
  Video,
  X,
} from "lucide-react";
import { apiFetch } from "../api";
import type {
  AccountItem,
  ClientProfileData,
  DialogItem,
  LeadItem,
  MessageItem,
  SnippetItem,
  StageItem,
} from "../types";
import {
  LEAD_EVENT_META,
  formatMoney,
  formatShortTime,
  formatVoiceDuration,
  normalizeDialogStamp,
  resolveDialogAvatarSrc,
  resolveSenderAccountMeta,
  safeHref,
} from "../utils/format";

export interface InternalNoteRecord {
  id: number;
  dialog_id?: number;
  lead_id?: number | null;
  author_user?: string;
  body: string;
  created_at?: string;
}

type ExtLeadItem = LeadItem & {
  video_status?: string | null;
  videos_sent_at?: string | null;
  who_is_summary?: string | null;
  snooze_until?: string | null;
  snooze_cancel_on_reply?: number | boolean | null;
};

type ExtMessageItem = MessageItem & {
  deleted_at?: string | null;
  transcript_text?: string | null;
  localStatus?: "sending" | "failed";
};

interface ClientContextPanelProps {
  isOpen: boolean;
  isPopupMode: boolean;
  accounts?: AccountItem[];
  selectedDialog: DialogItem | null;
  selectedLead: LeadItem | null;
  selectedProfile: ClientProfileData | null;
  stages: StageItem[];
  snippets?: SnippetItem[];
  messages?: MessageItem[];
  internalNotes?: InternalNoteRecord[];
  onClose: () => void;
  onOpenFullProfile: () => void;
  onCreateLead: () => void;
  onMarkUnqualified?: () => void;
  onPatchLeadField: (leadId: number, patch: Record<string, unknown>) => Promise<void>;
  onAddNote: (leadId: number, body: string) => Promise<void>;
  onCreateSnippet?: (payload: { shortcut: string; title: string; body: string }) => Promise<unknown>;
  onApplySnippetText?: (rendered: string, shortcut: string) => void;
  onEnrichLead?: (leadId: number) => Promise<void>;
  onOpenCalendar?: () => void;
}

const VIDEO_STATUS_OPTIONS = [
  { key: "none", label: "Не задано" },
  { key: "waiting_videos", label: "Ждёт видосы" },
  { key: "videos_sent", label: "Видосы отпр." },
  { key: "videos_silent_24h", label: "Тишина >24ч" },
];

function detectActiveSnooze(snoozeUntil?: string | null): "none" | "24h" | "48h" {
  if (!snoozeUntil) return "none";
  const ms = Date.parse(normalizeDialogStamp(snoozeUntil));
  if (Number.isNaN(ms) || ms <= Date.now()) return "none";
  const hoursLeft = (ms - Date.now()) / 3600000;
  return hoursLeft > 30 ? "48h" : "24h";
}

function makeSnoozeIso(hours: number): string {
  return new Date(Date.now() + hours * 3600 * 1000).toISOString().slice(0, 19);
}

function extractUrlFromText(raw: string | null | undefined, pattern: RegExp): string {
  if (!raw) return "";
  const match = String(raw).match(pattern);
  return match ? match[0] : "";
}

export function ClientContextPanel({
  isOpen,
  isPopupMode,
  accounts = [],
  selectedDialog,
  selectedLead,
  selectedProfile,
  stages,
  messages = [],
  internalNotes = [],
  onClose,
  onOpenFullProfile,
  onCreateLead,
  onMarkUnqualified,
  onPatchLeadField,
  onAddNote,
  onEnrichLead,
  onOpenCalendar,
}: ClientContextPanelProps) {
  const [activeTab, setActiveTab] = useState<"deal" | "media" | "history">("deal");
  const [editingWhoIs, setEditingWhoIs] = useState(false);
  const [whoIsDraft, setWhoIsDraft] = useState("");
  const [savingWhoIs, setSavingWhoIs] = useState(false);

  const [amountInput, setAmountInput] = useState("");
  const [amountFocused, setAmountFocused] = useState(false);
  const [noteInput, setNoteInput] = useState("");
  const [savingNote, setSavingNote] = useState(false);
  const [enriching, setEnriching] = useState(false);

  const [lightboxState, setLightboxState] = useState<{
    photos: Array<{ src: string; caption: string }>;
    idx: number;
  } | null>(null);

  const effectiveLead = (selectedLead || selectedProfile?.lead || null) as ExtLeadItem | null;

  useEffect(() => {
    setAmountInput(
      effectiveLead?.amount != null ? String(Math.round(Number(effectiveLead.amount) || 0)) : "0",
    );
    setEditingWhoIs(false);
    setWhoIsDraft(effectiveLead?.who_is_summary || effectiveLead?.description || "");
  }, [effectiveLead?.id, effectiveLead?.amount, effectiveLead?.who_is_summary, effectiveLead?.description]);

  const sideState: "empty" | "nolead" | "filled" = !selectedDialog
    ? "empty"
    : !effectiveLead
      ? "nolead"
      : "filled";

  const statusKey = effectiveLead?.status || selectedDialog?.lead_status || "new";
  const videoStatusKey = effectiveLead?.video_status || "none";
  const snoozeState = detectActiveSnooze(effectiveLead?.snooze_until);
  const company = effectiveLead?.company || selectedDialog?.lead_company || "";
  const niche = effectiveLead?.niche || selectedDialog?.lead_niche || "";
  const airtableStatus =
    effectiveLead?.airtable_status || selectedDialog?.lead_airtable_status || "";
  const airtableUrl = effectiveLead?.airtable_url || selectedDialog?.lead_airtable_url || "";
  const events = Array.isArray(effectiveLead?.events)
    ? [...effectiveLead.events].slice(-20).reverse()
    : [];
  const notes = Array.isArray(effectiveLead?.notes) ? effectiveLead.notes : [];
  const latestNote = notes.length ? notes[notes.length - 1].body : effectiveLead?.note || "";
  const tgBio = selectedProfile?.telegram_profile?.bio || "";
  const tgChannel = selectedProfile?.telegram_profile?.personal_channel || "";
  const outreachItems = Array.isArray(selectedProfile?.outreach) ? selectedProfile.outreach : [];
  const primaryOutreach = outreachItems[0] || null;
  const extraOutreach = primaryOutreach?.extra || {};

  const igHandle =
    extraOutreach.instagram ||
    extraOutreach.ig ||
    extractUrlFromText(tgBio, /(?:instagram\.com\/|@)[A-Za-z0-9_.]+/i) ||
    "—";
  const websiteUrl =
    effectiveLead?.url ||
    extraOutreach.website ||
    extractUrlFromText(tgBio, /https?:\/\/[^\s]+/i) ||
    "";
  const leadSource =
    effectiveLead?.lead_source || extraOutreach.source || "Telegram CRM";
  const scraperName =
    effectiveLead?.scraper_source || extraOutreach.scraper || "Прямой контакт";
  const campaignName =
    effectiveLead?.campaign_name || primaryOutreach?.campaign_name || "—";
  const step1Hook =
    effectiveLead?.step1_hook || primaryOutreach?.hook || effectiveLead?.offer_details || "";

  const senderAccounts = useMemo(() => {
    const items: Array<{ handle: string; title: string }> = [];
    const seen = new Set<string>();
    const pushMeta = (opts: {
      username?: string | null;
      name?: string | null;
      phone?: string | null;
      accountId?: number | null;
    }) => {
      const m = resolveSenderAccountMeta({ ...opts, accounts });
      if (!m.handle) return;
      const key = m.handle.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      items.push({ handle: m.handle, title: m.title });
    };

    if (primaryOutreach) {
      pushMeta({
        username: primaryOutreach.sent_account_username || primaryOutreach.assigned_account_username,
        name: primaryOutreach.sent_account_name || primaryOutreach.assigned_account_name,
      });
    }
    if (selectedDialog) {
      pushMeta({
        username: selectedDialog.account_username,
        name: selectedDialog.account_name,
        phone: selectedDialog.account_phone,
        accountId: selectedDialog.account_id,
      });
    }
    if (effectiveLead) {
      pushMeta({
        username: effectiveLead.sent_account_username || effectiveLead.account_username,
        name: effectiveLead.account_name,
        phone: effectiveLead.account_phone,
        accountId: effectiveLead.sent_account_id ?? effectiveLead.account_id,
      });
    }
    for (const pd of selectedProfile?.dialogs || []) {
      pushMeta({
        username: typeof pd.account_username === "string" ? pd.account_username : null,
        name: typeof pd.account_name === "string" ? pd.account_name : null,
        phone: typeof pd.account_phone === "string" ? pd.account_phone : null,
        accountId: pd.account_id != null ? Number(pd.account_id) : null,
      });
    }
    return items;
  }, [accounts, effectiveLead, primaryOutreach, selectedDialog, selectedProfile?.dialogs]);

  const displayName = effectiveLead?.name || selectedDialog?.name || "Без имени";
  const roleParts = [effectiveLead?.role, company].filter(Boolean);
  const displayRole = roleParts.length
    ? roleParts.join(" · ")
    : niche ||
      (selectedDialog?.username ? `@${selectedDialog.username.replace(/^@+/, "")}` : "Контакт CRM");
  const formattedAmount =
    effectiveLead?.amount != null && Number(effectiveLead.amount) > 0
      ? `$${Number(effectiveLead.amount).toLocaleString("en-US")}`
      : "$0";
  const avatarSrc =
    selectedProfile?.telegram_profile?.avatar_url ||
    resolveDialogAvatarSrc(selectedDialog);

  const readSummary = useMemo(() => {
    const nonDeleted = (messages as ExtMessageItem[]).filter(
      (m) => !m.deleted_at && m.direction !== "note",
    );
    const lastMsg = nonDeleted.length ? nonDeleted[nonDeleted.length - 1] : null;
    let lastOutMsg: ExtMessageItem | null = null;
    for (let i = nonDeleted.length - 1; i >= 0; i -= 1) {
      if (nonDeleted[i].direction === "out") {
        lastOutMsg = nonDeleted[i];
        break;
      }
    }
    const readOutboxMaxId = Math.max(
      Number(selectedDialog?.read_outbox_max_id || 0),
      Number(effectiveLead?.read_outbox_max_id || 0),
    );
    const lastOutTgId = Number(lastOutMsg?.telegram_message_id || 0);
    const lastOutReadByOutbox =
      readOutboxMaxId > 0 && lastOutTgId > 0 && lastOutTgId <= readOutboxMaxId;

    let status: "replied" | "read" | "unread" | "not_sent" = "not_sent";

    if (lastMsg) {
      if (lastMsg.direction === "in") {
        status = "replied";
      } else if (lastMsg.direction === "out") {
        const isPendingOrFailed =
          lastOutMsg?.localStatus === "sending" || lastOutMsg?.localStatus === "failed";
        const isRead =
          Boolean(lastOutMsg) &&
          !isPendingOrFailed &&
          Boolean(
            lastOutMsg?.is_read === true || lastOutMsg?.read_at || lastOutReadByOutbox,
          );
        status = isRead ? "read" : "unread";
      }
    } else {
      const dlgIsOut =
        Boolean(selectedDialog) &&
        (selectedDialog?.last_message_direction === "out" ||
          (Number(selectedDialog?.last_from_peer || 0) === 0 &&
            Boolean(selectedDialog?.last_message_preview)));
      if (Number(selectedDialog?.last_from_peer || 0) === 1) {
        status = "replied";
      } else if (dlgIsOut) {
        if (selectedDialog?.last_message_is_read === false) {
          status = "unread";
        } else if (
          selectedDialog?.last_message_is_read === true ||
          effectiveLead?.read_status === "read" ||
          (effectiveLead?.read_status !== "replied" &&
            effectiveLead?.last_message_is_read === true)
        ) {
          status = "read";
        } else {
          status = "unread";
        }
      } else if (effectiveLead?.read_status === "replied") {
        status = "replied";
      } else if (
        effectiveLead?.read_status === "read" ||
        effectiveLead?.last_message_is_read === true
      ) {
        status = "read";
      } else if (
        effectiveLead?.read_status === "unread" ||
        effectiveLead?.last_message_is_read === false
      ) {
        status = "unread";
      }
    }

    const readAtRaw =
      status === "read"
        ? lastOutMsg
          ? lastOutMsg.read_at || effectiveLead?.read_at || null
          : effectiveLead?.read_at || null
        : null;
    const readAtLabel = readAtRaw ? formatShortTime(readAtRaw) : "";

    return { status, readAtLabel, readAtRaw };
  }, [
    effectiveLead?.last_message_is_read,
    effectiveLead?.read_at,
    effectiveLead?.read_outbox_max_id,
    effectiveLead?.read_status,
    messages,
    selectedDialog,
  ]);

  const mediaBuckets = useMemo(() => {
    const extMsgs = (messages as ExtMessageItem[]).filter((m) => !m.deleted_at);
    const photos: Array<{ id: number; src: string; caption: string; time: string }> = [];
    const audioCircles: Array<{
      id: number;
      kind: "voice" | "video_note";
      duration: number;
      time: string;
      transcript?: string | null;
    }> = [];
    const docs: Array<{ id: number; filename: string; url: string; time: string }> = [];

    for (const m of extMsgs) {
      const mType = String(m.media_type || "").toLowerCase();
      const mMime = String(m.media_mime || m.media_meta?.mime_type || "").toLowerCase();
      const time = formatShortTime(m.sent_at);

      if (m.media_url && (mType === "photo" || mType === "image" || mMime.startsWith("image/"))) {
        photos.push({
          id: m.id,
          src: m.media_url,
          caption: m.text || m.media_filename || "Фото",
          time,
        });
      } else if (mType === "voice" || mType === "audio") {
        audioCircles.push({
          id: m.id,
          kind: "voice",
          duration: Number(m.media_duration || m.media_meta?.duration || 0),
          time,
          transcript: m.transcript_text,
        });
      } else if (mType === "video_note") {
        audioCircles.push({
          id: m.id,
          kind: "video_note",
          duration: Number(m.media_duration || m.media_meta?.duration || 0),
          time,
          transcript: m.transcript_text,
        });
      } else if (m.media_url && (mType === "document" || mType === "pdf" || m.media_filename)) {
        docs.push({
          id: m.id,
          filename: m.media_filename || m.media_meta?.filename || "Документ",
          url: m.media_url,
          time,
        });
      }
    }
    return { photos, audioCircles, docs };
  }, [messages]);

  const jumpToMessage = (msgId: number) => {
    const el =
      document.getElementById(`msg-${msgId}`) ||
      (document.querySelector(`[data-msg-id="${msgId}"]`) as HTMLElement | null);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("flash-highlight");
    window.setTimeout(() => el.classList.remove("flash-highlight"), 1400);
  };

  const handleSaveWhoIs = async () => {
    if (!effectiveLead || savingWhoIs) return;
    setSavingWhoIs(true);
    try {
      await onPatchLeadField(effectiveLead.id, {
        who_is_summary: whoIsDraft.trim(),
      });
      setEditingWhoIs(false);
    } finally {
      setSavingWhoIs(false);
    }
  };

  const handleEnrich = async () => {
    if (!effectiveLead || enriching) return;
    setEnriching(true);
    try {
      if (onEnrichLead) {
        await onEnrichLead(effectiveLead.id);
      } else {
        await apiFetch(`/api/leads/${effectiveLead.id}/enrich`, { method: "POST" });
        window.__INBOX_V2_BRIDGE__?.refresh?.().catch(() => {});
      }
      window.__CRM_BRIDGE__?.showToast?.("Данные профиля обновлены", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось обновить данные",
        "error",
      );
    } finally {
      setEnriching(false);
    }
  };

  return (
    <aside
      id="inbox-client-panel"
      className={`inbox-client-panel dossier-pane${isOpen ? " is-open" : " is-collapsed collapsed"}${isPopupMode ? " is-popup-open" : ""}`}
      aria-label="Досье лида"
      role="region"
    >
      <section id="s06" className="inbox-v2-side-card" aria-labelledby="s06-title" style={{ display: "flex", flexDirection: "column", height: "100%", minHeight: 0 }}>
        {/* 3 Clean Underline Tabs + Collapse Button */}
        <div
          className="dossier-tabs"
          style={{
            display: "flex",
            alignItems: "stretch",
            justifyContent: "space-between",
          }}
        >
          <h2 id="s06-title" className="sr-only">
            Досье лида
          </h2>
          <div style={{ display: "flex", alignItems: "stretch", gap: "18px" }}>
            <button
              type="button"
              className={`dossier-tab${activeTab === "deal" ? " active" : ""}`}
              data-tab="deal"
              onClick={() => setActiveTab("deal")}
            >
              Сделка
            </button>
            <button
              type="button"
              className={`dossier-tab${activeTab === "media" ? " active" : ""}`}
              data-tab="media"
              onClick={() => setActiveTab("media")}
            >
              Медиа
            </button>
            <button
              type="button"
              className={`dossier-tab${activeTab === "history" ? " active" : ""}`}
              data-tab="history"
              onClick={() => setActiveTab("history")}
            >
              История
            </button>
          </div>
          {isPopupMode ? (
            <button
              type="button"
              id="close-deal-popup-btn"
              className="ghost-btn"
              onClick={onClose}
              aria-label="Скрыть панель клиента"
              style={{ alignSelf: "center", padding: "0 6px" }}
            >
              <X size={14} aria-hidden="true" />
            </button>
          ) : null}
        </div>

        <div id="side-view" className="dossier-scroll" data-state={sideState}>
          <p
            data-when="empty"
            className="hint empty-state"
            hidden={sideState !== "empty"}
            style={{ padding: "28px 18px", margin: 0 }}
          >
            Выберите разговор
          </p>

          <div
            data-when="nolead"
            className="dossier-section"
            hidden={sideState !== "nolead"}
          >
            <p className="hint" style={{ margin: 0 }}>
              К этому чату лид ещё не заведён
            </p>
            <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
              <button
                type="button"
                id="to-leads"
                className="btn-primary"
                onClick={onCreateLead}
              >
                В лиды
              </button>
              {onMarkUnqualified ? (
                <button
                  type="button"
                  id="nolead-unqualified-btn"
                  className="btn-subtle"
                  onClick={onMarkUnqualified}
                  title="Закрыть диалог как нецелевой и отключить алерты"
                >
                  Неквал
                </button>
              ) : null}
              <button
                type="button"
                id="nolead-client-profile-btn"
                className="btn-subtle"
                onClick={onOpenFullProfile}
              >
                Полная карточка ↗
              </button>
            </div>
          </div>

          <div data-when="filled" id="side-card" hidden={sideState !== "filled"}>
            {effectiveLead && activeTab === "deal" ? (
              <div>
                {/* 1. Profile Header + Editable "Кто это" */}
                <section className="dossier-section">
                  <div
                    className="dossier-profile-head"
                    role="button"
                    tabIndex={0}
                    title="Открыть полную карточку"
                    onClick={onOpenFullProfile}
                    onKeyDown={(ev) => {
                      if (ev.key === "Enter") onOpenFullProfile();
                    }}
                    style={{ cursor: "pointer" }}
                  >
                    <div className="avatar avatar-lg" aria-hidden="true">
                      <Avatar
                        src={avatarSrc}
                        name={displayName}
                        size="md"
                        tooltip={false}
                        role="presentation"
                        aria-hidden="true"
                      />
                    </div>
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div className="dossier-profile-name">{displayName}</div>
                      <div className="dossier-profile-sub">{displayRole}</div>
                    </div>
                  </div>

                  <div className="who-is-wrap">
                    <div className="dossier-sec-head" style={{ marginBottom: "6px" }}>
                      <span className="dossier-sec-title">Кто это</span>
                      {editingWhoIs ? (
                        <button
                          type="button"
                          className="ghost-btn"
                          disabled={savingWhoIs}
                          onClick={handleSaveWhoIs}
                          style={{ height: "22px", padding: "0 7px", fontSize: "11.5px", color: "var(--accent, #1E7CF5)" }}
                        >
                          {savingWhoIs ? "Сохраняем..." : "Сохранить"}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="ghost-btn"
                          onClick={() => setEditingWhoIs(true)}
                          style={{ height: "22px", padding: "0 7px", fontSize: "11.5px" }}
                        >
                          Изменить
                        </button>
                      )}
                    </div>
                    {editingWhoIs ? (
                      <textarea
                        className="who-is-editor"
                        value={whoIsDraft}
                        onChange={(ev) => setWhoIsDraft(ev.target.value)}
                        onKeyDown={(ev) => {
                          if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
                            ev.preventDefault();
                            handleSaveWhoIs();
                          }
                        }}
                        placeholder="Краткая выжимка: роль, продукт, боль, контекст..."
                        autoFocus
                      />
                    ) : (
                      <p
                        className="who-is-text"
                        onClick={() => setEditingWhoIs(true)}
                        title="Нажмите, чтобы редактировать"
                      >
                        {effectiveLead.who_is_summary ||
                          effectiveLead.description ||
                          "Нажмите, чтобы добавить выжимку «Кто это»..."}
                      </p>
                    )}
                  </div>
                </section>

                {/* 2. Deal Properties (borderless table rows) */}
                <section className="dossier-section">
                  <div className="dossier-sec-head">
                    <span className="dossier-sec-title">Свойства сделки</span>
                  </div>
                  <div className="prop-rows">
                    <div className="prop-row">
                      <span className="prop-label">Прочтение</span>
                      <div className="prop-val">
                        {readSummary.status === "replied" ? (
                          <span className="lead-read-pill is-replied" title="Лид ответил">
                            <CheckCheck size={12} strokeWidth={2.3} aria-hidden="true" /> Ответил
                          </span>
                        ) : readSummary.status === "read" ? (
                          <span
                            className="lead-read-pill is-read"
                            title={
                              readSummary.readAtRaw
                                ? `Лид прочитал: ${readSummary.readAtRaw}`
                                : "Лид прочитал сообщение"
                            }
                          >
                            <CheckCheck size={12} strokeWidth={2.3} aria-hidden="true" /> Лид прочитал
                            {readSummary.readAtLabel ? ` · ${readSummary.readAtLabel}` : ""}
                          </span>
                        ) : readSummary.status === "unread" ? (
                          <span
                            className="lead-read-pill is-unread"
                            title="Отправлено, лид ещё не прочитал"
                          >
                            <Check size={12} strokeWidth={2.2} aria-hidden="true" /> Не прочитал
                          </span>
                        ) : (
                          <span style={{ color: "var(--text-muted)", fontSize: "12px" }}>
                            Ещё не писали
                          </span>
                        )}
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label" title="Аккаунт отправки">Аккаунт</span>
                      <div className="prop-val">
                        {senderAccounts.length > 0 ? (
                          <span style={{ display: "inline-flex", alignItems: "center", gap: 4, flexWrap: "wrap" }}>
                            {senderAccounts.map((sa) => (
                              <span
                                key={sa.handle}
                                className="account-handle-pill"
                                data-dossier-account={sa.handle}
                                title={sa.title}
                              >
                                {sa.handle}
                              </span>
                            ))}
                          </span>
                        ) : (
                          <span style={{ color: "var(--text-muted)", fontSize: "12px" }}>—</span>
                        )}
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Стадия</span>
                      <div className="prop-val">
                        <select
                          aria-label="Стадия сделки"
                          className="prop-select"
                          value={statusKey}
                          onChange={(ev) =>
                            onPatchLeadField(effectiveLead.id, { status: ev.target.value })
                          }
                        >
                          {stages.map((st) => (
                            <option key={st.key} value={st.key}>
                              {st.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Видосы</span>
                      <div className="prop-val">
                        <select
                          aria-label="Статус видосов"
                          className="prop-select"
                          value={videoStatusKey}
                          onChange={(ev) =>
                            onPatchLeadField(effectiveLead.id, { video_status: ev.target.value })
                          }
                        >
                          {VIDEO_STATUS_OPTIONS.map((opt) => (
                            <option key={opt.key} value={opt.key}>
                              {opt.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Бюджет</span>
                      <div className="prop-val">
                        <input
                          type={amountFocused ? "number" : "text"}
                          min={0}
                          step={50}
                          aria-label="Бюджет сделки"
                          className="prop-input lead-amount-input"
                          data-side-amount={String(Number(effectiveLead.amount) || 0)}
                          value={amountFocused ? amountInput : formattedAmount}
                          onFocus={() => setAmountFocused(true)}
                          onChange={(ev) => setAmountInput(ev.target.value)}
                          onBlur={() => {
                            setAmountFocused(false);
                            const parsed = Math.max(0, Math.round(Number(amountInput) || 0));
                            if (parsed !== Number(effectiveLead.amount || 0)) {
                              onPatchLeadField(effectiveLead.id, { amount: parsed });
                            }
                          }}
                          style={{
                            fontFamily: "var(--font-mono, monospace)",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        />
                        <span
                          className="sr-only side-amount-badge"
                          data-side-amount={String(Number(effectiveLead.amount) || 0)}
                        >
                          {formatMoney(effectiveLead.amount, effectiveLead.currency || "USD")}
                        </span>
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Snooze</span>
                      <div className="prop-val">
                        <div className="snooze-inline">
                          <button
                            type="button"
                            className={`snooze-chip${snoozeState === "none" ? " active" : ""}`}
                            onClick={() =>
                              onPatchLeadField(effectiveLead.id, { snooze_until: null })
                            }
                          >
                            Нет
                          </button>
                          <button
                            type="button"
                            className={`snooze-chip${snoozeState === "24h" ? " active" : ""}`}
                            onClick={() =>
                              onPatchLeadField(effectiveLead.id, {
                                snooze_until: makeSnoozeIso(24),
                                snooze_cancel_on_reply: 1,
                              })
                            }
                          >
                            +24ч
                          </button>
                          <button
                            type="button"
                            className={`snooze-chip${snoozeState === "48h" ? " active" : ""}`}
                            onClick={() =>
                              onPatchLeadField(effectiveLead.id, {
                                snooze_until: makeSnoozeIso(48),
                                snooze_cancel_on_reply: 1,
                              })
                            }
                          >
                            +48ч
                          </button>
                        </div>
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Созвон</span>
                      <div className="prop-val">
                        <button
                          type="button"
                          className="call-inline-btn"
                          onClick={() => {
                            if (onOpenCalendar) {
                              onOpenCalendar();
                            } else {
                              window.__CRM_BRIDGE__?.switchSheet?.("calendar");
                            }
                          }}
                        >
                          {effectiveLead.next_follow_up
                            ? formatShortTime(effectiveLead.next_follow_up) ||
                              effectiveLead.next_follow_up
                            : "Назначить созвон"}
                        </button>
                      </div>
                    </div>

                    <div className="prop-row">
                      <span className="prop-label">Airtable</span>
                      <div
                        className="prop-val"
                        style={{
                          color: "var(--text-secondary, #9A9FAA)",
                          fontFamily: "var(--font-mono, monospace)",
                          fontSize: "11.5px",
                        }}
                      >
                        <span>{airtableStatus || "Не синхр."}</span>
                        {(() => {
                          const safeAirtableHref = safeHref(airtableUrl);
                          return safeAirtableHref ? (
                            <a
                              href={safeAirtableHref}
                              target="_blank"
                              rel="noreferrer noopener"
                              aria-label="Открыть в Airtable"
                              style={{ color: "var(--accent, #1E7CF5)", display: "inline-flex" }}
                            >
                              <ExternalLink size={12} aria-hidden="true" />
                            </a>
                          ) : null;
                        })()}
                      </div>
                    </div>
                  </div>
                </section>

                {/* 3. How the lead was found */}
                <section className="dossier-section">
                  <span className="dossier-sec-title">Как нашёлся лид</span>
                  <div className="prop-rows">
                    <div className="prop-row">
                      <span className="prop-label">Источник</span>
                      <span className="prop-val">{leadSource}</span>
                    </div>
                    <div className="prop-row">
                      <span className="prop-label">Скрейпер</span>
                      <span
                        className="prop-val"
                        style={{ fontFamily: "var(--font-mono, monospace)", fontSize: "12px" }}
                      >
                        {scraperName}
                      </span>
                    </div>
                    <div className="prop-row">
                      <span className="prop-label">Кампания</span>
                      <span className="prop-val">{campaignName}</span>
                    </div>
                  </div>
                  {step1Hook ? <div className="hook-quote">{step1Hook}</div> : null}
                </section>

                {/* 4. Links and Company + Refresh Data */}
                <section className="dossier-section">
                  <div className="dossier-sec-head">
                    <span className="dossier-sec-title">Ссылки и компания</span>
                    <button
                      type="button"
                      className="ghost-btn"
                      disabled={enriching}
                      onClick={handleEnrich}
                    >
                      {enriching ? (
                        <RefreshCw size={11} className="spin-icon" aria-hidden="true" />
                      ) : null}
                      {enriching ? "Обновляем..." : "Обновить данные"}
                    </button>
                  </div>
                  <div className="prop-rows">
                    {company ? (
                      <div className="prop-row">
                        <span className="prop-label">Компания</span>
                        <span className="prop-val">{company}</span>
                      </div>
                    ) : null}
                    {niche ? (
                      <div className="prop-row">
                        <span className="prop-label">Ниша</span>
                        <span className="prop-val">{niche}</span>
                      </div>
                    ) : null}
                    <div className="prop-row">
                      <span className="prop-label">Сайт</span>
                      <span className="prop-val">
                        {(() => {
                          const normalizedWeb =
                            websiteUrl && !/^[a-z]+:/i.test(websiteUrl)
                              ? `https://${websiteUrl}`
                              : websiteUrl;
                          const webHref = safeHref(normalizedWeb);
                          if (webHref) {
                            return (
                              <a
                                className="dossier-link"
                                href={webHref}
                                target="_blank"
                                rel="noreferrer noopener"
                              >
                                {websiteUrl.replace(/^https?:\/\//, "")}
                              </a>
                            );
                          }
                          return (
                            <span style={{ color: "var(--text-muted, #6C727F)" }}>
                              {websiteUrl || "—"}
                            </span>
                          );
                        })()}
                      </span>
                    </div>
                    <div className="prop-row">
                      <span className="prop-label">Instagram</span>
                      <span
                        className="prop-val"
                        style={{
                          color: igHandle !== "—" ? "var(--accent, #1E7CF5)" : "var(--text-muted)",
                        }}
                      >
                        {igHandle}
                      </span>
                    </div>
                    <div className="prop-row">
                      <span className="prop-label">TG-канал</span>
                      <span
                        className="prop-val"
                        style={{
                          color: tgChannel ? "var(--accent, #1E7CF5)" : "var(--text-muted)",
                        }}
                      >
                        {tgChannel || "—"}
                      </span>
                    </div>
                  </div>
                  {tgBio ? (
                    <div
                      className="inbox-v2-bio"
                      style={{
                        fontSize: "12px",
                        color: "var(--text-secondary, #9A9FAA)",
                        lineHeight: 1.48,
                      }}
                    >
                      {tgBio}
                    </div>
                  ) : null}
                </section>

                {/* 5. Flat Quick Note row (preserves E2E selector) */}
                <section className="dossier-section">
                  <div className="dossier-sec-head">
                    <span className="dossier-sec-title">Заметка по сделке</span>
                  </div>
                  {latestNote ? (
                    <p
                      className="note inbox-v2-latest-note"
                      style={{
                        margin: 0,
                        fontSize: "12.5px",
                        lineHeight: 1.45,
                        color: "var(--text-primary, #F5F6FA)",
                      }}
                    >
                      {latestNote}
                    </p>
                  ) : (
                    <p className="hint" style={{ margin: 0, fontSize: "12px" }}>
                      Заметок пока нет
                    </p>
                  )}
                  <form
                    className="inbox-v2-quick-note-form"
                    style={{ display: "flex", gap: "6px", alignItems: "center" }}
                    onSubmit={async (ev) => {
                      ev.preventDefault();
                      const clean = noteInput.trim();
                      if (!clean || savingNote) return;
                      setSavingNote(true);
                      try {
                        await onAddNote(effectiveLead.id, clean);
                        setNoteInput("");
                      } finally {
                        setSavingNote(false);
                      }
                    }}
                  >
                    <input
                      type="text"
                      className="modal-input"
                      style={{ height: "30px", fontSize: "12px", flex: 1 }}
                      placeholder="Заметка по клиенту..."
                      aria-label="Быстрая заметка"
                      value={noteInput}
                      onChange={(ev) => setNoteInput(ev.target.value)}
                    />
                    <button
                      type="submit"
                      className="btn-subtle"
                      disabled={savingNote || !noteInput.trim()}
                      style={{ height: "30px", flexShrink: 0 }}
                    >
                      Добавить
                    </button>
                  </form>
                </section>

                {/* 6. Compact Deal Event Timeline */}
                <section className="dossier-section lead-events-section" aria-label="История событий">
                  <div className="dossier-sec-head event-section-head">
                    <span className="dossier-sec-title">История событий</span>
                    <span className="badge b-new event-count-badge">{events.length}</span>
                  </div>
                  {events.length ? (
                    <ol className="event-timeline is-compact">
                      {events.slice(0, 8).map((ev) => {
                        const meta = LEAD_EVENT_META[ev.event_type] || {
                          label: ev.event_type,
                          badge: "b-new",
                        };
                        return (
                          <li
                            key={ev.id}
                            className="event-timeline-item"
                            data-event-type={ev.event_type || ""}
                          >
                            <div className="event-timeline-head">
                              <span className={`badge ${meta.badge} event-type-badge`}>
                                {meta.label}
                              </span>
                              {ev.created_at ? (
                                <time className="meta event-time" dateTime={ev.created_at}>
                                  {formatShortTime(ev.created_at)}
                                </time>
                              ) : null}
                            </div>
                            <p className="event-timeline-title">{ev.title || ""}</p>
                          </li>
                        );
                      })}
                    </ol>
                  ) : (
                    <p className="hint" style={{ margin: 0, fontSize: "12px" }}>
                      Событий пока нет
                    </p>
                  )}
                </section>
              </div>
            ) : null}

            {effectiveLead && activeTab === "media" ? (
              <div>
                <section className="dossier-section">
                  <span className="dossier-sec-title">
                    Фотографии ({mediaBuckets.photos.length})
                  </span>
                  {mediaBuckets.photos.length > 0 ? (
                    <div className="media-grid">
                      {mediaBuckets.photos.map((p, idx) => (
                        <button
                          key={p.id}
                          type="button"
                          className="media-thumb"
                          onClick={() =>
                            setLightboxState({
                              photos: mediaBuckets.photos.map((x) => ({
                                src: x.src,
                                caption: x.caption,
                              })),
                              idx,
                            })
                          }
                        >
                          <img src={p.src} alt={p.caption} />
                        </button>
                      ))}
                    </div>
                  ) : (
                    <span style={{ fontSize: "12.5px", color: "var(--text-muted, #6C727F)" }}>
                      Нет фото
                    </span>
                  )}
                </section>

                <section className="dossier-section">
                  <span className="dossier-sec-title">
                    Голосовые и кружки ({mediaBuckets.audioCircles.length})
                  </span>
                  {mediaBuckets.audioCircles.length > 0 ? (
                    <div>
                      {mediaBuckets.audioCircles.map((item) => (
                        <button
                          key={item.id}
                          type="button"
                          className="flat-list-row"
                          onClick={() => jumpToMessage(item.id)}
                        >
                          <span style={{ display: "inline-flex", alignItems: "center", gap: "7px" }}>
                            {item.kind === "voice" ? (
                              <Mic size={14} aria-hidden="true" />
                            ) : (
                              <Video size={14} aria-hidden="true" />
                            )}
                            {item.kind === "voice" ? "Голосовое" : "Видеокружок"} ·{" "}
                            {formatVoiceDuration(item.duration)}
                          </span>
                          <span
                            style={{
                              fontFamily: "var(--font-mono, monospace)",
                              fontSize: "11.5px",
                              color: "var(--text-muted, #6C727F)",
                            }}
                          >
                            {item.time}
                          </span>
                        </button>
                      ))}
                    </div>
                  ) : (
                    <span style={{ fontSize: "12.5px", color: "var(--text-muted, #6C727F)" }}>
                      Нет аудио и кружков
                    </span>
                  )}
                </section>

                <section className="dossier-section">
                  <span className="dossier-sec-title">
                    Документы ({mediaBuckets.docs.length})
                  </span>
                  {mediaBuckets.docs.length > 0 ? (
                    <div>
                      {mediaBuckets.docs.map((doc) => {
                        const docHref = safeHref(doc.url);
                        const docContent = (
                          <>
                            <span
                              style={{
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                display: "inline-flex",
                                alignItems: "center",
                                gap: "7px",
                              }}
                            >
                              <FileText size={14} aria-hidden="true" />
                              {doc.filename}
                            </span>
                            <span
                              style={{
                                fontSize: "11.5px",
                                color: "var(--text-muted, #6C727F)",
                                fontFamily: "var(--font-mono, monospace)",
                              }}
                            >
                              {doc.time}
                            </span>
                          </>
                        );
                        return docHref ? (
                          <a
                            key={doc.id}
                            href={docHref}
                            target="_blank"
                            rel="noreferrer noopener"
                            className="flat-list-row"
                            style={{ textDecoration: "none" }}
                          >
                            {docContent}
                          </a>
                        ) : (
                          <span key={doc.id} className="flat-list-row">
                            {docContent}
                          </span>
                        );
                      })}
                    </div>
                  ) : (
                    <span style={{ fontSize: "12.5px", color: "var(--text-muted, #6C727F)" }}>
                      Нет файлов
                    </span>
                  )}
                </section>
              </div>
            ) : null}

            {effectiveLead && activeTab === "history" ? (
              <div>
                <section className="dossier-section">
                  <span className="dossier-sec-title">Внутренние заметки команды</span>
                  {internalNotes.length > 0 || notes.length > 0 ? (
                    <div>
                      {internalNotes.map((n) => (
                        <div key={`in-${n.id}`} className="timeline-row">
                          <span
                            className="timeline-dot"
                            style={{ background: "var(--amber-muted, #E5B842)" }}
                          />
                          <div>
                            <div
                              style={{
                                fontSize: "11.5px",
                                fontWeight: 600,
                                color: "var(--amber-muted, #E5B842)",
                              }}
                            >
                              {n.author_user || "Команда"}
                            </div>
                            <div style={{ color: "var(--text-primary, #F5F6FA)", lineHeight: 1.42 }}>
                              {n.body}
                            </div>
                            {n.created_at ? (
                              <div
                                style={{
                                  fontSize: "11px",
                                  color: "var(--text-muted, #6C727F)",
                                  fontFamily: "var(--font-mono, monospace)",
                                  marginTop: "2px",
                                }}
                              >
                                {formatShortTime(n.created_at)}
                              </div>
                            ) : null}
                          </div>
                        </div>
                      ))}
                      {notes.map((n) => (
                        <div key={`ln-${n.id}`} className="timeline-row">
                          <span
                            className="timeline-dot"
                            style={{ background: "var(--amber-muted, #E5B842)" }}
                          />
                          <div>
                            <div style={{ color: "var(--text-primary, #F5F6FA)", lineHeight: 1.42 }}>
                              {n.body}
                            </div>
                            {n.created_at ? (
                              <div
                                style={{
                                  fontSize: "11px",
                                  color: "var(--text-muted, #6C727F)",
                                  fontFamily: "var(--font-mono, monospace)",
                                  marginTop: "2px",
                                }}
                              >
                                {formatShortTime(n.created_at)}
                              </div>
                            ) : null}
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <span style={{ fontSize: "12.5px", color: "var(--text-muted, #6C727F)" }}>
                      Заметок пока нет
                    </span>
                  )}
                </section>

                <section className="dossier-section">
                  <span className="dossier-sec-title">Аудит и события сделки</span>
                  {events.length > 0 ? (
                    <div>
                      {events.map((ev) => {
                        const meta = LEAD_EVENT_META[ev.event_type] || {
                          label: ev.event_type,
                          badge: "b-new",
                        };
                        return (
                          <div key={ev.id} className="timeline-row">
                            <span className="timeline-dot" />
                            <div>
                              <div
                                style={{
                                  color: "var(--text-primary, #F5F6FA)",
                                  lineHeight: 1.42,
                                }}
                              >
                                {ev.title || meta.label}
                              </div>
                              {ev.created_at ? (
                                <div
                                  style={{
                                    fontSize: "11.5px",
                                    color: "var(--text-muted, #6C727F)",
                                    fontFamily: "var(--font-mono, monospace)",
                                    marginTop: "3px",
                                  }}
                                >
                                  {formatShortTime(ev.created_at)}
                                </div>
                              ) : null}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <span style={{ fontSize: "12.5px", color: "var(--text-muted, #6C727F)" }}>
                      Событий пока нет
                    </span>
                  )}
                </section>
              </div>
            ) : null}
          </div>
        </div>
      </section>

      {/* Media Tab Lightbox */}
      {lightboxState ? (
        <div
          className="lightbox-backdrop open"
          onMouseDown={(ev) => {
            if (ev.target === ev.currentTarget) setLightboxState(null);
          }}
        >
          <div
            style={{
              width: "100%",
              maxWidth: "820px",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              color: "#FFFFFF",
              marginBottom: "14px",
            }}
          >
            <span
              style={{
                fontFamily: "var(--font-mono, monospace)",
                fontSize: "12.5px",
                color: "rgba(255,255,255,0.75)",
              }}
            >
              {lightboxState.idx + 1} / {lightboxState.photos.length}
            </span>
            <span style={{ fontSize: "13px", color: "rgba(255,255,255,0.88)" }}>
              {lightboxState.photos[lightboxState.idx]?.caption || ""}
            </span>
            <button
              type="button"
              aria-label="Закрыть просмотр"
              onClick={() => setLightboxState(null)}
              style={{
                width: "34px",
                height: "34px",
                borderRadius: "50%",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                color: "#FFFFFF",
                background: "rgba(255,255,255,0.14)",
              }}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
          <div className="lightbox-stage">
            {lightboxState.photos.length > 1 ? (
              <button
                type="button"
                className="lb-nav-btn lb-prev"
                aria-label="Предыдущее фото"
                onClick={() =>
                  setLightboxState((prev) =>
                    prev
                      ? {
                          ...prev,
                          idx: (prev.idx - 1 + prev.photos.length) % prev.photos.length,
                        }
                      : null,
                  )
                }
              >
                <ChevronLeft size={18} aria-hidden="true" />
              </button>
            ) : null}
            <img
              className="lightbox-img"
              src={lightboxState.photos[lightboxState.idx]?.src}
              alt={lightboxState.photos[lightboxState.idx]?.caption || "Просмотр фото"}
            />
            {lightboxState.photos.length > 1 ? (
              <button
                type="button"
                className="lb-nav-btn lb-next"
                aria-label="Следующее фото"
                onClick={() =>
                  setLightboxState((prev) =>
                    prev
                      ? {
                          ...prev,
                          idx: (prev.idx + 1) % prev.photos.length,
                        }
                      : null,
                  )
                }
              >
                <ChevronRight size={18} aria-hidden="true" />
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
    </aside>
  );
}
