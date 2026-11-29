import React, { useEffect, useMemo, useRef, useState } from "react";
import { Avatar } from "@astryxdesign/core/Avatar";
import { Badge } from "@astryxdesign/core/Badge";
import {
  Archive,
  BellOff,
  CheckCheck,
  Filter,
  Folder,
  MessageSquarePlus,
  Pin,
  RefreshCw,
  Search,
  SlidersHorizontal,
  UserPlus,
  X,
} from "lucide-react";
import { apiFetch } from "../api";
import type {
  AccountItem,
  ChipKey,
  DialogItem,
  InboxCounts,
  InboxMode,
  InboxViewState,
  LeadItem,
  SearchMode,
  StageItem,
} from "../types";
import {
  accountDisplayHandle,
  formatBubbleTime,
  formatShortTime,
  isAccountDead,
  isDialogWaitingOurAnswer,
  matchLeadForDialog,
  normalizeDialogStamp,
  normalizeProvider,
} from "../utils/format";

export type ListTabKey = "all" | "awaiting_reply" | "waiting_videos" | "videos_silent_24h";

export interface FolderItem {
  id: number;
  account_id: number;
  telegram_folder_id: number;
  title: string;
  sync_enabled?: number | boolean;
  leads_count?: number;
}

type ExtDialogItem = DialogItem & {
  is_pinned_chat?: boolean | number | null;
  archived?: boolean | number | null;
  folder_id?: number | null;
  video_status?: string | null;
  online?: boolean | null;
};

type ExtLeadItem = LeadItem & {
  video_status?: string | null;
  videos_sent_at?: string | null;
  folder_id?: number | null;
  snooze_until?: string | null;
};

interface DialogListPaneProps {
  accounts: AccountItem[];
  connectedAccounts: AccountItem[];
  leads: LeadItem[];
  stages: StageItem[];
  dialogs: DialogItem[];
  selectedDialogId: number | null;
  inboxMode: InboxMode;
  searchMode: SearchMode;
  sessionFilter: string;
  activeChips: ChipKey[];
  activeQueue?: string;
  query: string;
  telegramSubmittedQuery: string;
  inboxViewState: InboxViewState;
  inboxError: string;
  counts: InboxCounts;
  syncing: boolean;
  searchInputRef: React.RefObject<HTMLInputElement | null>;
  hasDraftForDialog: (d: DialogItem) => boolean;
  onSelectDialog: (d: DialogItem) => void;
  onQueryChange: (val: string) => void;
  onSearchSubmit: () => void;
  onSearchModeChange: (mode: SearchMode) => void;
  onSessionChange: (session: string) => void;
  onInboxModeChange: (mode: InboxMode) => void;
  onToggleChip: (chip: ChipKey) => void;
  onSyncNow: () => void;
  onQueueChange?: (queue: string) => void;
  onOpenCmdPalette?: () => void;
  onChatStateAction?: (
    dialog: DialogItem,
    action: "read" | "unread" | "pin" | "mute" | "archive",
  ) => Promise<void> | void;
  onDialogCreated?: (dialog: DialogItem) => void;
}

const STAGE_DOT_COLORS: Record<string, string> = {
  new: "#8E8E93",
  talking: "#38BDF8",
  call_scheduled: "#1E7CF5",
  waiting: "#E5B842",
  on_hold: "#636366",
  won: "#30D158",
  lost: "#FF453A",
};

const QUEUE_LABELS: Record<string, string> = {
  all: "Все",
  waiting_videos: "Ждут видосы",
  videos_silent_24h: "Тишина >24ч",
  whales: "Whales $5k+",
  unread: "Непрочитанные",
};

function isOlderThan24h(rawStamp: string | null | undefined): boolean {
  if (!rawStamp) return false;
  const ms = Date.parse(normalizeDialogStamp(rawStamp));
  if (Number.isNaN(ms)) return false;
  return Date.now() - ms >= 24 * 3600 * 1000;
}

function getEffectiveVideoStatus(dialog: ExtDialogItem, lead: ExtLeadItem | null): string {
  return String(lead?.video_status || dialog.video_status || "none").trim().toLowerCase();
}

function isDialogSilent24h(dialog: ExtDialogItem, lead: ExtLeadItem | null): boolean {
  const vs = getEffectiveVideoStatus(dialog, lead);
  if (vs === "videos_silent_24h") return true;
  if (vs === "videos_sent") {
    return isOlderThan24h(lead?.videos_sent_at || dialog.last_message_at);
  }
  return false;
}

function isDialogOnline(dialog: ExtDialogItem): boolean {
  if (dialog.online) return true;
  if (!dialog.last_message_at) return false;
  const ms = Date.parse(normalizeDialogStamp(dialog.last_message_at));
  return !Number.isNaN(ms) && Date.now() - ms < 15 * 60 * 1000;
}

