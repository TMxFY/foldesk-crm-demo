import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Avatar } from "@astryxdesign/core/Avatar";
import {
  Archive,
  BellOff,
  Check,
  CheckCheck,
  Filter,
  Folder,
  Pin,
  RefreshCw,
  Search,
  SquarePen,
  User,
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
  normalizeDialogStamp,
  normalizeProvider,
  resolveSenderAccountMeta,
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

const AI_INTENT_BADGES: Record<string, { label: string; cls: string; title: string }> = {
  hot_positive: {
    label: "🔥 Горячий",
    cls: "intent-hot",
    title: "AI-триаж: горячий позитивный ответ",
  },
  pricing_question: {
    label: "💰 Цена",
    cls: "intent-price",
    title: "AI-триаж: вопрос о цене",
  },
  demo_request: {
    label: "📅 Демо",
    cls: "intent-demo",
    title: "AI-триаж: запрос демо / созвона",
  },
  later_ooo: {
    label: "⏰ OOO",
    cls: "intent-ooo",
    title: "AI-триаж: вернётся позже / OOO",
  },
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

  // Fetch Telegram folders only when Inbox host is visible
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

  const leadLookup = useMemo(() => {
    const byId = new Map<number, ExtLeadItem>();
    const byUsername = new Map<string, ExtLeadItem>();
    const byPhoneDigits = new Map<string, ExtLeadItem>();
    const byTgId = new Map<number, ExtLeadItem[]>();
    for (const raw of leads) {
      const lead = raw as ExtLeadItem;
      if (lead.id != null && !byId.has(Number(lead.id))) {
        byId.set(Number(lead.id), lead);
      }
      const cleanUser = String(lead.username || "").replace(/^@+/, "").toLowerCase();
      if (cleanUser && !byUsername.has(cleanUser)) {
        byUsername.set(cleanUser, lead);
      }
      const phoneDigits = String(lead.phone || "").replace(/\D+/g, "");
      if (phoneDigits && !byPhoneDigits.has(phoneDigits)) {
        byPhoneDigits.set(phoneDigits, lead);
      }
      if (lead.telegram_user_id != null) {
        const tgId = Number(lead.telegram_user_id);
        const bucket = byTgId.get(tgId);
        if (bucket) bucket.push(lead);
        else byTgId.set(tgId, [lead]);
      }
    }
    return { byId, byUsername, byPhoneDigits, byTgId };
  }, [leads]);

  const lookupLeadForDialog = useCallback(
    (dialog: DialogItem | null | undefined): ExtLeadItem | null => {
      if (!dialog) return null;
      if (dialog.lead_id) {
        const byIdMatch = leadLookup.byId.get(Number(dialog.lead_id));
        if (byIdMatch) return byIdMatch;
      }
      const dlgTgId = dialog.telegram_user_id ?? dialog.peer_id;
      if (dlgTgId != null) {
        const candidates = leadLookup.byTgId.get(Number(dlgTgId));
        if (candidates) {
          const matched = candidates.find(
            (lead) =>
              !(
                lead.account_id &&
                dialog.account_id &&
                Number(lead.account_id) !== Number(dialog.account_id)
              ),
          );
          if (matched) return matched;
        }
      }
      const cleanUser = String(dialog.username || "").replace(/^@+/, "").toLowerCase();
      if (cleanUser) {
        const byUserMatch = leadLookup.byUsername.get(cleanUser);
        if (byUserMatch) return byUserMatch;
      }
      const phoneDigits = String(dialog.phone || "").replace(/\D+/g, "");
      if (phoneDigits) {
        const byPhoneMatch = leadLookup.byPhoneDigits.get(phoneDigits);
        if (byPhoneMatch) return byPhoneMatch;
      }
      return null;
    },
    [leadLookup],
  );

  const visibleFilteredDialogs = useMemo(() => {
    const extDialogs = dialogs as ExtDialogItem[];
    const list = extDialogs.filter((rawDlg) => {
      const patch = localChatPatches[Number(rawDlg.id)];
      const isArchived = patch?.archived ?? Boolean(rawDlg.archived);
      if (isArchived && !showArchived) return false;

      const lead = lookupLeadForDialog(rawDlg);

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
    localChatPatches,
    lookupLeadForDialog,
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
    showArchived ||
    activeChips.includes("hot_sla") ||
    activeChips.includes("ghosting_rescue");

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
    if (tab === "all") {
      if (activeChips.includes("hot_sla")) onToggleChip("hot_sla");
      if (activeChips.includes("ghosting_rescue")) onToggleChip("ghosting_rescue");
      if (activeQueue !== "all") {
        onQueueChange?.("all");
      }
    }
  };

  const handleSmartTriageChip = (chip: "hot_sla" | "ghosting_rescue") => {
    if (activeTab !== "all") {
      setActiveTab("all");
    }
    onToggleChip(chip);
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
  const hotSlaCount = Number(counts.hot_sla ?? 0) || 0;
  const ghostingCount = Number(counts.ghosting_rescue ?? 0) || 0;
  const hotSlaActive = activeChips.includes("hot_sla");
  const ghostingActive = activeChips.includes("ghosting_rescue");
  const showSearchModeStrip = query.trim().length > 0 || searchMode === "telegram";

  return (
    <section
      id="s04"
      className="surface-box pane-col inbox-v2-left chat-list-pane"
      aria-labelledby="s04-title"
    >
      <h2 id="s04-title" className="sr-only">
        Чаты
      </h2>

      {/* Exactly 2 ultra-clean header rows matching concept-1-telegram-macos */}
      <div className="chat-list-top">
        {/* Row 1: Search pill + ✎ New Chat + 👤 Sessions/Filters popover */}
        <form
          id="search-form"
          role="search"
          data-typing={query ? "true" : "false"}
          onSubmit={(ev) => {
            ev.preventDefault();
            onSearchSubmit();
          }}
          style={{ display: "flex", flexDirection: "column", gap: "6px", position: "relative" }}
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
                placeholder="Поиск или ⌘K"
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
              ) : (
                <button
                  type="button"
                  id="inbox-cmd-k-chip"
                  className="kbd-chip"
                  title="Командная палитра (⌘K)"
                  onClick={() => onOpenCmdPalette?.()}
                >
                  ⌘K
                </button>
              )}
            </div>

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
              <SquarePen size={15} aria-hidden="true" />
            </button>

            <button
              ref={accountBtnRef}
              type="button"
              id="inbox-account-filter-btn"
              className={`list-icon-btn${
                sessionFilter !== "all" || selectedFolderId != null || showArchived ? " filtered" : ""
              }`}
              title={
                deadAccounts.length > 0
                  ? `Сессии и фильтры (отключено аккаунтов: ${deadAccounts.length})`
                  : "Сессии TG, режим и папки"
              }
              aria-label="Сессии и фильтры"
              aria-expanded={accountPopOpen ? "true" : "false"}
              onClick={() => setAccountPopOpen((v) => !v)}
              style={{ position: "relative" }}
            >
              <User size={15} aria-hidden="true" />
              {deadAccounts.length > 0 ? <span className="account-warn-dot" /> : null}
            </button>
          </div>

          {/* Search mode toggle ONLY while typing or in Telegram search mode */}
          {showSearchModeStrip ? (
            <div className="search-mode-inline-row">
              <div className="switch" id="search-mode" role="group" aria-label="Где искать">
                <button
                  type="button"
                  data-mode="crm"
                  className={`filter-tab${searchMode === "crm" ? " active" : ""}`}
                  aria-pressed={searchMode === "crm" ? "true" : "false"}
                  onClick={() => onSearchModeChange("crm")}
                >
                  В CRM
                </button>
                <button
                  type="button"
                  data-mode="telegram"
                  className={`filter-tab${searchMode === "telegram" ? " active" : ""}`}
                  aria-pressed={searchMode === "telegram" ? "true" : "false"}
                  onClick={() => onSearchModeChange("telegram")}
                >
                  В Telegram
                </button>
              </div>
              {searchMode === "telegram" ? (
                <button type="submit" className="kbd-chip" title="Найти в Telegram">
                  ↵ Найти
                </button>
              ) : null}
            </div>
          ) : null}

          {showChipNote ? (
            <p id="chip-note" className="hint" style={{ margin: 0, fontSize: "11px" }}>
              В ответе поиска Telegram нет этого признака, поэтому список может опустеть.
            </p>
          ) : null}

          {/* Sessions / Mode / Folders Popover */}
          {accountPopOpen ? (
            <div
              ref={accountPopRef}
              className="floating-popover open"
              style={{
                position: "absolute",
                top: "38px",
                right: 0,
                minWidth: "264px",
                zIndex: 130,
              }}
            >
              <div className="pop-section-label">Сессии ({connectedAccounts.length})</div>
              <div
                id="inbox-session-switcher"
                className="inbox-session-switcher"
                role="group"
                aria-label="Сессии Telegram и WhatsApp"
                style={{ padding: "2px 6px 6px" }}
              >
                <button
                  type="button"
                  className={`chip inbox-session-pill${sessionFilter === "all" ? " is-active" : ""}`}
                  data-session-filter="all"
                  aria-pressed={sessionFilter === "all" ? "true" : "false"}
                  onClick={() => {
                    onSessionChange("all");
                    setAccountPopOpen(false);
                  }}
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
                      className={`chip inbox-session-pill${isAct ? " is-active" : ""}${
                        isAccountDead(acc) ? " is-unhealthy" : ""
                      }`}
                      data-session-filter={key}
                      aria-pressed={isAct ? "true" : "false"}
                      onClick={() => {
                        onSessionChange(key);
                        setAccountPopOpen(false);
                      }}
                    >
                      {isWa ? `WA · ${label}` : `TG · ${label}`}
                    </button>
                  );
                })}
              </div>

              <div className="pop-sep" />
              <div className="pop-section-label">Режим списка</div>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "4px", padding: "0 6px 4px" }}>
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

              {!showSearchModeStrip ? (
                <>
                  <div className="pop-sep" />
                  <div className="pop-section-label">Поиск</div>
                  <div
                    id="search-mode"
                    role="group"
                    aria-label="Где искать"
                    style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "4px", padding: "0 6px 4px" }}
                  >
                    <button
                      type="button"
                      data-mode="crm"
                      className="pop-item"
                      aria-pressed="true"
                      onClick={() => {
                        onSearchModeChange("crm");
                        setAccountPopOpen(false);
                      }}
                      style={{
                        justifyContent: "center",
                        background: "var(--accent-soft)",
                        color: "var(--accent)",
                      }}
                    >
                      В CRM
                    </button>
                    <button
                      type="button"
                      data-mode="telegram"
                      className="pop-item"
                      aria-pressed="false"
                      onClick={() => {
                        onSearchModeChange("telegram");
                        setAccountPopOpen(false);
                        searchInputRef.current?.focus();
                      }}
                      style={{ justifyContent: "center" }}
                    >
                      В Telegram
                    </button>
                  </div>
                </>
              ) : null}

              {folders.length > 0 ? (
                <>
                  <div className="pop-sep" />
                  <div className="pop-section-label">Папки Telegram</div>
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
                id="tg-web-sync-btn"
                className="pop-item"
                disabled={syncing}
                onClick={() => {
                  onSyncNow();
                  setAccountPopOpen(false);
                }}
              >
                <span style={{ display: "inline-flex", alignItems: "center", gap: "7px" }}>
                  <RefreshCw size={13} className={syncing ? "spin-icon" : undefined} aria-hidden="true" />
                  {syncing ? "Синхронизация..." : "Синхронизировать чаты"}
                </span>
              </button>
              <button
                type="button"
                className="pop-item"
                onClick={() => {
                  setShowArchived((v) => !v);
                  setAccountPopOpen(false);
                }}
              >
                <span style={{ display: "inline-flex", alignItems: "center", gap: "7px" }}>
                  <Archive size={13} aria-hidden="true" />
                  {showArchived ? "Скрыть архив" : "Показать архив"}
                </span>
              </button>
              <button
                type="button"
                id="inbox-connect-account-btn"
                className="pop-item"
                onClick={() => {
                  setAccountPopOpen(false);
                  window.__CRM_BRIDGE__?.openAccountsModal?.({
                    openAuth: true,
                    reauth: deadAccounts.length > 0,
                  });
                }}
              >
                <span style={{ display: "inline-flex", alignItems: "center", gap: "7px" }}>
                  <UserPlus size={13} aria-hidden="true" />
                  {deadAccounts.length > 0
                    ? `Переподключить (${deadAccounts.length})`
                    : "Подключить аккаунт"}
                </span>
              </button>
            </div>
          ) : null}
        </form>

        {/* Row 2: 4 clean filter pills matching v3-c1-inbox-dark.png */}
        <div className="filter-tabs-row" role="tablist" aria-label="Фильтр диалогов">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "all" && activeQueue === "all" && !hotSlaActive && !ghostingActive}
            className={`filter-tab${activeTab === "all" && activeQueue === "all" && !hotSlaActive && !ghostingActive ? " active" : ""}`}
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
            Ждут ответ
            <span className="sr-only chip-count" data-chip-count="waiting">
              {waitingCount}
            </span>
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

        {/* Smart AI Triage Chips (strictly additive) */}
        <div className="ai-triage-chips-row" role="group" aria-label="AI-триаж и SLA">
          <button
            type="button"
            className={`ai-triage-chip chip-hot-sla${hotSlaActive ? " active" : ""}`}
            data-chip="hot_sla"
            data-count={String(hotSlaCount)}
            aria-pressed={hotSlaActive ? "true" : "false"}
            title="Горячие ответы и SLA предупреждения (5м / 15м)"
            onClick={() => handleSmartTriageChip("hot_sla")}
          >
            <span aria-hidden="true">🔥</span>
            <span>Горячие / SLA</span>
            <span
              className={hotSlaCount > 0 ? "ai-chip-count" : "sr-only"}
              data-chip-count="hot_sla"
            >
              {hotSlaCount}
            </span>
          </button>
          <button
            type="button"
            className={`ai-triage-chip chip-ghosting${ghostingActive ? " active" : ""}`}
            data-chip="ghosting_rescue"
            data-count={String(ghostingCount)}
            aria-pressed={ghostingActive ? "true" : "false"}
            title="Тёплые диалоги с тишиной 48–72ч после позитивного ответа"
            onClick={() => handleSmartTriageChip("ghosting_rescue")}
          >
            <span aria-hidden="true">👻</span>
            <span>Ghosting 48–72ч</span>
            <span
              className={ghostingCount > 0 ? "ai-chip-count" : "sr-only"}
              data-chip-count="ghosting_rescue"
            >
              {ghostingCount}
            </span>
          </button>
        </div>

        {/* Active Vlad Queue or Folder banner ONLY when explicitly selected */}
        {activeQueue !== "all" || selectedFolderId != null ? (
          <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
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
          {visibleFilteredDialogs.map((dialog) => {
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
            const lead = lookupLeadForDialog(dialog);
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
              <li key={dialog.id} className="dialog-row-deferred">
                <button
                  type="button"
                  className={`dialog chat-row dialog-row-deferred${isSelected ? " selected" : ""}`}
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
                        {hasWhatsappAccount && provider === "whatsapp" ? (
                          <span className="channel-badge channel-wa">WA</span>
                        ) : null}
                        <span className="name chat-name">{name}</span>
                        <span
                          className="stage-dot"
                          style={{ background: stageColor }}
                          title={`Стадия: ${stageLabel}`}
                        />
                        {peerCount > 1 ? (
                          <span className="dialog-peer-micro" title={`${peerCount} сессии`}>
                            <span className="sr-only">{`${peerCount} сессии`}</span>
                          </span>
                        ) : null}
                        {isPinned ? (
                          <Pin
                            size={10}
                            style={{ color: "var(--text-muted)", flexShrink: 0 }}
                            aria-hidden="true"
                          />
                        ) : null}
                        {isMuted ? (
                          <BellOff
                            size={10}
                            style={{ color: "var(--text-muted)", flexShrink: 0 }}
                            aria-hidden="true"
                          />
                        ) : null}
                      </span>
                      {timeLabel ||
                      (Number(dialog.last_from_peer || 0) === 0 &&
                        Boolean(dialog.last_message_preview)) ? (
                        <span className="chat-row-meta-right">
                          {Number(dialog.last_from_peer || 0) === 0 &&
                          Boolean(dialog.last_message_preview) ? (
                            <span
                              className={`chat-read-check${dialog.last_message_is_read ? " is-read" : ""}`}
                              title={
                                dialog.last_message_is_read
                                  ? "Лид прочитал"
                                  : "Лид ещё не прочитал"
                              }
                            >
                              {dialog.last_message_is_read ? (
                                <CheckCheck size={14} strokeWidth={2.4} aria-hidden="true" />
                              ) : (
                                <Check size={13} strokeWidth={2} aria-hidden="true" />
                              )}
                            </span>
                          ) : null}
                          {timeLabel ? (
                            <time
                              className="chat-time dialog-time-stamp"
                              dateTime={dialog.last_message_at || ""}
                            >
                              {timeLabel}
                            </time>
                          ) : null}
                        </span>
                      ) : null}
                    </span>

                    <span className="chat-row-bottom">
                      <span className="preview chat-preview">
                        {isDraft ? (
                          <>
                            <span className="draft-inline-tag">Черновик: </span>
                            {previewText}
                          </>
                        ) : (
                          previewText
                        )}
                      </span>
                      {unread > 0 ? <span className="count unread-badge">{unread}</span> : null}
                    </span>

                    {(() => {
                      const intentKey = String(dialog.ai_intent || "").trim().toLowerCase();
                      const intentBadge = AI_INTENT_BADGES[intentKey] || null;
                      const slaRaw = String(dialog.sla_level || "none").trim().toLowerCase();
                      const hasSla = slaRaw === "warn_5m" || slaRaw === "breach_15m";
                      const slaMins = Math.max(
                        slaRaw === "breach_15m" ? 15 : 5,
                        Math.round(Number(dialog.sla_wait_minutes ?? (slaRaw === "breach_15m" ? 15 : 5))),
                      );
                      const isGhost = Boolean(dialog.is_ghosting_rescue);
                      const senderAcc = resolveSenderAccountMeta({
                        username: dialog.account_username,
                        name: dialog.account_name,
                        phone: dialog.account_phone,
                        accountId: dialog.account_id,
                        accounts,
                      });
                      const peerHandlesTooltip =
                        peerCount > 1 && dialog.peer_dialogs?.length
                          ? dialog.peer_dialogs
                              .map((p) => {
                                const m = resolveSenderAccountMeta({
                                  username: p.account_username,
                                  name: p.account_name,
                                  accountId: p.account_id,
                                  accounts,
                                });
                                return m.handle;
                              })
                              .filter(Boolean)
                              .join(", ")
                          : senderAcc.title;
                      if (!senderAcc.handle && !intentBadge && !hasSla && !isGhost) return null;
                      return (
                        <span className="chat-row-ai-badges">
                          {senderAcc.handle ? (
                            <span
                              className="chat-row-account-pill"
                              data-account-handle={senderAcc.handle}
                              title={peerHandlesTooltip || senderAcc.title}
                            >
                              {senderAcc.handle}
                              {peerCount > 1 ? ` +${peerCount - 1}` : ""}
                            </span>
                          ) : null}
                          {intentBadge ? (
                            <span
                              className={`ai-intent-pill ${intentBadge.cls}`}
                              data-ai-intent={intentKey}
                              title={intentBadge.title}
                            >
                              {intentBadge.label}
                            </span>
                          ) : null}
                          {hasSla ? (
                            <span
                              className={`sla-pill ${slaRaw === "breach_15m" ? "sla-breach" : "sla-warn"}`}
                              data-sla-level={slaRaw}
                              title={
                                slaRaw === "breach_15m"
                                  ? `SLA просрочен (>15 мин): ждёт ответа ${slaMins} мин`
                                  : `SLA предупреждение (>5 мин): ждёт ответа ${slaMins} мин`
                              }
                            >
                              {slaRaw === "breach_15m" ? `SLA ${slaMins}м` : `⏱ ${slaMins}м`}
                            </span>
                          ) : null}
                          {isGhost && !hasSla ? (
                            <span
                              className="ai-intent-pill intent-ghost"
                              data-ghosting-rescue="true"
                              title="Тёплый лид молчит 48–72ч — нужен мягкий бамп"
                            >
                              👻 48ч+
                            </span>
                          ) : null}
                        </span>
                      );
                    })()}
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