export function DialogListPane({
  accounts,
  connectedAccounts,
  leads,
  stages,
  dialogs,
  selectedDialogId,
  inboxMode,
  searchMode,
  sessionFilter,
  activeChips,
  activeQueue = "all",
  query,
  telegramSubmittedQuery,
  inboxViewState,
  inboxError,
  counts,
  syncing,
  searchInputRef,
  hasDraftForDialog,
  onSelectDialog,
  onQueryChange,
  onSearchSubmit,
  onSearchModeChange,
  onSessionChange,
  onInboxModeChange,
  onToggleChip,
  onSyncNow,
  onQueueChange,
  onOpenCmdPalette,
  onChatStateAction,
  onDialogCreated,
}: DialogListPaneProps) {
  const [activeTab, setActiveTab] = useState<ListTabKey>("all");
  const [folders, setFolders] = useState<FolderItem[]>([]);
  const [selectedFolderId, setSelectedFolderId] = useState<number | null>(null);
  const [showArchived, setShowArchived] = useState(false);

  const [accountPopOpen, setAccountPopOpen] = useState(false);
  const [newChatOpen, setNewChatOpen] = useState(false);
  const [newChatHandle, setNewChatHandle] = useState("");
  const [newChatName, setNewChatName] = useState("");
  const [newChatAccountId, setNewChatAccountId] = useState<string>("");
  const [creatingChat, setCreatingChat] = useState(false);
  const [newChatErr, setNewChatErr] = useState("");

  // Optimistic instant read clearing on click while preserving mark-unread restore
  const [optimisticReadAtClick, setOptimisticReadAtClick] = useState<Record<number, number>>({});

  // Local overrides for pin / mute / archive / read state so right-click reflects immediately
  const [localChatPatches, setLocalChatPatches] = useState<
    Record<number, { pinned?: boolean; muted?: boolean; archived?: boolean; unread?: number }>
  >({});

  const [contextMenu, setContextMenu] = useState<{
    x: number;
    y: number;
    dialog: ExtDialogItem;
  } | null>(null);

  const accountBtnRef = useRef<HTMLButtonElement | null>(null);
  const accountPopRef = useRef<HTMLDivElement | null>(null);
  const ctxMenuRef = useRef<HTMLDivElement | null>(null);

  const hasWhatsappAccount = useMemo(
    () => accounts.some((a) => normalizeProvider(a.provider) === "whatsapp"),
    [accounts],
  );
  const deadAccounts = useMemo(
    () => accounts.filter((a) => a.status !== "connected" || isAccountDead(a)),
    [accounts],
  );

  // Sync activeTab with waiting chip when toggled externally
  useEffect(() => {
    if (activeChips.includes("waiting")) {
      setActiveTab("awaiting_reply");
    } else if (activeTab === "awaiting_reply") {
      setActiveTab("all");
    }
  }, [activeChips]);

  // Fetch Telegram folders only when Inbox host is visible (prevents wasted boot fetch on #leads)
  useEffect(() => {
    const tgAcc =
      sessionFilter !== "all"
        ? connectedAccounts.find((a) => String(a.id) === sessionFilter)
        : connectedAccounts.find((a) => normalizeProvider(a.provider) === "telegram");
    if (!tgAcc?.id) {
      setFolders([]);
      return;
    }
    let cancelled = false;
    let loaded = false;
    const loadFolders = () => {
      if (loaded || cancelled) return;
      loaded = true;
      apiFetch<FolderItem[]>(`/api/folders?account_id=${tgAcc.id}`)
        .then((rows) => {
          if (!cancelled && Array.isArray(rows)) {
            setFolders(rows);
          }
        })
        .catch(() => {
          if (!cancelled) setFolders([]);
        });
    };
    const hostEl = document.getElementById("inbox-v2-host");
    if (!hostEl || !hostEl.hidden) {
      loadFolders();
      return () => {
        cancelled = true;
      };
    }
    const obs = new MutationObserver(() => {
      if (!hostEl.hidden) {
        loadFolders();
        obs.disconnect();
      }
    });
    obs.observe(hostEl, { attributes: true, attributeFilter: ["hidden"] });
    return () => {
      cancelled = true;
      obs.disconnect();
    };
  }, [connectedAccounts, sessionFilter]);

  // Close popovers on outside click / Escape
  useEffect(() => {
    if (!accountPopOpen && !contextMenu) return;
    const onPointerDown = (ev: MouseEvent) => {
      const target = ev.target as HTMLElement | null;
      if (!target) return;
      if (
        accountPopOpen &&
        !accountPopRef.current?.contains(target) &&
        !accountBtnRef.current?.contains(target)
      ) {
        setAccountPopOpen(false);
      }
      if (contextMenu && !ctxMenuRef.current?.contains(target)) {
        setContextMenu(null);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        setAccountPopOpen(false);
        setContextMenu(null);
      }
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [accountPopOpen, contextMenu]);

  const syncedFolders = useMemo(
    () => folders.filter((f) => Boolean(f.sync_enabled)),
    [folders],
  );

  const visibleFilteredDialogs = useMemo(() => {
    const extDialogs = dialogs as ExtDialogItem[];
    const list = extDialogs.filter((rawDlg) => {
      const patch = localChatPatches[Number(rawDlg.id)];
      const isArchived = patch?.archived ?? Boolean(rawDlg.archived);
      if (isArchived && !showArchived) return false;

      const lead = matchLeadForDialog(rawDlg, leads) as ExtLeadItem | null;

      // Active Vlad queue from left rail
      if (activeQueue === "waiting_videos") {
        if (getEffectiveVideoStatus(rawDlg, lead) !== "waiting_videos") return false;
      } else if (activeQueue === "videos_silent_24h") {
        if (!isDialogSilent24h(rawDlg, lead)) return false;
      } else if (activeQueue === "whales") {
        const budget = Number(lead?.amount ?? rawDlg.lead_amount ?? 0);
        if (budget < 5000) return false;
      }

      // Active 4-tab filter
      if (activeTab === "awaiting_reply" && !activeChips.includes("waiting")) {
        if (!isDialogWaitingOurAnswer(rawDlg, lead)) return false;
      } else if (activeTab === "waiting_videos") {
        if (getEffectiveVideoStatus(rawDlg, lead) !== "waiting_videos") return false;
      } else if (activeTab === "videos_silent_24h") {
        if (!isDialogSilent24h(rawDlg, lead)) return false;
      }

      // Active TG folder filter
      if (selectedFolderId != null) {
        const dlgFolderId = rawDlg.folder_id ?? lead?.folder_id ?? null;
        if (Number(dlgFolderId) !== Number(selectedFolderId)) return false;
      }

      return true;
    });

    // Sort pinned chats to top while preserving recency order within groups
    return [...list].sort((a, b) => {
      const aPin =
        localChatPatches[Number(a.id)]?.pinned ?? Boolean(a.is_pinned_chat) ? 1 : 0;
      const bPin =
        localChatPatches[Number(b.id)]?.pinned ?? Boolean(b.is_pinned_chat) ? 1 : 0;
      return bPin - aPin;
    });
  }, [
    activeChips,
    activeQueue,
    activeTab,
    dialogs,
    leads,
    localChatPatches,
    selectedFolderId,
    showArchived,
  ]);

  const showChipNote =
    searchMode === "telegram" &&
    Boolean(query.trim()) &&
    Boolean(telegramSubmittedQuery.trim()) &&
    activeChips.length > 0;

  const hasClientFilter =
    activeTab !== "all" ||
    activeQueue !== "all" ||
    selectedFolderId != null ||
    showArchived;

  const effectiveViewState: InboxViewState =
    inboxViewState === "filled" && visibleFilteredDialogs.length === 0
      ? hasClientFilter
        ? "none"
        : "empty"
      : inboxViewState;

  const handleTabClick = (tab: ListTabKey) => {
    setActiveTab(tab);
    if (tab === "awaiting_reply") {
      if (!activeChips.includes("waiting")) onToggleChip("waiting");
    } else if (activeChips.includes("waiting")) {
      onToggleChip("waiting");
    }
    if (tab === "all" && activeQueue !== "all") {
      onQueueChange?.("all");
    }
  };

  const handleRowClick = (dialog: ExtDialogItem) => {
    const dlgId = Number(dialog.id);
    const currentUnread = Number(
      localChatPatches[dlgId]?.unread ?? dialog.unread_count ?? 0,
    );
    if (currentUnread > 0) {
      setOptimisticReadAtClick((prev) => ({ ...prev, [dlgId]: currentUnread }));
      setLocalChatPatches((prev) => {
        if (!prev[dlgId] || prev[dlgId].unread === undefined) return prev;
        const copy = { ...prev[dlgId] };
        delete copy.unread;
        return { ...prev, [dlgId]: copy };
      });
    }
    onSelectDialog(dialog);
  };

  const handleCtxAction = async (
    dialog: ExtDialogItem,
    action: "read" | "unread" | "pin" | "mute" | "archive",
  ) => {
    const dlgId = Number(dialog.id);
    setContextMenu(null);
    if (action === "read") {
      setLocalChatPatches((prev) => ({
        ...prev,
        [dlgId]: { ...(prev[dlgId] || {}), unread: 0 },
      }));
    } else if (action === "unread") {
      setOptimisticReadAtClick((prev) => {
        const next = { ...prev };
        delete next[dlgId];
        return next;
      });
      setLocalChatPatches((prev) => ({
        ...prev,
        [dlgId]: { ...(prev[dlgId] || {}), unread: 1 },
      }));
    } else if (action === "pin") {
      const nextPin = !(localChatPatches[dlgId]?.pinned ?? Boolean(dialog.is_pinned_chat));
      setLocalChatPatches((prev) => ({
        ...prev,
        [dlgId]: { ...(prev[dlgId] || {}), pinned: nextPin },
      }));
    } else if (action === "mute") {
      const nextMute = !(localChatPatches[dlgId]?.muted ?? Boolean(dialog.muted));
      setLocalChatPatches((prev) => ({
        ...prev,
        [dlgId]: { ...(prev[dlgId] || {}), muted: nextMute },
      }));
    } else if (action === "archive") {
      const nextArch = !(localChatPatches[dlgId]?.archived ?? Boolean(dialog.archived));
      setLocalChatPatches((prev) => ({
        ...prev,
        [dlgId]: { ...(prev[dlgId] || {}), archived: nextArch },
      }));
    }
    await onChatStateAction?.(dialog, action);
  };

  const handleCreateNewChat = async (ev: React.FormEvent) => {
    ev.preventDefault();
    const handle = newChatHandle.trim();
    if (!handle || creatingChat) return;
    setCreatingChat(true);
    setNewChatErr("");
    try {
      const accId = Number(
        newChatAccountId ||
          (sessionFilter !== "all" ? sessionFilter : connectedAccounts[0]?.id || 0),
      );
      const created = await apiFetch<DialogItem>("/api/dialogs/start-direct", {
        method: "POST",
        body: {
          handle,
          account_id: accId > 0 ? accId : null,
          name: newChatName.trim() || null,
        },
      });
      setNewChatOpen(false);
      setNewChatHandle("");
      setNewChatName("");
      if (created?.id) {
        onDialogCreated?.(created);
        onSelectDialog(created);
        window.__INBOX_V2_BRIDGE__?.refresh?.().catch(() => {});
      }
      window.__CRM_BRIDGE__?.showToast?.("Чат открыт", "ok");
    } catch (err) {
      setNewChatErr(err instanceof Error ? err.message : "Не удалось открыть чат");
    } finally {
      setCreatingChat(false);
    }
  };

  const waitingCount = Number(counts.waiting ?? 0) || 0;
  const unreadCount = Number(counts.unread ?? 0) || 0;

  return (
    <section
      id="s04"
      className="surface-box pane-col inbox-v2-left chat-list-pane"
      aria-labelledby="s04-title"
    >
      {/* Compact macOS Telegram top strip */}
      <div className="chat-list-top">
        <div
          className="inbox-v2-left-head"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "6px",
            flexWrap: "wrap",
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: "6px", minWidth: 0, flexWrap: "wrap" }}>
            <h2
              id="s04-title"
              style={{
                margin: 0,
                fontSize: "14px",
                fontWeight: 600,
                letterSpacing: "-0.01em",
                color: "var(--text-primary, #F5F6FA)",
                cursor: "pointer",
              }}
            >
              Чаты
            </h2>
            <span
              id="inbox-crm-only-badge"
              className="badge b-ok"
              hidden={inboxMode !== "unified"}
              title="Отображаются только чаты сделок CRM и ответившие из рассылок"
              style={{ fontSize: "10px", padding: "2px 6px", whiteSpace: "nowrap" }}
            >
              Только CRM
            </span>
            <button
              type="button"
              className={`chip inbox-unread-pill${activeChips.includes("unread") ? " is-active" : ""}`}
              data-chip="unread"
              data-count={String(unreadCount)}
              aria-pressed={activeChips.includes("unread") ? "true" : "false"}
              title="Фильтр непрочитанных диалогов"
              onClick={() => onToggleChip("unread")}
              style={{
                fontSize: "11px",
                padding: "2px 7px",
                borderRadius: "99px",
                whiteSpace: "nowrap",
                opacity: unreadCount > 0 || activeChips.includes("unread") ? 1 : 0.68,
              }}
            >
              Непроч. (<span className="chip-count" data-chip-count="unread">{unreadCount}</span>)
            </button>
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: "3px", position: "relative", flexShrink: 0 }}>
            <button
              type="button"
              id="inbox-new-chat-btn"
              className="list-icon-btn"
              title="Новый чат по @username или телефону"
              aria-label="Новый чат"
              onClick={() => {
                setNewChatErr("");
                setNewChatAccountId(
                  sessionFilter !== "all"
                    ? sessionFilter
                    : String(connectedAccounts[0]?.id || ""),
                );
                setNewChatOpen(true);
              }}
            >
              <MessageSquarePlus size={16} aria-hidden="true" />
            </button>

            <button
              ref={accountBtnRef}
              type="button"
              id="inbox-account-filter-btn"
              className={`list-icon-btn${sessionFilter !== "all" || selectedFolderId != null ? " filtered" : ""}`}
              title="Аккаунты TG, режим и папки"
              aria-label="Фильтр по TG-аккаунту и папкам"
              aria-expanded={accountPopOpen ? "true" : "false"}
              onClick={() => setAccountPopOpen((v) => !v)}
            >
              <SlidersHorizontal size={15} aria-hidden="true" />
            </button>

            <button
              type="button"
              id="tg-web-sync-btn"
              className="list-icon-btn"
              disabled={syncing}
              title="Синхронизировать чаты из Telegram"
              aria-label="Синхронизировать чаты"
              onClick={onSyncNow}
            >
              <RefreshCw
                size={15}
                className={syncing ? "spin-icon" : undefined}
                aria-hidden="true"
              />
            </button>

            <button
              type="button"
              id="inbox-connect-account-btn"
              className={`chip session-connect-pill${deadAccounts.length > 0 ? " is-warn" : ""}`}
              title={
                deadAccounts.length > 0
                  ? "Есть отключённые аккаунты — нажмите для переподключения"
                  : "Подключить или переподключить аккаунт"
              }
              onClick={() =>
                window.__CRM_BRIDGE__?.openAccountsModal?.({
                  openAuth: true,
                  reauth: deadAccounts.length > 0,
                })
              }
              style={{
                height: "28px",
                padding: "0 8px",
                fontSize: "11px",
                display: "inline-flex",
                alignItems: "center",
                gap: "4px",
              }}
            >
              <UserPlus size={12} aria-hidden="true" />
              {deadAccounts.length > 0 ? `⚠ ${deadAccounts.length}` : "+"}
            </button>

            {accountPopOpen ? (
              <div
                ref={accountPopRef}
                className="floating-popover open"
                style={{
                  position: "absolute",
                  top: "36px",
                  right: 0,
                  minWidth: "240px",
                  zIndex: 120,
                }}
              >
                <div
                  style={{
                    padding: "4px 10px",
                    fontSize: "11px",
                    fontWeight: 600,
                    color: "var(--text-secondary, #9A9FAA)",
                  }}
                >
                  Режим списка
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "4px", padding: "0 6px 6px" }}>
                  <button
                    type="button"
                    className={`pop-item${inboxMode === "unified" ? " is-active" : ""}`}
                    data-inbox-mode="unified"
                    onClick={() => {
                      onInboxModeChange("unified");
                      setAccountPopOpen(false);
                    }}
                    style={{
                      justifyContent: "center",
                      background: inboxMode === "unified" ? "var(--accent-soft)" : undefined,
                      color: inboxMode === "unified" ? "var(--accent)" : undefined,
                    }}
                  >
                    По лидам
                  </button>
                  <button
                    type="button"
                    className={`pop-item${inboxMode === "all" ? " is-active" : ""}`}
                    data-inbox-mode="all"
                    onClick={() => {
                      onInboxModeChange("all");
                      setAccountPopOpen(false);
                    }}
                    style={{
                      justifyContent: "center",
                      background: inboxMode === "all" ? "var(--accent-soft)" : undefined,
                      color: inboxMode === "all" ? "var(--accent)" : undefined,
                    }}
                  >
                    Все чаты
                  </button>
                </div>
                <div className="pop-sep" />
                <div
                  style={{
                    padding: "4px 10px",
                    fontSize: "11px",
                    fontWeight: 600,
                    color: "var(--text-secondary, #9A9FAA)",
                  }}
                >
                  Аккаунты ({connectedAccounts.length})
                </div>
                <button
                  type="button"
                  className="pop-item"
                  data-session-filter="all"
                  onClick={() => {
                    onSessionChange("all");
                    setAccountPopOpen(false);
                  }}
                >
                  <span>Все аккаунты</span>
                  {sessionFilter === "all" ? (
                    <span style={{ color: "var(--accent)" }}>✓</span>
                  ) : null}
                </button>
                {connectedAccounts.map((acc) => {
                  const key = String(acc.id);
                  const dead = isAccountDead(acc);
                  const label = accountDisplayHandle(acc);
                  return (
                    <button
                      key={acc.id}
                      type="button"
                      className="pop-item"
                      data-session-filter={key}
                      onClick={() => {
                        onSessionChange(key);
                        setAccountPopOpen(false);
                      }}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                        <span
                          className="stage-dot"
                          style={{ background: dead ? "#FF453A" : "#30D158" }}
                        />
                        {hasWhatsappAccount
                          ? `${normalizeProvider(acc.provider) === "whatsapp" ? "WA" : "TG"} · ${label}`
                          : label}
                      </span>
                      {sessionFilter === key ? (
                        <span style={{ color: "var(--accent)" }}>✓</span>
                      ) : null}
                    </button>
                  );
                })}
                {folders.length > 0 ? (
                  <>
                    <div className="pop-sep" />
                    <div
                      style={{
                        padding: "4px 10px",
                        fontSize: "11px",
                        fontWeight: 600,
                        color: "var(--text-secondary, #9A9FAA)",
                      }}
                    >
                      Папки Telegram
                    </div>
                    <button
                      type="button"
                      className="pop-item"
                      onClick={() => {
                        setSelectedFolderId(null);
                        setAccountPopOpen(false);
                      }}
                    >
                      <span>Все папки</span>
                      {selectedFolderId == null ? (
                        <span style={{ color: "var(--accent)" }}>✓</span>
                      ) : null}
                    </button>
                    {folders.map((folder) => (
                      <button
                        key={folder.id}
                        type="button"
                        className="pop-item"
                        onClick={() => {
                          setSelectedFolderId(folder.id);
                          setAccountPopOpen(false);
                        }}
                      >
                        <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                          <Folder size={13} aria-hidden="true" />
                          {folder.title}
                        </span>
                        {selectedFolderId === folder.id ? (
                          <span style={{ color: "var(--accent)" }}>✓</span>
                        ) : null}
                      </button>
                    ))}
                  </>
                ) : null}
                <div className="pop-sep" />
                <button
                  type="button"
                  className="pop-item"
                  onClick={() => {
                    setShowArchived((v) => !v);
                    setAccountPopOpen(false);
                  }}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                    <Archive size={13} aria-hidden="true" />
                    {showArchived ? "Скрыть архив" : "Показать архив"}
                  </span>
                </button>
              </div>
            ) : null}
          </div>
        </div>

        {/* Session Switcher Strip */}
        {connectedAccounts.length > 0 ? (
          <div
            id="inbox-session-switcher"
            className="inbox-session-switcher"
            role="group"
            aria-label="Сессии Telegram и WhatsApp"
          >
            <button
              type="button"
              className={`chip inbox-session-pill${sessionFilter === "all" ? " is-active" : ""}`}
              data-session-filter="all"
              aria-pressed={sessionFilter === "all" ? "true" : "false"}
              onClick={() => onSessionChange("all")}
            >
              Все ({connectedAccounts.length})
            </button>
            {connectedAccounts.map((acc) => {
              const key = String(acc.id);
              const isAct = sessionFilter === key;
              const isWa = normalizeProvider(acc.provider) === "whatsapp";
              const label = accountDisplayHandle(acc);
              return (
                <button
                  key={acc.id}
                  type="button"
                  className={`chip inbox-session-pill${isAct ? " is-active" : ""}`}
                  data-session-filter={key}
                  aria-pressed={isAct ? "true" : "false"}
                  onClick={() => onSessionChange(key)}
                >
                  {isWa ? `WA · ${label}` : `TG · ${label}`}
                </button>
              );
            })}
          </div>
        ) : null}

        {/* Search Pill + ⌘K chip */}
        <form
          id="search-form"
          role="search"
          data-typing={query ? "true" : "false"}
          onSubmit={(ev) => {
            ev.preventDefault();
            onSearchSubmit();
          }}
          style={{ display: "flex", flexDirection: "column", gap: "6px" }}
        >
          <div className="search-row">
            <div className="search-pill">
              <Search
                size={14}
                style={{ color: "var(--text-muted, #6C727F)", flexShrink: 0 }}
                aria-hidden="true"
              />
              <input
                ref={searchInputRef}
                id="q"
                name="q"
                type="search"
                placeholder="Поиск или @"
                aria-label="Поиск по чатам и контактам"
                autoComplete="off"
                value={query}
                onChange={(ev) => onQueryChange(ev.target.value)}
              />
              {query ? (
                <button
                  type="button"
                  className="inbox-v2-clear-q"
                  aria-label="Очистить поиск"
                  onClick={() => {
                    onQueryChange("");
                    if (searchMode === "telegram") onSearchModeChange("crm");
                  }}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              ) : null}
              <button
                type="button"
                id="inbox-cmd-k-chip"
                className="kbd-chip"
                title="Командная палитра (⌘K)"
                onClick={() => onOpenCmdPalette?.()}
              >
                ⌘K
              </button>
              <button
                type="submit"
                className="kbd-chip"
                title="Найти"
                aria-label="Найти"
              >
                ↵
              </button>
            </div>
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "6px",
            }}
          >
            <div className="switch" id="search-mode" role="group" aria-label="Где искать">
              <button
                type="button"
                data-mode="crm"
                className={`btn ${searchMode === "crm" ? "secondary" : "ghost"} sm`}
                aria-pressed={searchMode === "crm" ? "true" : "false"}
                onClick={() => onSearchModeChange("crm")}
              >
                В CRM
              </button>
              <button
                type="button"
                data-mode="telegram"
                className={`btn ${searchMode === "telegram" ? "secondary" : "ghost"} sm`}
                aria-pressed={searchMode === "telegram" ? "true" : "false"}
                onClick={() => onSearchModeChange("telegram")}
              >
                В Telegram
              </button>
            </div>
          </div>

          {showChipNote ? (
            <p id="chip-note" className="hint" style={{ margin: 0 }}>
              В ответе поиска Telegram нет этого признака, поэтому список может опустеть.
            </p>
          ) : null}
        </form>

        {/* 4 Clean Filter Tabs */}
        <div className="filter-tabs-row" role="tablist" aria-label="Фильтр диалогов">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "all" && activeQueue === "all"}
            className={`filter-tab${activeTab === "all" && activeQueue === "all" ? " active" : ""}`}
            data-filter="all"
            onClick={() => handleTabClick("all")}
          >
            Все
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "awaiting_reply"}
            className={`filter-tab${activeTab === "awaiting_reply" ? " active" : ""}`}
            data-filter="awaiting_reply"
            data-chip="waiting"
            data-count={String(waitingCount)}
            aria-pressed={activeChips.includes("waiting") ? "true" : "false"}
            onClick={() => handleTabClick("awaiting_reply")}
          >
            Ждут ответ (<span className="chip-count" data-chip-count="waiting">{waitingCount}</span>)
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "waiting_videos"}
            className={`filter-tab${activeTab === "waiting_videos" ? " active" : ""}`}
            data-filter="waiting_videos"
            onClick={() => handleTabClick("waiting_videos")}
          >
            Видосы
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "videos_silent_24h"}
            className={`filter-tab${activeTab === "videos_silent_24h" ? " active" : ""}`}
            data-filter="videos_silent_24h"
            onClick={() => handleTabClick("videos_silent_24h")}
          >
            &gt;24ч
          </button>
        </div>

        {/* Active Vlad Queue or Folder banner when applied */}
        {activeQueue !== "all" || selectedFolderId != null ? (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "6px",
              flexWrap: "wrap",
            }}
          >
            {activeQueue !== "all" ? (
              <button
                type="button"
                className="chip-filter active"
                onClick={() => onQueueChange?.("all")}
                style={{
                  height: "24px",
                  fontSize: "11px",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "5px",
                }}
              >
                <Filter size={11} aria-hidden="true" />
                {QUEUE_LABELS[activeQueue] || activeQueue}
                <X size={11} aria-hidden="true" />
              </button>
            ) : null}
            {selectedFolderId != null ? (
              <button
                type="button"
                className="chip-filter active"
                onClick={() => setSelectedFolderId(null)}
                style={{
                  height: "24px",
                  fontSize: "11px",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "5px",
                }}
              >
                <Folder size={11} aria-hidden="true" />
                {folders.find((f) => f.id === selectedFolderId)?.title || "Папка"}
                <X size={11} aria-hidden="true" />
              </button>
            ) : null}
          </div>
        ) : syncedFolders.length > 0 ? (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "4px",
              overflowX: "auto",
              paddingBottom: "2px",
            }}
          >
            {syncedFolders.map((folder) => (
              <button
                key={folder.id}
                type="button"
                className="filter-tab"
                onClick={() => setSelectedFolderId(folder.id)}
                style={{ fontSize: "11px", height: "22px", padding: "0 7px" }}
              >
                {folder.title}
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {/* Dialog List Stream */}
      <div
        id="inbox-view"
        className="chat-list-scroll"
        data-state={effectiveViewState}
        aria-busy={effectiveViewState === "loading" ? "true" : "false"}
      >
        <div
          data-when="loading"
          className="skeleton"
          aria-hidden="true"
          hidden={effectiveViewState !== "loading"}
        >
          <span className="sk" />
          <span className="sk" />
          <span className="sk" />
        </div>
        <p data-when="empty" className="hint empty-state" hidden={effectiveViewState !== "empty"}>
          Разговоров на столе нет
        </p>
        <p data-when="none" className="hint empty-state" hidden={effectiveViewState !== "none"}>
          Ничего не найдено
        </p>
        <p
          data-when="error"
          id="inbox-error"
          className="msg"
          role="alert"
          hidden={effectiveViewState !== "error"}
        >
          {inboxError}
        </p>

        <ul
          data-when="filled"
          id="dialog-results"
          className="dialog-list"
          hidden={effectiveViewState !== "filled"}
        >
          {visibleFilteredDialogs.map((dialog, index) => {
            const dlgId = Number(dialog.id);
            const patch = localChatPatches[dlgId];
            const name = dialog.name || dialog.title || "Без имени";
            const ownerAcc =
              accounts.find((a) => Number(a.id) === Number(dialog.account_id)) || null;
            const provider = normalizeProvider(dialog.provider || ownerAcc?.provider);
            const userHandle = dialog.username
              ? `@${dialog.username.replace(/^@+/, "")}`
              : provider === "whatsapp" && dialog.phone
                ? dialog.phone
                : "без ника";
            const lead = matchLeadForDialog(dialog, leads) as ExtLeadItem | null;
            const isDraft = hasDraftForDialog(dialog);
            const previewRaw = dialog.last_message_preview || userHandle;
            const previewText =
              Number(dialog.last_from_peer || 0) === 0 && dialog.last_message_preview
                ? `Вы: ${dialog.last_message_preview}`
                : previewRaw;
            const isSelected = Number(selectedDialogId) === dlgId;

            const rawUnread = Number(patch?.unread ?? dialog.unread_count ?? 0);
            const clickedUnread = optimisticReadAtClick[dlgId];
            const unread =
              clickedUnread !== undefined && rawUnread === clickedUnread && patch?.unread === undefined
                ? 0
                : rawUnread;

            const stageKey = lead?.status || dialog.lead_status || "new";
            const stageLabel =
              stages.find((s) => s.key === stageKey)?.label || (stageKey ? stageKey : "CRM");
            const stageColor = STAGE_DOT_COLORS[stageKey] || "#8E8E93";
            const peerCount = dialog.peer_dialogs?.length || 1;
            const isPinned = patch?.pinned ?? Boolean(dialog.is_pinned_chat);
            const isMuted = patch?.muted ?? Boolean(dialog.muted);
            const online = isDialogOnline(dialog);
            const timeLabel =
              formatBubbleTime(dialog.last_message_at) || formatShortTime(dialog.last_message_at);

            return (
              <li
                key={dialog.id}
                className={index >= 12 ? "dialog-row-deferred" : undefined}
              >
                <button
                  type="button"
                  className={`dialog chat-row${isSelected ? " selected" : ""}${index >= 12 ? " dialog-row-deferred" : ""}`}
                  aria-current={isSelected ? "true" : "false"}
                  aria-label={unread ? `${name}, не прочитано, ${unread}` : `${name}, ${userHandle}`}
                  onClick={() => handleRowClick(dialog)}
                  onContextMenu={(ev) => {
                    ev.preventDefault();
                    setContextMenu({ x: ev.clientX, y: ev.clientY, dialog });
                  }}
                >
                  <span className="avatar dialog-avatar" aria-hidden="true">
                    <Avatar
                      src={dialog.avatar_url || `/api/dialogs/${dialog.id}/avatar`}
                      name={name}
                      size="md"
                      tooltip={false}
                      role="presentation"
                      aria-hidden="true"
                    />
                    {online ? <span className="online-dot" /> : null}
                  </span>

                  <span className="chat-row-body dialog-body-col">
                    <span className="chat-row-top dialog-name-row">
                      <span className="chat-name-wrap">
                        {hasWhatsappAccount ? (
                          <span
                            className={`channel-badge ${provider === "whatsapp" ? "channel-wa" : "channel-tg"}`}
                          >
                            {provider === "whatsapp" ? "WA" : "TG"}
                          </span>
                        ) : null}
                        <span className="name chat-name">{name}</span>
                        <span
                          className="stage-dot"
                          style={{ background: stageColor }}
                          title={`Стадия: ${stageLabel}`}
                        />
                        {peerCount > 1 ? (
                          <Badge variant="blue" label={`${peerCount} сессии`} />
                        ) : null}
                        {isDraft ? <Badge variant="warning" label="Черновик" /> : null}
                        {isPinned ? (
                          <Pin
                            size={11}
                            style={{ color: "var(--accent, #1E7CF5)", flexShrink: 0 }}
                            aria-hidden="true"
                          />
                        ) : null}
                        {isMuted ? (
                          <BellOff
                            size={11}
                            style={{ color: "var(--text-muted, #6C727F)", flexShrink: 0 }}
                            aria-hidden="true"
                          />
                        ) : null}
                      </span>
                      {timeLabel ? (
                        <time
                          className="chat-time dialog-time-stamp"
                          dateTime={dialog.last_message_at || ""}
                        >
                          {timeLabel}
                        </time>
                      ) : null}
                    </span>

                    <span className="chat-row-bottom">
                      <span className="preview chat-preview">{previewText}</span>
                      {unread > 0 ? <span className="count unread-badge">{unread}</span> : null}
                    </span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </div>

      {/* Right-click Dialog Context Menu */}
      {contextMenu ? (
        <div
          ref={ctxMenuRef}
          className="floating-popover open"
          role="menu"
          aria-label="Действия с диалогом"
          style={{
            position: "fixed",
            left: `${Math.min(contextMenu.x, window.innerWidth - 230)}px`,
            top: `${Math.min(contextMenu.y, window.innerHeight - 190)}px`,
            minWidth: "216px",
            zIndex: 230,
          }}
        >
          {(() => {
            const dlg = contextMenu.dialog;
            const patch = localChatPatches[Number(dlg.id)];
            const isUnread = Number(patch?.unread ?? dlg.unread_count ?? 0) > 0;
            const isPinned = patch?.pinned ?? Boolean(dlg.is_pinned_chat);
            const isMuted = patch?.muted ?? Boolean(dlg.muted);
            const isArchived = patch?.archived ?? Boolean(dlg.archived);
            return (
              <>
                <button
                  type="button"
                  className="pop-item"
                  onClick={() => handleCtxAction(dlg, isUnread ? "read" : "unread")}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                    <CheckCheck size={14} aria-hidden="true" />
                    {isUnread ? "Отметить прочитанным" : "Пометить непрочитанным"}
                  </span>
                </button>
                <button
                  type="button"
                  className="pop-item"
                  onClick={() => handleCtxAction(dlg, "pin")}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                    <Pin size={14} aria-hidden="true" />
                    {isPinned ? "Открепить" : "Закрепить сверху"}
                  </span>
                </button>
                <button
                  type="button"
                  className="pop-item"
                  onClick={() => handleCtxAction(dlg, "mute")}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                    <BellOff size={14} aria-hidden="true" />
                    {isMuted ? "Включить уведомления" : "Без звука 8ч"}
                  </span>
                </button>
                <div className="pop-sep" />
                <button
                  type="button"
                  className="pop-item"
                  onClick={() => handleCtxAction(dlg, "archive")}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                    <Archive size={14} aria-hidden="true" />
                    {isArchived ? "Вернуть из архива" : "В архив"}
                  </span>
                </button>
              </>
            );
          })()}
        </div>
      ) : null}

      {/* New Chat Modal */}
      {newChatOpen ? (
        <div
          id="inbox-new-chat-modal"
          className="modal-backdrop open"
          onMouseDown={(ev) => {
            if (ev.target === ev.currentTarget) setNewChatOpen(false);
          }}
        >
          <form
            className="cmd-palette"
            style={{ width: "420px", padding: "18px", gap: "14px" }}
            onSubmit={handleCreateNewChat}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <strong style={{ fontSize: "15px", fontWeight: 600 }}>Новый чат Telegram</strong>
              <button
                type="button"
                className="comp-btn"
                aria-label="Закрыть"
                onClick={() => setNewChatOpen(false)}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
              <input
                className="modal-input"
                type="text"
                autoFocus
                placeholder="@username или +7 999 000-00-00"
                value={newChatHandle}
                onChange={(ev) => setNewChatHandle(ev.target.value)}
                required
              />
              <input
                className="modal-input"
                type="text"
                placeholder="Имя и компания (например: Олег · BrandLab)"
                value={newChatName}
                onChange={(ev) => setNewChatName(ev.target.value)}
              />
              {connectedAccounts.length > 1 ? (
                <select
                  className="modal-input"
                  value={newChatAccountId}
                  onChange={(ev) => setNewChatAccountId(ev.target.value)}
                >
                  {connectedAccounts.map((acc) => (
                    <option key={acc.id} value={String(acc.id)}>
                      {accountDisplayHandle(acc)}
                    </option>
                  ))}
                </select>
              ) : null}
              {newChatErr ? (
                <div style={{ fontSize: "12px", color: "var(--red, #FF453A)" }}>{newChatErr}</div>
              ) : null}
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}>
              <button
                type="button"
                className="btn-subtle"
                onClick={() => setNewChatOpen(false)}
              >
                Отмена
              </button>
              <button type="submit" className="btn-primary" disabled={creatingChat || !newChatHandle.trim()}>
                {creatingChat ? "Открываем..." : "Открыть чат"}
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </section>
  );
}
