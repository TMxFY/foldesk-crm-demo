import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  addLeadNoteApi,
  createInternalNote,
  createLeadApi,
  createSnippetApi,
  deleteDialogMessage,
  deleteSnippetApi,
  editDialogMessage,
  enrichLeadApi,
  fetchAccountsApi,
  fetchClientProfile,
  fetchDialogMessages,
  fetchFoldersApi,
  fetchInbox,
  fetchInternalNotes,
  fetchLeadCard,
  fetchLeadsApi,
  fetchNotifications,
  fetchSnippetsApi,
  fetchStagesApi,
  forwardDialogMessage,
  invalidateDialogMessagesCache,
  markDialogReadApi,
  markDialogUnreadApi,
  markNotificationsRead,
  openDialogByLeadApi,
  patchLeadApi,
  pinDialogMessage,
  runVideoMacro,
  searchTelegramInbox,
  sendAndSnoozeMessage,
  sendDialogMedia,
  sendDialogMediaMultipart,
  sendDialogMessage,
  sendPresenceHeartbeat,
  sendTypingAction,
  setDialogChatState,
  startDirectDialogApi,
  switchDialogAccountApi,
  syncInboxNow,
  toggleMessageReaction,
  transcribeDialogMessage,
} from "../api";
import type {
  AccountItem,
  ChipKey,
  ClientProfileData,
  DialogItem,
  FolderItem,
  InboxCounts,
  InboxMode,
  InboxResponsePayload,
  InboxViewState,
  InternalNoteItem,
  LeadItem,
  MessageItem,
  MessageReaction,
  NotificationItem,
  PresenceItem,
  SearchMode,
  SnippetItem,
  StageItem,
  ThreadViewState,
  VladQueueKey,
} from "../types";
import {
  DEFAULT_STAGES,
  isAccountDead,
  isDialogWaitingOurAnswer,
  isLeadStatusClosed,
  matchLeadForDialog,
  messageIdentityKey,
  normalizeDialogStamp,
  normalizeProvider,
  sortDialogsByRecency,
} from "../utils/format";
import { draftKeyForDialog, listDraftKeysSnapshot, writeDraft } from "../utils/drafts";

const EMPTY_COUNTS: InboxCounts = {
  waiting: 0,
  our_turn: 0,
  unread: 0,
  muted: 0,
  waiting_videos: 0,
  videos_silent_24h: 0,
  whales: 0,
  hot_sla: 0,
  ghosting_rescue: 0,
};

const HOT_AI_INTENTS = new Set(["hot_positive", "pricing_question", "demo_request"]);

function isHotSlaDialog(d: DialogItem, lead: LeadItem | null): boolean {
  if (
    isLeadStatusClosed(
      lead?.status || d.lead_status,
      lead?.airtable_status || d.lead_airtable_status,
    )
  ) {
    return false;
  }
  const sla = String(d.sla_level || "none").trim().toLowerCase();
  if (sla === "warn_5m" || sla === "breach_15m") return true;
  const intent = String(d.ai_intent || "").trim().toLowerCase();
  if (HOT_AI_INTENTS.has(intent)) return true;
  return false;
}

function isGhostingRescueDialog(d: DialogItem, lead?: LeadItem | null): boolean {
  if (
    isLeadStatusClosed(
      lead?.status || d.lead_status,
      lead?.airtable_status || d.lead_airtable_status,
    )
  ) {
    return false;
  }
  return Boolean(d.is_ghosting_rescue);
}

function doesDialogMatchLead(row: DialogItem, lead: LeadItem): boolean {
  if (row.lead_id != null && Number(row.lead_id) === Number(lead.id)) return true;
  const dlgTgId = row.telegram_user_id ?? row.peer_id;
  if (dlgTgId != null && lead.telegram_user_id != null && Number(dlgTgId) === Number(lead.telegram_user_id)) {
    return true;
  }
  const rowU = String(row.username || "").replace(/^@+/, "").trim().toLowerCase();
  const leadU = String(lead.username || "").replace(/^@+/, "").trim().toLowerCase();
  return Boolean(rowU && leadU && rowU === leadU);
}

const MESSAGE_PAGE_LIMIT = 50;

function notifyToast(message: string, kind: "ok" | "error" = "ok"): void {
  if (window.__CRM_BRIDGE__?.showToast) {
    window.__CRM_BRIDGE__.showToast(message, kind);
    return;
  }
  const el = document.querySelector("#toast") as HTMLElement | null;
  if (!el) return;
  el.textContent = message;
  el.dataset.kind = kind;
  el.hidden = false;
  window.setTimeout(() => {
    el.hidden = true;
  }, 3200);
}

function syncWorkspaceTotal(total: number): void {
  if (window.__CRM_BRIDGE__?.setWorkspaceDialogsTotal) {
    window.__CRM_BRIDGE__.setWorkspaceDialogsTotal(total);
    return;
  }
  const node = document.querySelector("#stat-dialogs");
  if (node) node.textContent = String(total);
}

function syncLivePill(ok: boolean): void {
  if (window.__CRM_BRIDGE__?.setLiveStatus) {
    window.__CRM_BRIDGE__.setLiveStatus(ok);
    return;
  }
  const node = document.querySelector("#inbox-live") as HTMLElement | null;
  if (!node) return;
  node.dataset.live = ok ? "on" : "off";
  node.textContent = ok ? "Список обновляется сам" : "Список не обновляется";
}

function isSilent24hDialog(d: DialogItem, lead: LeadItem | null): boolean {
  const vStatus = String(lead?.video_status || d.video_status || "").trim();
  if (vStatus === "videos_silent_24h") return true;
  if (vStatus === "videos_sent" && Number(d.last_from_peer || 0) === 0) {
    const sentIso = lead?.videos_sent_at || d.videos_sent_at || d.last_message_at;
    if (sentIso) {
      const ms = Date.parse(normalizeDialogStamp(sentIso));
      if (!Number.isNaN(ms) && Date.now() - ms >= 24 * 3600 * 1000) {
        return true;
      }
    }
  }
  return false;
}

function dialogMatchesQueue(d: DialogItem, queue: VladQueueKey, lead: LeadItem | null): boolean {
  if (queue === "all") return true;
  if (
    isLeadStatusClosed(
      lead?.status || d.lead_status,
      lead?.airtable_status || d.lead_airtable_status,
    )
  ) {
    return false;
  }
  if (queue === "unread") return Number(d.unread_count || 0) > 0;
  if (queue === "waiting_videos") {
    return String(lead?.video_status || d.video_status || "").trim() === "waiting_videos";
  }
  if (queue === "videos_silent_24h") {
    return isSilent24hDialog(d, lead);
  }
  if (queue === "whales") {
    return Number(lead?.amount ?? d.lead_amount ?? 0) >= 5000;
  }
  return true;
}

function sortDialogsWithPinned(rows: DialogItem[]): DialogItem[] {
  const recencySorted = sortDialogsByRecency(rows);
  const pinned: DialogItem[] = [];
  const regular: DialogItem[] = [];
  for (const d of recencySorted) {
    if (Boolean(d.is_pinned_chat)) pinned.push(d);
    else regular.push(d);
  }
  return [...pinned, ...regular];
}

function computeLocalCounts(
  dialogs: DialogItem[],
  sessionFilter: string,
  leads: LeadItem[],
): InboxCounts {
  const counts: InboxCounts = {
    waiting: 0,
    our_turn: 0,
    unread: 0,
    muted: 0,
    waiting_videos: 0,
    videos_silent_24h: 0,
    whales: 0,
    hot_sla: 0,
    ghosting_rescue: 0,
  };
  for (const d of dialogs) {
    if (Boolean(d.archived)) continue;
    if (sessionFilter !== "all") {
      const targetId = Number(sessionFilter);
      const matchesOwn = Number(d.account_id) === targetId;
      const matchesPeer = Boolean(d.peer_dialogs?.some((p) => Number(p.account_id) === targetId));
      if (!matchesOwn && !matchesPeer) continue;
    }
    const lead = matchLeadForDialog(d, leads);
    if (isDialogWaitingOurAnswer(d, lead)) counts.waiting += 1;
    if (Number(d.last_from_peer || 0) === 0) counts.our_turn += 1;
    if (Number(d.unread_count || 0) > 0) counts.unread += 1;
    if (Boolean(d.muted)) counts.muted += 1;
    if (dialogMatchesQueue(d, "waiting_videos", lead)) counts.waiting_videos = (counts.waiting_videos || 0) + 1;
    if (dialogMatchesQueue(d, "videos_silent_24h", lead)) {
      counts.videos_silent_24h = (counts.videos_silent_24h || 0) + 1;
    }
    if (dialogMatchesQueue(d, "whales", lead)) counts.whales = (counts.whales || 0) + 1;
    if (isHotSlaDialog(d, lead)) counts.hot_sla = (counts.hot_sla || 0) + 1;
    if (isGhostingRescueDialog(d, lead)) counts.ghosting_rescue = (counts.ghosting_rescue || 0) + 1;
  }
  return counts;
}

function resolveCountsFromResponse(
  res: InboxResponsePayload,
  sessionFilter: string,
  connectedCount: number,
  fallbackPool: DialogItem[],
  leads: LeadItem[],
): InboxCounts {
  const local = computeLocalCounts(fallbackPool, sessionFilter, leads);
  const useAll = sessionFilter === "all" && connectedCount > 1;
  const incoming = useAll && res.all_counts ? res.all_counts : res.counts;
  if (incoming) {
    const waitingVal =
      incoming.waiting_active != null
        ? Number(incoming.waiting_active)
        : incoming.waiting != null
          ? Number(incoming.waiting)
          : local.waiting;
    return {
      waiting: waitingVal,
      our_turn: Number(incoming.our_turn || 0),
      unread: Number(incoming.unread || 0),
      muted: Number(incoming.muted || 0),
      waiting_videos:
        incoming.waiting_videos != null ? Number(incoming.waiting_videos) : local.waiting_videos,
      videos_silent_24h:
        incoming.videos_silent_24h != null
          ? Number(incoming.videos_silent_24h)
          : local.videos_silent_24h,
      whales: incoming.whales != null ? Number(incoming.whales) : local.whales,
      hot_sla: incoming.hot_sla != null ? Number(incoming.hot_sla) : local.hot_sla,
      ghosting_rescue:
        incoming.ghosting_rescue != null
          ? Number(incoming.ghosting_rescue)
          : local.ghosting_rescue,
    };
  }
  return local;
}

function unifiedGroupKey(dialog: DialogItem): string {
  const provider = normalizeProvider(dialog.provider);
  if (dialog.lead_id != null) {
    return `${provider}:lead:${Number(dialog.lead_id)}`;
  }
  const peerId = dialog.peer_id ?? dialog.telegram_user_id;
  if (peerId != null) {
    return `${provider}:peer:${Number(peerId)}`;
  }
  const uname = String(dialog.username || "").trim().replace(/^@+/, "").toLowerCase();
  if (uname) {
    return `${provider}:uname:${uname}`;
  }
  return `${provider}:dlg:${Number(dialog.id)}`;
}

function findUnifiedPrimaryId(
  dialogsById: Record<number, DialogItem>,
  order: number[],
  incoming: DialogItem,
): number | null {
  const dlgId = Number(incoming.id);
  if (order.includes(dlgId) && dialogsById[dlgId]) {
    return dlgId;
  }
  for (const primaryId of order) {
    const primary = dialogsById[primaryId];
    if (!primary) continue;
    if (primary.peer_dialogs?.some((p) => Number(p.dialog_id) === dlgId)) {
      return primaryId;
    }
  }
  const targetKey = unifiedGroupKey(incoming);
  for (const primaryId of order) {
    const primary = dialogsById[primaryId];
    if (!primary) continue;
    if (unifiedGroupKey(primary) === targetKey) {
      return primaryId;
    }
  }
  return null;
}

function patchGroupWithRawDialog(
  primaryRow: DialogItem,
  incoming: DialogItem,
  leads: LeadItem[],
  pendingReadIds: Set<number>,
): DialogItem {
  const primaryId = Number(primaryRow.id);
  const incomingId = Number(incoming.id);
  const forcedZero = pendingReadIds.has(primaryId) || pendingReadIds.has(incomingId);
  const effectiveUnread = forcedZero ? 0 : Number(incoming.unread_count ?? 0);

  const prevReadMax = Number(primaryRow.read_outbox_max_id || 0);
  const incReadMax = Number(incoming.read_outbox_max_id || 0);
  let base: DialogItem =
    primaryId === incomingId
      ? {
          ...primaryRow,
          ...incoming,
          read_outbox_max_id:
            incReadMax > 0
              ? Math.max(prevReadMax, incReadMax)
              : incoming.read_outbox_max_id ?? primaryRow.read_outbox_max_id,
          last_message_is_read:
            incoming.last_message_is_read ?? primaryRow.last_message_is_read,
          peer_dialogs:
            Array.isArray(incoming.peer_dialogs) && incoming.peer_dialogs.length
              ? incoming.peer_dialogs
              : primaryRow.peer_dialogs,
        }
      : { ...primaryRow };

  if (primaryId !== incomingId) {
    const curStamp = normalizeDialogStamp(base.last_message_at);
    const incStamp = normalizeDialogStamp(incoming.last_message_at);
    if (incStamp && (!curStamp || incStamp >= curStamp)) {
      base.last_message_at = incoming.last_message_at;
      if (incoming.last_message_preview != null) {
        base.last_message_preview = incoming.last_message_preview;
      }
      if (incoming.last_from_peer != null) base.last_from_peer = incoming.last_from_peer;
      if (incoming.last_message_is_read != null) {
        base.last_message_is_read = incoming.last_message_is_read;
      }
      if (incoming.read_outbox_max_id != null) {
        base.read_outbox_max_id =
          incReadMax > 0 ? Math.max(prevReadMax, incReadMax) : incoming.read_outbox_max_id;
      }
      if (incoming.ai_intent !== undefined) base.ai_intent = incoming.ai_intent;
      if (incoming.sla_level !== undefined) base.sla_level = incoming.sla_level;
      if (incoming.sla_wait_minutes !== undefined) {
        base.sla_wait_minutes = incoming.sla_wait_minutes;
      }
      if (incoming.is_ghosting_rescue !== undefined) {
        base.is_ghosting_rescue = incoming.is_ghosting_rescue;
      }
    }
    if (base.lead_id == null && incoming.lead_id != null) base.lead_id = incoming.lead_id;
    if (incoming.lead_status) base.lead_status = incoming.lead_status;
    if (incoming.lead_airtable_status !== undefined) base.lead_airtable_status = incoming.lead_airtable_status;
  }

  const existingPeers = Array.isArray(base.peer_dialogs) ? base.peer_dialogs : [];
  if (existingPeers.length > 0) {
    let matchedPeer = false;
    const nextPeers = existingPeers.map((p) => {
      if (Number(p.dialog_id) === incomingId) {
        matchedPeer = true;
        return {
          ...p,
          unread_count: effectiveUnread,
          last_message_at: incoming.last_message_at ?? p.last_message_at,
          last_from_peer: incoming.last_from_peer ?? p.last_from_peer,
          is_waiting_our_answer: incoming.is_waiting_our_answer ?? p.is_waiting_our_answer,
          read_outbox_max_id: incoming.read_outbox_max_id ?? p.read_outbox_max_id,
          last_message_is_read: incoming.last_message_is_read ?? p.last_message_is_read,
        };
      }
      return p;
    });
    if (!matchedPeer && incomingId && incoming.account_id) {
      nextPeers.push({
        dialog_id: incomingId,
        account_id: Number(incoming.account_id),
        unread_count: effectiveUnread,
        last_message_at: incoming.last_message_at,
        last_from_peer: incoming.last_from_peer ?? undefined,
        is_waiting_our_answer: incoming.is_waiting_our_answer ?? undefined,
        read_outbox_max_id: incoming.read_outbox_max_id ?? undefined,
        last_message_is_read: incoming.last_message_is_read ?? undefined,
      });
    }
    const lead = matchLeadForDialog(base, leads);
    const aggUnread = nextPeers.reduce((sum, p) => sum + Number(p.unread_count || 0), 0);
    const anyWaiting = nextPeers.some(
      (p) =>
        Boolean(p.is_waiting_our_answer) ||
        isDialogWaitingOurAnswer({ ...base, last_from_peer: p.last_from_peer }, lead),
    );
    base = {
      ...base,
      peer_dialogs: nextPeers,
      unread_count: pendingReadIds.has(primaryId) ? 0 : aggUnread,
      is_waiting_our_answer: anyWaiting,
    };
  } else if (primaryId === incomingId) {
    const lead = matchLeadForDialog(base, leads);
    base.unread_count = effectiveUnread;
    base.is_waiting_our_answer =
      incoming.is_waiting_our_answer ?? isDialogWaitingOurAnswer(base, lead);
  }
  return base;
}

function parseMessageReactions(msg: MessageItem): MessageReaction[] {
  if (Array.isArray(msg.reactions)) return msg.reactions;
  if (typeof msg.reactions_json === "string" && msg.reactions_json.trim()) {
    try {
      const parsed = JSON.parse(msg.reactions_json);
      if (Array.isArray(parsed)) return parsed;
    } catch {
      /* ignore malformed json */
    }
  }
  return [];
}

function normalizeMessageItem(msg: MessageItem): MessageItem {
  const parsedReactions = parseMessageReactions(msg);
  if (parsedReactions.length && !Array.isArray(msg.reactions)) {
    return { ...msg, reactions: parsedReactions };
  }
  return msg;
}

function mergeMessageLists(existing: MessageItem[], incoming: MessageItem[]): MessageItem[] {
  const map = new Map<string, MessageItem>();
  const localOptimistic: MessageItem[] = [];
  for (const msg of existing) {
    if (msg.clientTempId && msg.localStatus) {
      localOptimistic.push(msg);
    } else {
      map.set(messageIdentityKey(msg), normalizeMessageItem(msg));
    }
  }
  for (const msg of incoming) {
    const key = messageIdentityKey(msg);
    const prevMsg = map.get(key);
    const normalized = normalizeMessageItem(msg);
    if (prevMsg?.is_read && !normalized.is_read) {
      map.set(key, { ...normalized, is_read: true });
    } else {
      map.set(key, normalized);
    }
  }
  const merged = [...map.values()].sort((a, b) => {
    const aStamp = normalizeDialogStamp(a.sent_at);
    const bStamp = normalizeDialogStamp(b.sent_at);
    if (aStamp !== bStamp) return aStamp < bStamp ? -1 : 1;
    return (Number(a.id) || 0) - (Number(b.id) || 0);
  });
  for (const opt of localOptimistic) {
    const alreadySynced = merged.some(
      (m) =>
        m.direction === "out" &&
        String(m.text || "").trim() === String(opt.text || "").trim() &&
        Math.abs(Date.parse(normalizeDialogStamp(m.sent_at)) - Date.parse(normalizeDialogStamp(opt.sent_at))) < 15000,
    );
    if (!alreadySynced) merged.push(opt);
  }
  return merged;
}

function clearDialogUnreadInMap(
  prev: Record<number, DialogItem>,
  dlgId: number,
  peerIds: number[],
): Record<number, DialogItem> {
  const idSet = new Set<number>([dlgId, ...peerIds]);
  const next = { ...prev };
  for (const [keyStr, row] of Object.entries(next)) {
    const keyNum = Number(keyStr);
    const matchesDirect = idSet.has(keyNum);
    const matchesPeer = Boolean(row.peer_dialogs?.some((p) => idSet.has(Number(p.dialog_id))));
    if (!matchesDirect && !matchesPeer) continue;
    const nextPeers = Array.isArray(row.peer_dialogs)
      ? row.peer_dialogs.map((p) =>
          idSet.has(Number(p.dialog_id)) || matchesDirect ? { ...p, unread_count: 0 } : p,
        )
      : row.peer_dialogs;
    next[keyNum] = {
      ...row,
      unread_count: 0,
      ...(nextPeers ? { peer_dialogs: nextPeers } : {}),
    };
  }
  return next;
}

function checkInboxHostVisible(): boolean {
  if (typeof document === "undefined") return true;
  const inboxHostEl = document.getElementById("inbox-v2-host");
  const wsMainEl = document.getElementById("workspace-main");
  if (!inboxHostEl) return false;
  if (wsMainEl?.dataset.viewMode && wsMainEl.dataset.viewMode !== "sheet") {
    return true;
  }
  const hashSheet = (window.location.hash || "").replace(/^#/, "");
  const activeSheet = wsMainEl?.dataset.activeSheet || hashSheet || "leads";
  return !inboxHostEl.hidden && (activeSheet === "inbox" || activeSheet === "s04");
}

export function useInboxStore() {
  const boot = window.__CRM_BRIDGE__?.getBootData?.();

  const [accounts, setAccounts] = useState<AccountItem[]>(() =>
    Array.isArray(boot?.accounts) ? boot.accounts : [],
  );
  const [leads, setLeads] = useState<LeadItem[]>(() =>
    Array.isArray(boot?.leads) ? boot.leads : [],
  );
  const [stages, setStages] = useState<StageItem[]>(() =>
    Array.isArray(boot?.stages) && boot.stages.length ? boot.stages : DEFAULT_STAGES,
  );
  const [snippets, setSnippets] = useState<SnippetItem[]>([]);
  const [folders, setFolders] = useState<FolderItem[]>([]);

  const [inboxMode, setInboxMode] = useState<InboxMode>("unified");
  const [searchMode, setSearchMode] = useState<SearchMode>("crm");
  const [sessionFilter, setSessionFilter] = useState<string>("all");
  const [activeChips, setActiveChips] = useState<ChipKey[]>([]);
  const [activeQueue, setActiveQueue] = useState<VladQueueKey>("all");
  const [activeFolderId, setActiveFolderId] = useState<number | null>(null);
  const [query, setQuery] = useState<string>("");
  const [telegramSubmittedQuery, setTelegramSubmittedQuery] = useState<string>("");

  const [dialogsById, setDialogsById] = useState<Record<number, DialogItem>>({});
  const [dialogOrder, setDialogOrder] = useState<number[]>([]);
  const [allDialogsPool, setAllDialogsPool] = useState<DialogItem[]>([]);
  const [inboxViewState, setInboxViewState] = useState<InboxViewState>("empty");
  const [inboxError, setInboxError] = useState<string>("");
  const [counts, setCounts] = useState<InboxCounts>(EMPTY_COUNTS);
  const [workspaceTotalDialogs, setWorkspaceTotalDialogs] = useState<number | null>(null);
  const [serverQueryApplied, setServerQueryApplied] = useState<boolean>(false);
  const [liveOk, setLiveOk] = useState<boolean>(false);
  const [syncing, setSyncing] = useState<boolean>(false);

  const [selectedDialogId, setSelectedDialogId] = useState<number | null>(null);
  const [pinnedDialogId, setPinnedDialogId] = useState<number | null>(null);
  const [threadViewState, setThreadViewState] = useState<ThreadViewState>("empty");
  const [threadError, setThreadError] = useState<string>("");
  const [messagesByDialog, setMessagesByDialog] = useState<Record<number, MessageItem[]>>({});
  const [hasMoreByDialog, setHasMoreByDialog] = useState<Record<number, boolean>>({});
  const [loadingOlderMessages, setLoadingOlderMessages] = useState<boolean>(false);

  const [internalNotesByDialog, setInternalNotesByDialog] = useState<
    Record<number, InternalNoteItem[]>
  >({});
  const [presenceByDialog, setPresenceByDialog] = useState<Record<number, PresenceItem[]>>({});
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);

  const [replyToMessage, setReplyToMessage] = useState<MessageItem | null>(null);
  const [editingMessage, setEditingMessage] = useState<MessageItem | null>(null);
  const [draftRevision, setDraftRevision] = useState<number>(0);

  const [profilesByKey, setProfilesByKey] = useState<Record<string, ClientProfileData>>({});
  const [cardsByLeadId, setCardsByLeadId] = useState<Record<number, LeadItem>>({});
  const [switchingAccount, setSwitchingAccount] = useState<boolean>(false);

  const stateRef = useRef({
    accounts,
    leads,
    stages,
    inboxMode,
    searchMode,
    sessionFilter,
    activeChips,
    activeQueue,
    activeFolderId,
    query,
    telegramSubmittedQuery,
    dialogsById,
    dialogOrder,
    allDialogsPool,
    selectedDialogId,
    pinnedDialogId,
    counts,
    liveOk,
  });
  stateRef.current = {
    accounts,
    leads,
    stages,
    inboxMode,
    searchMode,
    sessionFilter,
    activeChips,
    activeQueue,
    activeFolderId,
    query,
    telegramSubmittedQuery,
    dialogsById,
    dialogOrder,
    allDialogsPool,
    selectedDialogId,
    pinnedDialogId,
    counts,
    liveOk,
  };

  const inboxFetchTokenRef = useRef(0);
  const inboxLoadingRef = useRef(false);
  const inflightInboxLoadRef = useRef<{ token: number; promise: Promise<DialogItem[]> } | null>(null);
  const lastInboxFetchAtRef = useRef(0);
  const dialogLoadTokenRef = useRef(0);
  const [isInboxActive, setIsInboxActive] = useState<boolean>(checkInboxHostVisible);
  const bootMetadataLoadedRef = useRef(false);
  const pendingReadIdsRef = useRef<Set<number>>(new Set());
  const sseRef = useRef<EventSource | null>(null);
  const loadInboxListRef = useRef<
    ((opts?: {
      session?: string;
      mode?: InboxMode;
      chips?: ChipKey[];
      q?: string;
      queue?: VladQueueKey;
      folderId?: number | null;
      silent?: boolean;
    }) => Promise<DialogItem[]>) | null
  >(null);
  const draftKeys = useMemo(() => listDraftKeysSnapshot(), [draftRevision, selectedDialogId]);

  const connectedAccounts = useMemo(
    () => accounts.filter((a) => a.status === "connected"),
    [accounts],
  );

  const hasWhatsappAccount = useMemo(
    () => connectedAccounts.some((a) => normalizeProvider(a.provider) === "whatsapp"),
    [connectedAccounts],
  );

  useEffect(() => {
    if (isInboxActive) return;
    const check = () => {
      if (checkInboxHostVisible()) {
        setIsInboxActive(true);
      }
    };
    check();
    const obs = new MutationObserver(check);
    const inboxHostEl = document.getElementById("inbox-v2-host");
    const wsMainEl = document.getElementById("workspace-main");
    if (inboxHostEl) {
      obs.observe(inboxHostEl, { attributes: true, attributeFilter: ["hidden"] });
    }
    if (wsMainEl) {
      obs.observe(wsMainEl, {
        attributes: true,
        attributeFilter: ["data-view-mode", "data-active-sheet"],
      });
    }
    window.addEventListener("hashchange", check);
    return () => {
      obs.disconnect();
      window.removeEventListener("hashchange", check);
    };
  }, [isInboxActive]);

  // Initial metadata hydration deferred until Inbox sheet is active; skip redundant 4.9 MB /api/leads dump
  useEffect(() => {
    if (!isInboxActive || bootMetadataLoadedRef.current) {
      return;
    }
    bootMetadataLoadedRef.current = true;
    let active = true;
    const bootNow = window.__CRM_BRIDGE__?.getBootData?.();
    const pending: Array<Promise<unknown>> = [];
    if (bootNow?.accounts?.length) {
      setAccounts(bootNow.accounts);
    } else {
      pending.push(
        fetchAccountsApi()
          .then((rows) => {
            if (active && rows.length) setAccounts(rows);
          })
          .catch(() => {}),
      );
    }
    if (bootNow?.stages?.length) {
      setStages(bootNow.stages);
    } else {
      pending.push(
        fetchStagesApi()
          .then((rows) => {
            if (active && rows.length) setStages(rows);
          })
          .catch(() => {}),
      );
    }
    pending.push(
      fetchSnippetsApi()
        .then((rows) => {
          if (active) setSnippets(rows);
        })
        .catch(() => {}),
      fetchFoldersApi()
        .then((rows) => {
          if (active) setFolders(rows);
        })
        .catch(() => {}),
      fetchNotifications(false)
        .then((rows) => {
          if (active) setNotifications(rows);
        })
        .catch(() => {}),
    );
    let settled = false;
    Promise.allSettled(pending).then(() => {
      settled = true;
    });
    return () => {
      active = false;
      if (!settled) {
        bootMetadataLoadedRef.current = false;
      }
    };
  }, [isInboxActive]);

  const upsertDialogsBatch = useCallback((rows: DialogItem[], replaceList = false) => {
    const sorted = sortDialogsWithPinned(rows);
    setDialogsById((prev) => {
      const next = { ...prev };
      for (const r of sorted) {
        if (!r?.id) continue;
        const id = Number(r.id);
        const existing = prev[id];
        const isPinnedRead =
          stateRef.current.pinnedDialogId != null &&
          id === Number(stateRef.current.pinnedDialogId) &&
          stateRef.current.selectedDialogId === id &&
          Number(existing?.unread_count || 0) === 0;
        const forcedRead = pendingReadIdsRef.current.has(id) || isPinnedRead;
        next[id] = {
          ...(existing || {}),
          ...r,
          ...(forcedRead ? { unread_count: 0 } : {}),
        };
      }
      return next;
    });
    if (replaceList) {
      const seen = new Set<number>();
      const nextIds: number[] = [];
      for (const d of sorted) {
        const id = Number(d.id);
        if (!Number.isFinite(id) || seen.has(id)) continue;
        seen.add(id);
        nextIds.push(id);
      }
      const curPinned = stateRef.current.pinnedDialogId;
      const isCoveredByPeer =
        curPinned != null &&
        sorted.some((d) =>
          d.peer_dialogs?.some((p) => Number(p.dialog_id) === Number(curPinned)),
        );
      if (
        curPinned != null &&
        stateRef.current.selectedDialogId === curPinned &&
        !nextIds.includes(Number(curPinned)) &&
        !isCoveredByPeer
      ) {
        nextIds.unshift(Number(curPinned));
      }
      setDialogOrder(nextIds);
    } else {
      setDialogOrder((prevOrder) => {
        const idSet = new Set(prevOrder);
        for (const d of sorted) idSet.add(Number(d.id));
        return [...idSet];
      });
    }
  }, []);

  const loadInboxList = useCallback(
    async (opts?: {
      session?: string;
      mode?: InboxMode;
      chips?: ChipKey[];
      q?: string;
      queue?: VladQueueKey;
      folderId?: number | null;
      silent?: boolean;
    }): Promise<DialogItem[]> => {
      const cur = stateRef.current;
      const effSession = opts?.session ?? cur.sessionFilter;
      const effMode = opts?.mode ?? cur.inboxMode;
      const effChips = opts?.chips ?? cur.activeChips;
      const effQuery = opts?.q ?? cur.query;
      const effQueue = opts?.queue ?? cur.activeQueue;
      const effFolderId = opts?.folderId !== undefined ? opts.folderId : cur.activeFolderId;
      const connected = cur.accounts.filter((a) => a.status === "connected");
      if (!connected.length) {
        setDialogOrder([]);
        setDialogsById({});
        setAllDialogsPool([]);
        setCounts(EMPTY_COUNTS);
        setInboxViewState("empty");
        syncWorkspaceTotal(0);
        return [];
      }

      const token = ++inboxFetchTokenRef.current;
      inboxLoadingRef.current = true;
      if (!opts?.silent && !cur.dialogOrder.length) {
        setInboxViewState("loading");
      }
      setInboxError("");

      const targetAccountId =
        effSession === "all" && connected.length > 1
          ? "0"
          : effSession !== "all"
            ? String(effSession)
            : String(connected[0]?.id || "0");

      const runFetch = (async (): Promise<DialogItem[]> => {
        try {
          const res = await fetchInbox({
            accountId: targetAccountId,
            groupByLead: effMode === "unified",
            chips: effChips,
            q: effQuery,
            queue: effQueue,
            folderId: effFolderId,
          });
          if (token !== inboxFetchTokenRef.current) return [];

          let sorted = sortDialogsWithPinned(res.dialogs || []);
          const latestCur = stateRef.current;
          if (effMode === "unified" && effSession === "all" && latestCur.selectedDialogId != null) {
            const activeId = Number(latestCur.selectedDialogId);
            const activeStored = latestCur.dialogsById[activeId];
            if (activeStored && !sorted.some((r) => Number(r.id) === activeId)) {
              const grpIdx = sorted.findIndex((r) =>
                r.peer_dialogs?.some((p) => Number(p.dialog_id) === activeId),
              );
              if (grpIdx >= 0) {
                const grp = sorted[grpIdx];
                sorted = sorted.map((r, idx) =>
                  idx === grpIdx
                    ? {
                        ...grp,
                        id: activeId,
                        account_id: activeStored.account_id,
                        peer_dialogs: grp.peer_dialogs,
                      }
                    : r,
                );
              }
            }
          }

          upsertDialogsBatch(sorted, true);
          setServerQueryApplied(Boolean(effQuery.trim() && (res.q_applied || res.search_applied)));

          const isUnfilteredAll =
            effSession === "all" &&
            effChips.length === 0 &&
            !effQuery.trim() &&
            effQueue === "all" &&
            effFolderId == null;
          if (isUnfilteredAll) {
            setAllDialogsPool(sorted);
          }

          const totalResolved = res.workspace_total_dialogs ?? res.total_dialogs ?? null;
          if (totalResolved != null) {
            const n = Number(totalResolved);
            setWorkspaceTotalDialogs(n);
            syncWorkspaceTotal(n);
          } else if (isUnfilteredAll) {
            setWorkspaceTotalDialogs(sorted.length);
            syncWorkspaceTotal(sorted.length);
          }

          const poolForCounts = isUnfilteredAll ? sorted : allDialogsPool.length ? allDialogsPool : sorted;
          setCounts(resolveCountsFromResponse(res, effSession, connected.length, poolForCounts, cur.leads));
          setInboxViewState(
            sorted.length
              ? "filled"
              : effQuery.trim() || effChips.length || effQueue !== "all" || effFolderId != null
                ? "none"
                : "empty",
          );
          lastInboxFetchAtRef.current = Date.now();
          return sorted;
        } catch (err) {
          if (token !== inboxFetchTokenRef.current) return [];
          const msg = err instanceof Error ? err.message : "Ошибка загрузки диалогов";
          setInboxError(msg);
          setInboxViewState("error");
          return [];
        } finally {
          if (inflightInboxLoadRef.current?.token === token) {
            inflightInboxLoadRef.current = null;
          }
          if (token === inboxFetchTokenRef.current) {
            inboxLoadingRef.current = false;
          }
        }
      })();
      inflightInboxLoadRef.current = { token, promise: runFetch };
      return runFetch;
    },
    [allDialogsPool, upsertDialogsBatch],
  );
  loadInboxListRef.current = loadInboxList;

  // Trigger initial load once connected accounts appear or change
  const connectedIdsKey = useMemo(
    () => connectedAccounts.map((a) => Number(a.id)).sort((a, b) => a - b).join(","),
    [connectedAccounts],
  );
  const prevConnectedKeyRef = useRef<string>("__init__");
  useEffect(() => {
    if (!isInboxActive) return;
    if (connectedIdsKey !== prevConnectedKeyRef.current) {
      const wasInit = prevConnectedKeyRef.current === "__init__";
      prevConnectedKeyRef.current = connectedIdsKey;
      if (!(wasInit && inboxLoadingRef.current)) {
        loadInboxList({ silent: true });
      }
    }
  }, [connectedIdsKey, isInboxActive, loadInboxList]);

  const selectedDialog = selectedDialogId != null ? dialogsById[selectedDialogId] || null : null;
  const selectedLead = useMemo(
    () => matchLeadForDialog(selectedDialog, leads),
    [selectedDialog, leads],
  );

  const loadContextForDialog = useCallback(async (dlg: DialogItem | null) => {
    if (!dlg?.id) return;
    const lead = matchLeadForDialog(dlg, stateRef.current.leads);
    const leadId = dlg.lead_id ?? lead?.id ?? null;
    const pKey = `${dlg.id}:${leadId ?? "none"}`;
    try {
      const prof = await fetchClientProfile(dlg.id, leadId);
      setProfilesByKey((prev) => ({ ...prev, [pKey]: prof }));
      if (prof.lead?.id) {
        setCardsByLeadId((prev) => ({ ...prev, [prof.lead!.id]: prof.lead! }));
      }
    } catch {
      /* non-fatal profile load */
    }
    if (leadId != null) {
      try {
        const card = await fetchLeadCard(Number(leadId));
        setCardsByLeadId((prev) => ({ ...prev, [Number(leadId)]: card }));
      } catch {
        /* non-fatal */
      }
    }
  }, []);

  const selectDialog = useCallback(
    async (dialog: DialogItem | null, opts?: { markRead?: boolean; forceReload?: boolean }) => {
      const token = ++dialogLoadTokenRef.current;
      if (!dialog) {
        setSelectedDialogId(null);
        setPinnedDialogId(null);
        setThreadViewState("empty");
        setThreadError("");
        setReplyToMessage(null);
        setEditingMessage(null);
        return;
      }

      const dlgId = Number(dialog.id);
      const markRead = opts?.markRead !== false;
      const peerIds = Array.isArray(dialog.peer_dialogs)
        ? dialog.peer_dialogs.map((p) => Number(p.dialog_id)).filter(Boolean)
        : [];
      const allGroupIds = [dlgId, ...peerIds];

      // Immediate optimistic unread=0 reset & counts recalculation on click
      const storedBefore = stateRef.current.dialogsById[dlgId];
      const wasUnread =
        Number(dialog.unread_count || 0) > 0 ||
        Number(storedBefore?.unread_count || 0) > 0 ||
        Boolean(dialog.peer_dialogs?.some((p) => Number(p.unread_count || 0) > 0));

      if (markRead) {
        setPinnedDialogId(dlgId);
        for (const gid of allGroupIds) {
          pendingReadIdsRef.current.add(gid);
        }
      } else if (stateRef.current.pinnedDialogId !== dlgId) {
        setPinnedDialogId(null);
      }

      setDialogsById((prev) => {
        const baseMerged = {
          ...prev,
          [dlgId]: {
            ...(prev[dlgId] || {}),
            ...dialog,
            ...(markRead ? { unread_count: 0 } : {}),
          },
        };
        const updated = markRead ? clearDialogUnreadInMap(baseMerged, dlgId, peerIds) : baseMerged;
        if (markRead && wasUnread) {
          const cur = stateRef.current;
          const nextPool = Object.values(updated);
          setCounts(computeLocalCounts(nextPool, cur.sessionFilter, cur.leads));
        }
        return updated;
      });
      if (markRead && wasUnread) {
        setAllDialogsPool((prevPool) =>
          prevPool.map((row) => {
            const rid = Number(row.id);
            const matches =
              allGroupIds.includes(rid) ||
              Boolean(row.peer_dialogs?.some((p) => allGroupIds.includes(Number(p.dialog_id))));
            return matches ? { ...row, unread_count: 0 } : row;
          }),
        );
      }

      setSelectedDialogId(dlgId);
      setReplyToMessage(null);
      setEditingMessage(null);
      setThreadError("");

      const cachedMsgs = messagesByDialog[dlgId];
      if (!cachedMsgs || opts?.forceReload) {
        setThreadViewState("loading");
      } else {
        setThreadViewState("filled");
      }

      const preFetchStamp = normalizeDialogStamp(dialog.last_message_at);
      let loadedMsgs: MessageItem[] = [];
      let loadErr = "";
      try {
        loadedMsgs = await fetchDialogMessages(dlgId, {
          limit: MESSAGE_PAGE_LIMIT,
          fast: !opts?.forceReload,
        });
      } catch (err) {
        loadErr = err instanceof Error ? err.message : "Не удалось загрузить сообщения";
      }
      if (token !== dialogLoadTokenRef.current) {
        if (markRead) {
          for (const gid of allGroupIds) pendingReadIdsRef.current.delete(gid);
        }
        return;
      }

      setMessagesByDialog((prev) => ({
        ...prev,
        [dlgId]: mergeMessageLists(prev[dlgId] || [], loadedMsgs),
      }));
      if (loadedMsgs.length > 0) {
        const nonDeleted = loadedMsgs.filter((m) => !m.deleted_at && m.direction !== "note");
        const newest = nonDeleted.length ? nonDeleted[nonDeleted.length - 1] : null;
        if (newest && newest.direction === "out") {
          const newestRead = Boolean(newest.is_read || newest.read_at);
          setDialogsById((prev) => {
            const row = prev[dlgId];
            if (!row || Boolean(row.last_message_is_read) === newestRead) return prev;
            return {
              ...prev,
              [dlgId]: { ...row, last_message_is_read: newestRead },
            };
          });
        }
      }
      setHasMoreByDialog((prev) => ({
        ...prev,
        [dlgId]: loadedMsgs.length >= MESSAGE_PAGE_LIMIT,
      }));
      setThreadViewState("filled");

      if (loadErr) {
        setThreadError(loadErr);
        if (markRead) {
          for (const gid of allGroupIds) pendingReadIdsRef.current.delete(gid);
        }
      } else if (markRead) {
        const liveRow = stateRef.current.dialogsById[dlgId] || dialog;
        const liveStamp = normalizeDialogStamp(liveRow.last_message_at);
        const newestStamp = loadedMsgs.length
          ? normalizeDialogStamp(loadedMsgs[loadedMsgs.length - 1].sent_at)
          : "";
        const newerSse = Boolean(
          liveStamp && liveStamp > preFetchStamp && (!newestStamp || liveStamp > newestStamp),
        );
        if (!newerSse && wasUnread) {
          markDialogReadApi(dlgId)
            .then((res) => {
              if (res && typeof res === "object" && "counts" in res) {
                const payload = res as unknown as InboxResponsePayload;
                setCounts(
                  resolveCountsFromResponse(
                    payload,
                    stateRef.current.sessionFilter,
                    stateRef.current.accounts.filter((a) => a.status === "connected").length,
                    stateRef.current.allDialogsPool,
                    stateRef.current.leads,
                  ),
                );
              }
            })
            .catch(() => {})
            .finally(() => {
              for (const gid of allGroupIds) pendingReadIdsRef.current.delete(gid);
            });
        } else {
          for (const gid of allGroupIds) pendingReadIdsRef.current.delete(gid);
        }
      }

      loadContextForDialog(dialog).catch(() => {});
      fetchInternalNotes(dlgId)
        .then((notes) => {
          if (token === dialogLoadTokenRef.current) {
            setInternalNotesByDialog((prev) => ({ ...prev, [dlgId]: notes }));
          }
        })
        .catch(() => {});
      sendPresenceHeartbeat(dlgId, "viewing")
        .then((users) => {
          if (token === dialogLoadTokenRef.current && users.length) {
            setPresenceByDialog((prev) => ({ ...prev, [dlgId]: users }));
          }
        })
        .catch(() => {});
    },
    [loadContextForDialog, messagesByDialog],
  );

  // Presence heartbeat every 25s while viewing an active dialog
  useEffect(() => {
    if (selectedDialogId == null) return;
    const timer = window.setInterval(() => {
      sendPresenceHeartbeat(selectedDialogId, "viewing")
        .then((users) => {
          setPresenceByDialog((prev) => ({ ...prev, [selectedDialogId]: users }));
        })
        .catch(() => {});
    }, 25000);
    return () => window.clearInterval(timer);
  }, [selectedDialogId]);

  // Persistent SSE connection (/api/inbox/events?account_id=0&crm_only=1) opened only once Inbox is active
  useEffect(() => {
    if (!isInboxActive || !connectedAccounts.length) {
      if (sseRef.current) {
        sseRef.current.close();
        sseRef.current = null;
      }
      setLiveOk(false);
      syncLivePill(false);
      return;
    }

    const src = new EventSource("/api/inbox/events?account_id=0&crm_only=1");
    sseRef.current = src;

    src.addEventListener("error", () => {
      if (sseRef.current !== src) return;
      setLiveOk(false);
      syncLivePill(false);
    });

    src.addEventListener("live", (ev) => {
      if (sseRef.current !== src) return;
      let ok = false;
      try {
        ok = JSON.parse((ev as MessageEvent).data).ok === true;
      } catch {
        ok = false;
      }
      setLiveOk(ok);
      syncLivePill(ok);
    });

    src.addEventListener("meta", (ev) => {
      if (sseRef.current !== src) return;
      try {
        const meta = JSON.parse((ev as MessageEvent).data);
        if (meta?.workspace_total_dialogs != null) {
          const total = Number(meta.workspace_total_dialogs);
          setWorkspaceTotalDialogs(total);
          syncWorkspaceTotal(total);
        }
      } catch {
        /* ignore malformed meta */
      }
    });

    src.addEventListener("snapshot", (ev) => {
      if (sseRef.current !== src) return;
      const cur = stateRef.current;
      if (cur.searchMode === "telegram" && cur.telegramSubmittedQuery.trim()) return;
      if (cur.query.trim()) return;
      try {
        const parsed = JSON.parse((ev as MessageEvent).data);
        const rows: DialogItem[] | null = Array.isArray(parsed)
          ? parsed
          : Array.isArray(parsed?.dialogs)
            ? parsed.dialogs
            : null;
        if (!Array.isArray(rows)) return;
        const sorted = sortDialogsWithPinned(rows);
        if (parsed && !Array.isArray(parsed) && parsed.workspace_total_dialogs != null) {
          const total = Number(parsed.workspace_total_dialogs);
          setWorkspaceTotalDialogs(total);
          syncWorkspaceTotal(total);
        } else if (cur.sessionFilter === "all") {
          setWorkspaceTotalDialogs(sorted.length);
          syncWorkspaceTotal(sorted.length);
        }
        if (cur.inboxMode !== "unified") {
          setAllDialogsPool(sorted);
          upsertDialogsBatch(sorted, true);
          if (!cur.activeChips.length && cur.sessionFilter === "all") {
            setCounts(computeLocalCounts(sorted, "all", cur.leads));
            setInboxViewState(sorted.length ? "filled" : "empty");
          }
        } else {
          const patchedOrder = [...cur.dialogOrder];
          const hasUnknown =
            (!patchedOrder.length && sorted.length > 0) ||
            sorted.some(
              (raw) =>
                Boolean(raw?.id) &&
                findUnifiedPrimaryId(cur.dialogsById, patchedOrder, raw) == null,
            );
          if (patchedOrder.length) {
            setDialogsById((prev) => {
              const next = { ...prev };
              for (const raw of sorted) {
                if (!raw?.id) continue;
                const primaryId = findUnifiedPrimaryId(next, patchedOrder, raw);
                if (primaryId != null && next[primaryId]) {
                  next[primaryId] = patchGroupWithRawDialog(
                    next[primaryId],
                    raw,
                    cur.leads,
                    pendingReadIdsRef.current,
                  );
                }
              }
              return next;
            });
          }
          const recentlyFetched = Date.now() - lastInboxFetchAtRef.current < 5000;
          if (hasUnknown && (!recentlyFetched || !patchedOrder.length) && !inboxLoadingRef.current && !cur.activeChips.length) {
            loadInboxListRef.current?.({ silent: true });
          }
        }
      } catch {
        /* ignore malformed snapshot */
      }
    });

    src.addEventListener("dialog", (ev) => {
      if (sseRef.current !== src) return;
      try {
        const incoming = JSON.parse((ev as MessageEvent).data) as DialogItem;
        if (!incoming?.id) return;
        const dlgId = Number(incoming.id);
        const cur = stateRef.current;
        const isCurrentSelected =
          cur.selectedDialogId === dlgId ||
          Boolean(
            cur.selectedDialogId != null &&
              cur.dialogsById[cur.selectedDialogId]?.peer_dialogs?.some(
                (p) => Number(p.dialog_id) === dlgId,
              ),
          );

        const readOutboxMaxId = Number(incoming.read_outbox_max_id || 0);
        const primaryId =
          cur.inboxMode === "unified"
            ? findUnifiedPrimaryId(cur.dialogsById, cur.dialogOrder, incoming)
            : null;
        invalidateDialogMessagesCache(dlgId);
        if (primaryId != null && primaryId !== dlgId) {
          invalidateDialogMessagesCache(primaryId);
        }

        if (cur.inboxMode === "unified") {
          if (primaryId != null && cur.dialogsById[primaryId]) {
            setDialogsById((prev) => {
              const target = prev[primaryId];
              if (!target) return prev;
              return {
                ...prev,
                [primaryId]: patchGroupWithRawDialog(
                  target,
                  incoming,
                  cur.leads,
                  pendingReadIdsRef.current,
                ),
              };
            });
          } else if (cur.activeChips.length || cur.activeQueue !== "all" || cur.activeFolderId != null) {
            if (!inboxLoadingRef.current) {
              loadInboxListRef.current?.({ silent: true });
            }
          } else {
            const deltaRow: DialogItem = {
              ...incoming,
              id: dlgId,
              primary_dialog_id: incoming.primary_dialog_id ?? dlgId,
              unread_count: pendingReadIdsRef.current.has(dlgId) ? 0 : Number(incoming.unread_count ?? 0),
            };
            setDialogsById((prev) => ({ ...prev, [dlgId]: deltaRow }));
            setDialogOrder((prevOrder) => {
              if (prevOrder.includes(dlgId)) return prevOrder;
              const combined = [
                deltaRow,
                ...(prevOrder
                  .map((id) => stateRef.current.dialogsById[id])
                  .filter(Boolean) as DialogItem[]),
              ];
              return sortDialogsWithPinned(combined).map((d) => Number(d.id));
            });
          }
        } else {
          setDialogsById((prev) => {
            const prevRow = prev[dlgId];
            const prevMax = Number(prevRow?.read_outbox_max_id || 0);
            const merged: DialogItem = {
              ...(prevRow || {}),
              ...incoming,
              read_outbox_max_id:
                readOutboxMaxId > 0
                  ? Math.max(prevMax, readOutboxMaxId)
                  : incoming.read_outbox_max_id ?? prevRow?.read_outbox_max_id,
              last_message_is_read:
                incoming.last_message_is_read ?? prevRow?.last_message_is_read,
            };
            if (pendingReadIdsRef.current.has(dlgId)) merged.unread_count = 0;
            return { ...prev, [dlgId]: merged };
          });

          setDialogOrder((prevOrder) => {
            if (prevOrder.includes(dlgId)) return prevOrder;
            return [dlgId, ...prevOrder];
          });
        }

        if (readOutboxMaxId > 0) {
          const targetCacheIds = new Set<number>([dlgId]);
          if (primaryId != null) targetCacheIds.add(primaryId);
          if (isCurrentSelected && cur.selectedDialogId != null) {
            targetCacheIds.add(cur.selectedDialogId);
          }
          setMessagesByDialog((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const cid of targetCacheIds) {
              const list = prev[cid];
              if (!list?.length) continue;
              let listChanged = false;
              const updatedList = list.map((m) => {
                if (
                  m.direction === "out" &&
                  !m.is_read &&
                  m.telegram_message_id != null &&
                  Number(m.telegram_message_id) <= readOutboxMaxId
                ) {
                  listChanged = true;
                  return { ...m, is_read: true };
                }
                return m;
              });
              if (listChanged) {
                next[cid] = updatedList;
                changed = true;
              }
            }
            return changed ? next : prev;
          });
        }

        if (isCurrentSelected) {
          const activeId = cur.selectedDialogId!;
          fetchDialogMessages(activeId, { limit: MESSAGE_PAGE_LIMIT })
            .then((msgs) => {
              setMessagesByDialog((prev) => ({
                ...prev,
                [activeId]: mergeMessageLists(prev[activeId] || [], msgs),
              }));
            })
            .catch(() => {});
        }
      } catch {
        /* wait for next frame */
      }
    });

    src.addEventListener("notification", () => {
      fetchNotifications(false).then(setNotifications).catch(() => {});
    });

    return () => {
      src.close();
      if (sseRef.current === src) sseRef.current = null;
    };
  }, [connectedAccounts.length, isInboxActive, upsertDialogsBatch]);

  // Visible dialogs computed cleanly with pinned chats, queues, folders, chips & search
  const visibleDialogs = useMemo(() => {
    const rawList = dialogOrder.map((id) => dialogsById[id]).filter(Boolean);
    const isTgSearch = searchMode === "telegram" && Boolean(telegramSubmittedQuery.trim());
    const cleanQ = isTgSearch ? "" : query.trim().toLowerCase();
    const cleanQNoAt = cleanQ.replace(/^@+/, "");

    const filtered = rawList.filter((dialog) => {
      if (Boolean(dialog.archived)) return false;

      if (sessionFilter !== "all") {
        const targetId = Number(sessionFilter);
        const matchesMain = Number(dialog.account_id) === targetId;
        const matchesPeer = Boolean(dialog.peer_dialogs?.some((p) => Number(p.account_id) === targetId));
        if (!matchesMain && !matchesPeer) return false;
      }

      const lead = matchLeadForDialog(dialog, leads);

      if (activeFolderId != null) {
        const dlgFolder = dialog.folder_id ?? lead?.folder_id ?? null;
        if (Number(dlgFolder) !== Number(activeFolderId)) return false;
      }

      if (cleanQ && !serverQueryApplied) {
        const ownerAcc = accounts.find((a) => Number(a.id) === Number(dialog.account_id));
        const peerHandles = (dialog.peer_dialogs || [])
          .flatMap((p) => {
            const u = String(p.account_username || "").replace(/^@+/, "");
            return [u, u ? `@${u}` : "", p.account_name || ""];
          });
        const ownUname = String(dialog.account_username || ownerAcc?.telegram_username || ownerAcc?.username || "").replace(/^@+/, "");
        const haystack = [
          dialog.name,
          dialog.title,
          dialog.username,
          dialog.phone,
          dialog.company,
          dialog.lead_company,
          dialog.last_message_preview,
          dialog.account_name,
          ownUname,
          ownUname ? `@${ownUname}` : "",
          ...peerHandles,
          lead?.name,
          lead?.company,
          lead?.username,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(cleanQ) && (!cleanQNoAt || !haystack.includes(cleanQNoAt))) {
          return false;
        }
      }

      if (
        pinnedDialogId != null &&
        Number(dialog.id) === Number(pinnedDialogId) &&
        selectedDialogId === Number(dialog.id)
      ) {
        return true;
      }

      if (activeQueue !== "all" && !dialogMatchesQueue(dialog, activeQueue, lead)) return false;
      if (activeChips.includes("waiting") && !isDialogWaitingOurAnswer(dialog, lead)) return false;
      if (activeChips.includes("our_turn") && Number(dialog.last_from_peer || 0) !== 0) return false;
      if (activeChips.includes("unread") && Number(dialog.unread_count || 0) <= 0) return false;
      if (activeChips.includes("muted") && !dialog.muted) return false;
      if (activeChips.includes("hot_sla") && !isHotSlaDialog(dialog, lead)) return false;
      if (activeChips.includes("ghosting_rescue") && !isGhostingRescueDialog(dialog)) return false;
      return true;
    });

    return sortDialogsWithPinned(filtered);
  }, [
    activeChips,
    activeFolderId,
    activeQueue,
    dialogOrder,
    dialogsById,
    leads,
    pinnedDialogId,
    query,
    searchMode,
    selectedDialogId,
    serverQueryApplied,
    sessionFilter,
    telegramSubmittedQuery,
  ]);

  const effectiveInboxViewState: InboxViewState = useMemo(() => {
    if (inboxViewState === "loading" || inboxViewState === "error") return inboxViewState;
    if (visibleDialogs.length > 0) return "filled";
    if (
      dialogOrder.length === 0 &&
      !query.trim() &&
      activeChips.length === 0 &&
      activeQueue === "all" &&
      activeFolderId == null &&
      !telegramSubmittedQuery.trim()
    ) {
      return "empty";
    }
    return "none";
  }, [
    activeChips.length,
    activeFolderId,
    activeQueue,
    dialogOrder.length,
    inboxViewState,
    query,
    telegramSubmittedQuery,
    visibleDialogs.length,
  ]);

  // Search debounce in CRM mode
  const crmSearchTimerRef = useRef<number>(0);
  const handleQueryChange = useCallback(
    (nextVal: string) => {
      setQuery(nextVal);
      setServerQueryApplied(false);
      if (searchMode === "crm") {
        window.clearTimeout(crmSearchTimerRef.current);
        crmSearchTimerRef.current = window.setTimeout(() => {
          loadInboxList({ q: nextVal, silent: true });
        }, 220);
      } else if (!nextVal.trim() && telegramSubmittedQuery) {
        setTelegramSubmittedQuery("");
        loadInboxList({ q: "" });
      }
    },
    [loadInboxList, searchMode, telegramSubmittedQuery],
  );

  const handleSearchSubmit = useCallback(
    async (explicitQuery?: string) => {
      window.clearTimeout(crmSearchTimerRef.current);
      const qVal = (explicitQuery ?? query).trim();
      if (searchMode === "telegram") {
        const connected = stateRef.current.accounts.filter((a) => a.status === "connected");
        if (!connected.length) {
          setDialogsById({});
          setDialogOrder([]);
          setInboxError("Нет подключённого аккаунта");
          setInboxViewState("error");
          return;
        }
        setTelegramSubmittedQuery(qVal);
        setInboxViewState("loading");
        setInboxError("");
        const targetAcc =
          sessionFilter === "all" ? "0" : String(sessionFilter || connected[0]?.id || "0");
        try {
          const rows = await searchTelegramInbox(targetAcc, qVal);
          upsertDialogsBatch(rows, true);
          setInboxViewState(rows.length ? "filled" : "none");
        } catch (err) {
          const msg = err instanceof Error ? err.message : "Ошибка поиска в Telegram";
          setInboxError(msg);
          setInboxViewState("error");
          notifyToast(msg, "error");
        }
      } else {
        setTelegramSubmittedQuery("");
        await loadInboxList({ q: qVal });
      }
    },
    [loadInboxList, query, searchMode, sessionFilter, upsertDialogsBatch],
  );

  const handleSearchModeChange = useCallback(
    (nextMode: SearchMode) => {
      setSearchMode(nextMode);
      if (nextMode === "telegram") {
        setServerQueryApplied(false);
      } else if (telegramSubmittedQuery) {
        setTelegramSubmittedQuery("");
        loadInboxList({ q: query });
      }
    },
    [loadInboxList, query, telegramSubmittedQuery],
  );

  const handleSessionChange = useCallback(
    async (nextSession: string) => {
      setSessionFilter(nextSession);
      setPinnedDialogId(null);
      const cur = stateRef.current;
      const curDlg =
        cur.selectedDialogId != null ? cur.dialogsById[cur.selectedDialogId] || null : null;
      if (curDlg && nextSession !== "all" && String(curDlg.account_id) !== String(nextSession)) {
        setSelectedDialogId(null);
        setThreadViewState("empty");
        setThreadError("");
        setReplyToMessage(null);
        setEditingMessage(null);
      }
      const loaded = await loadInboxList({ session: nextSession });
      if (stateRef.current.sessionFilter !== nextSession) return;
      if (nextSession !== "all") {
        const firstMatch =
          loaded.find((d) => String(d.account_id) === String(nextSession)) || loaded[0] || null;
        if (firstMatch) {
          await selectDialog(firstMatch, { markRead: false });
        } else {
          await selectDialog(null);
        }
      }
    },
    [loadInboxList, selectDialog],
  );

  const handleInboxModeChange = useCallback(
    async (nextMode: InboxMode) => {
      setInboxMode(nextMode);
      await loadInboxList({ mode: nextMode });
    },
    [loadInboxList],
  );

  const handleToggleChip = useCallback(
    async (chip: ChipKey) => {
      setPinnedDialogId(null);
      const prev = stateRef.current.activeChips;
      const isOn = prev.includes(chip);
      let next: ChipKey[];
      if (isOn) {
        next = prev.filter((c) => c !== chip);
      } else {
        next = [...prev, chip];
        if (chip === "waiting") next = next.filter((c) => c !== "our_turn" && c !== "ghosting_rescue");
        if (chip === "our_turn") next = next.filter((c) => c !== "waiting" && c !== "hot_sla");
        if (chip === "hot_sla") next = next.filter((c) => c !== "ghosting_rescue" && c !== "our_turn");
        if (chip === "ghosting_rescue") next = next.filter((c) => c !== "hot_sla" && c !== "waiting");
      }
      setActiveChips(next);
      if (!stateRef.current.telegramSubmittedQuery) {
        await loadInboxList({ chips: next, silent: true });
      }
    },
    [loadInboxList],
  );

  const handleSelectQueue = useCallback(
    async (queue: VladQueueKey) => {
      setPinnedDialogId(null);
      setActiveQueue(queue);
      if (!stateRef.current.telegramSubmittedQuery) {
        await loadInboxList({ queue, silent: true });
      }
    },
    [loadInboxList],
  );

  const handleSelectFolder = useCallback(
    async (folderId: number | null) => {
      setPinnedDialogId(null);
      setActiveFolderId(folderId);
      if (!stateRef.current.telegramSubmittedQuery) {
        await loadInboxList({ folderId, silent: true });
      }
    },
    [loadInboxList],
  );

  const handleSyncNow = useCallback(async () => {
    setSyncing(true);
    try {
      const accId = sessionFilter !== "all" ? Number(sessionFilter) : null;
      await syncInboxNow(accId);
      await loadInboxList();
      if (selectedDialogId != null) {
        const msgs = await fetchDialogMessages(selectedDialogId, { limit: MESSAGE_PAGE_LIMIT });
        setMessagesByDialog((prev) => ({
          ...prev,
          [selectedDialogId]: mergeMessageLists(prev[selectedDialogId] || [], msgs),
        }));
      }
      notifyToast("Список диалогов CRM синхронизирован", "ok");
    } catch (err) {
      notifyToast(err instanceof Error ? err.message : "Не удалось синхронизировать чаты", "error");
    } finally {
      setSyncing(false);
    }
  }, [loadInboxList, selectedDialogId, sessionFilter]);

  const handleLoadOlderMessages = useCallback(async () => {
    const dlgId = selectedDialogId;
    if (dlgId == null || loadingOlderMessages) return;
    const current = messagesByDialog[dlgId] || [];
    const realMsgs = current.filter((m) => Number(m.id) > 0);
    const oldest = realMsgs[0];
    if (!oldest) {
      setHasMoreByDialog((prev) => ({ ...prev, [dlgId]: false }));
      return;
    }
    const beforeId = Number(oldest.telegram_message_id || oldest.id);
    setLoadingOlderMessages(true);
    try {
      const older = await fetchDialogMessages(dlgId, {
        beforeId,
        limit: MESSAGE_PAGE_LIMIT,
      });
      if (!older.length) {
        setHasMoreByDialog((prev) => ({ ...prev, [dlgId]: false }));
      } else {
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlgId]: mergeMessageLists(older, prev[dlgId] || []),
        }));
        setHasMoreByDialog((prev) => ({
          ...prev,
          [dlgId]: older.length >= MESSAGE_PAGE_LIMIT,
        }));
      }
    } catch (err) {
      notifyToast(err instanceof Error ? err.message : "Не удалось догрузить историю", "error");
    } finally {
      setLoadingOlderMessages(false);
    }
  }, [loadingOlderMessages, messagesByDialog, selectedDialogId]);

  const applyOutgoingSentDialogReset = useCallback(
    (dlg: DialogItem, preview: string, sentAt: string) => {
      const sentPatch: Partial<DialogItem> = {
        last_message_preview: preview,
        last_from_peer: 0,
        last_message_direction: "out",
        last_message_is_read: false,
        last_message_at: sentAt,
        unread_count: 0,
        waiting_our_answer: false,
        is_waiting_our_answer: false,
      };
      const dlgIdNum = Number(dlg.id);
      setDialogsById((prev) => {
        const curRow = prev[dlg.id] || dlg;
        const nextPeers = Array.isArray(curRow.peer_dialogs)
          ? curRow.peer_dialogs.map((p) =>
              Number(p.dialog_id) === dlgIdNum
                ? {
                    ...p,
                    last_from_peer: 0,
                    last_message_at: sentAt,
                    last_message_is_read: false,
                    unread_count: 0,
                    is_waiting_our_answer: false,
                  }
                : p,
            )
          : curRow.peer_dialogs;
        return {
          ...prev,
          [dlg.id]: {
            ...curRow,
            ...sentPatch,
            ...(nextPeers ? { peer_dialogs: nextPeers } : {}),
          },
        };
      });
      setAllDialogsPool((prevPool) =>
        prevPool.map((row) => {
          const isDirect = Number(row.id) === dlgIdNum;
          const hasPeer = Boolean(row.peer_dialogs?.some((p) => Number(p.dialog_id) === dlgIdNum));
          if (!isDirect && !hasPeer) return row;
          const nextPeers = Array.isArray(row.peer_dialogs)
            ? row.peer_dialogs.map((p) =>
                Number(p.dialog_id) === dlgIdNum
                  ? {
                      ...p,
                      last_from_peer: 0,
                      last_message_at: sentAt,
                      last_message_is_read: false,
                      unread_count: 0,
                      is_waiting_our_answer: false,
                    }
                  : p,
              )
            : row.peer_dialogs;
          return {
            ...row,
            ...sentPatch,
            ...(nextPeers ? { peer_dialogs: nextPeers } : {}),
          };
        }),
      );
      const matchedLead = matchLeadForDialog(dlg, stateRef.current.leads);
      const targetLeadId = dlg.lead_id ?? matchedLead?.id ?? null;
      if (targetLeadId != null) {
        const lidNum = Number(targetLeadId);
        setLeads((prev) =>
          prev.map((l) =>
            Number(l.id) === lidNum
              ? { ...l, read_status: "unread", last_message_is_read: false }
              : l,
          ),
        );
        setCardsByLeadId((prev) =>
          prev[lidNum]
            ? {
                ...prev,
                [lidNum]: {
                  ...prev[lidNum],
                  read_status: "unread",
                  last_message_is_read: false,
                },
              }
            : prev,
        );
      }
    },
    [],
  );

  const handleSendText = useCallback(
    async (
      text: string,
      opts?: { tempIdToRetry?: string; schedule_date?: string | null },
    ): Promise<"sent" | "failed-bubble" | "rejected"> => {
      const dlg = selectedDialog;
      setThreadError("");
      if (!dlg) {
        setThreadError("Выберите разговор");
        return "rejected";
      }
      const ownerAcc = accounts.find((a) => Number(a.id) === Number(dlg.account_id));
      if (!ownerAcc || ownerAcc.status !== "connected") {
        setThreadError("Аккаунт не подключён");
        notifyToast("Аккаунт не подключён", "error");
        return "rejected";
      }
      const clean = text.trim();
      if (!clean) {
        setThreadError("Напишите сообщение");
        notifyToast("Напишите сообщение", "error");
        return "rejected";
      }
      if (!dlg.id) {
        setThreadError("Чат ещё не в кэше");
        notifyToast("Чат ещё не в кэше", "error");
        return "rejected";
      }

      if (editingMessage) {
        const targetId = editingMessage.telegram_message_id || editingMessage.id;
        try {
          const updated = await editDialogMessage(dlg.id, Number(targetId), clean);
          setMessagesByDialog((prev) => ({
            ...prev,
            [dlg.id]: (prev[dlg.id] || []).map((m) =>
              Number(m.telegram_message_id || m.id) === Number(targetId)
                ? {
                    ...m,
                    ...updated,
                    text: clean,
                    edited_at: updated.edited_at || new Date().toISOString(),
                  }
                : m,
            ),
          }));
          setDialogsById((prev) => ({
            ...prev,
            [dlg.id]: { ...prev[dlg.id], last_message_preview: clean },
          }));
          setEditingMessage(null);
          notifyToast("Сообщение изменено", "ok");
          return "sent";
        } catch (err) {
          const msg = err instanceof Error ? err.message : "Не удалось изменить сообщение";
          setThreadError(msg);
          notifyToast(msg, "error");
          return "rejected";
        }
      }

      const tempId =
        opts?.tempIdToRetry || `tmp-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const replyId = replyToMessage ? replyToMessage.telegram_message_id || replyToMessage.id : null;
      const optimistic: MessageItem = {
        id: -Date.now(),
        dialog_id: dlg.id,
        direction: "out",
        text: clean,
        sent_at: new Date().toISOString(),
        schedule_date: opts?.schedule_date || null,
        reply_to_telegram_message_id: replyId ? Number(replyId) : null,
        is_read: false,
        read_at: null,
        clientTempId: tempId,
        localStatus: "sending",
      };

      setMessagesByDialog((prev) => {
        const list = prev[dlg.id] || [];
        const withoutOldTemp = list.filter((m) => m.clientTempId !== tempId);
        return { ...prev, [dlg.id]: [...withoutOldTemp, optimistic] };
      });
      setReplyToMessage(null);

      try {
        const sent = await sendDialogMessage(dlg.id, clean, replyId ? Number(replyId) : null, {
          schedule_date: opts?.schedule_date || null,
        });
        const confirmedSent: MessageItem = {
          ...sent,
          is_read: Boolean(sent.is_read),
          read_at: sent.read_at ?? null,
        };
        const hadUnread = Number(dlg.unread_count || 0) > 0;
        setMessagesByDialog((prev) => {
          const filtered = (prev[dlg.id] || []).filter((m) => m.clientTempId !== tempId);
          return { ...prev, [dlg.id]: mergeMessageLists(filtered, [confirmedSent]) };
        });
        setPinnedDialogId(dlg.id);
        if (!opts?.schedule_date) {
          applyOutgoingSentDialogReset(dlg, clean, confirmedSent.sent_at || new Date().toISOString());
        } else {
          notifyToast("Сообщение запланировано", "ok");
        }
        writeDraft(dlg, "");
        setDraftRevision((r) => r + 1);
        if (hadUnread) {
          markDialogReadApi(dlg.id).catch(() => {});
        }
        return "sent";
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Ошибка отправки";
        const isClientRejection = err instanceof ApiError && err.status >= 400 && err.status < 500;
        setMessagesByDialog((prev) => {
          const list = prev[dlg.id] || [];
          if (isClientRejection) {
            return { ...prev, [dlg.id]: list.filter((m) => m.clientTempId !== tempId) };
          }
          return {
            ...prev,
            [dlg.id]: list.map((m) =>
              m.clientTempId === tempId ? { ...m, localStatus: "failed", localError: msg } : m,
            ),
          };
        });
        setThreadError(msg);
        notifyToast(msg, "error");
        return isClientRejection ? "rejected" : "failed-bubble";
      }
    },
    [accounts, applyOutgoingSentDialogReset, editingMessage, replyToMessage, selectedDialog],
  );

  const handleSendScheduledText = useCallback(
    async (
      text: string,
      scheduleDate: string,
    ): Promise<"sent" | "failed-bubble" | "rejected"> => {
      return handleSendText(text, { schedule_date: scheduleDate });
    },
    [handleSendText],
  );

  const handleSendAndSnooze = useCallback(
    async (
      text: string,
      snoozeHours = 48,
    ): Promise<"sent" | "failed-bubble" | "rejected"> => {
      const dlg = selectedDialog;
      setThreadError("");
      if (!dlg?.id) {
        setThreadError("Выберите разговор");
        return "rejected";
      }
      const clean = text.trim();
      if (!clean) {
        setThreadError("Напишите сообщение");
        return "rejected";
      }
      try {
        const res = await sendAndSnoozeMessage(dlg.id, clean, snoozeHours);
        const nowIso = new Date().toISOString();
        const confirmed: MessageItem = res?.message
          ? {
              ...res.message,
              is_read: Boolean(res.message.is_read),
              read_at: res.message.read_at ?? null,
            }
          : {
              id: -Date.now(),
              dialog_id: dlg.id,
              direction: "out",
              text: clean,
              sent_at: nowIso,
              is_read: false,
              read_at: null,
            };
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlg.id]: mergeMessageLists(prev[dlg.id] || [], [confirmed]),
        }));
        setPinnedDialogId(dlg.id);
        applyOutgoingSentDialogReset(dlg, clean, confirmed.sent_at || nowIso);
        const snoozeUntil =
          res?.snooze_until || new Date(Date.now() + snoozeHours * 3600 * 1000).toISOString();
        const matchedLead = matchLeadForDialog(dlg, stateRef.current.leads);
        const targetLeadId = dlg.lead_id ?? matchedLead?.id ?? null;
        if (targetLeadId != null) {
          const lidNum = Number(targetLeadId);
          setLeads((prev) =>
            prev.map((l) =>
              Number(l.id) === lidNum
                ? { ...l, snooze_until: snoozeUntil, snooze_cancel_on_reply: 1 }
                : l,
            ),
          );
          setCardsByLeadId((prev) =>
            prev[lidNum]
              ? {
                  ...prev,
                  [lidNum]: {
                    ...prev[lidNum],
                    snooze_until: snoozeUntil,
                    snooze_cancel_on_reply: 1,
                  },
                }
              : prev,
          );
        }
        setDialogsById((prev) =>
          prev[dlg.id] ? { ...prev, [dlg.id]: { ...prev[dlg.id], snooze_until: snoozeUntil } } : prev,
        );
        writeDraft(dlg, "");
        setDraftRevision((r) => r + 1);
        notifyToast(`Отправлено · Напомним через ${snoozeHours}ч`, "ok");
        return "sent";
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Ошибка отправки + Snooze";
        setThreadError(msg);
        notifyToast(msg, "error");
        return "rejected";
      }
    },
    [applyOutgoingSentDialogReset, selectedDialog],
  );

  const handleSendMedia = useCallback(
    async (payload: {
      media_type: string;
      filename: string;
      mime_type: string;
      data_base64: string;
      caption?: string;
      duration?: number;
      schedule_date?: string | null;
    }): Promise<boolean> => {
      const dlg = selectedDialog;
      if (!dlg?.id) {
        notifyToast("Сначала выберите чат", "error");
        return false;
      }
      const replyId = replyToMessage ? replyToMessage.telegram_message_id || replyToMessage.id : null;
      try {
        const sent = await sendDialogMedia(dlg.id, {
          ...payload,
          reply_to_msg_id: replyId ? Number(replyId) : null,
        });
        const confirmedSent: MessageItem = {
          ...sent,
          is_read: Boolean(sent.is_read),
          read_at: sent.read_at ?? null,
        };
        const hadUnread = Number(dlg.unread_count || 0) > 0;
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlg.id]: mergeMessageLists(prev[dlg.id] || [], [confirmedSent]),
        }));
        setPinnedDialogId(dlg.id);
        const mediaPreview =
          confirmedSent.text ||
          (payload.media_type === "voice"
            ? "Голосовое сообщение"
            : payload.media_type === "video_note"
              ? "Видеокружок"
              : payload.filename);
        applyOutgoingSentDialogReset(
          dlg,
          mediaPreview,
          confirmedSent.sent_at || new Date().toISOString(),
        );
        setReplyToMessage(null);
        writeDraft(dlg, "");
        setDraftRevision((r) => r + 1);
        if (hadUnread) {
          markDialogReadApi(dlg.id).catch(() => {});
        }
        return true;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Ошибка отправки медиа", "error");
        return false;
      }
    },
    [applyOutgoingSentDialogReset, replyToMessage, selectedDialog],
  );

  const handleSendMediaMultipart = useCallback(
    async (
      formData: FormData,
      previewMeta?: { media_type?: string; filename?: string },
    ): Promise<boolean> => {
      const dlg = selectedDialog;
      if (!dlg?.id) {
        notifyToast("Сначала выберите чат", "error");
        return false;
      }
      const replyId = replyToMessage ? replyToMessage.telegram_message_id || replyToMessage.id : null;
      if (replyId != null && !formData.has("reply_to_msg_id")) {
        formData.set("reply_to_msg_id", String(replyId));
      }
      try {
        const sent = await sendDialogMediaMultipart(dlg.id, formData);
        const confirmedSent: MessageItem = {
          ...sent,
          is_read: Boolean(sent.is_read),
          read_at: sent.read_at ?? null,
        };
        const hadUnread = Number(dlg.unread_count || 0) > 0;
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlg.id]: mergeMessageLists(prev[dlg.id] || [], [confirmedSent]),
        }));
        setPinnedDialogId(dlg.id);
        const mType = previewMeta?.media_type || String(formData.get("media_type") || "");
        const fName = previewMeta?.filename || String(formData.get("filename") || "файл");
        const mediaPreview =
          confirmedSent.text ||
          (mType === "voice"
            ? "Голосовое сообщение"
            : mType === "video_note"
              ? "Видеокружок"
              : fName);
        applyOutgoingSentDialogReset(
          dlg,
          mediaPreview,
          confirmedSent.sent_at || new Date().toISOString(),
        );
        setReplyToMessage(null);
        writeDraft(dlg, "");
        setDraftRevision((r) => r + 1);
        if (hadUnread) {
          markDialogReadApi(dlg.id).catch(() => {});
        }
        return true;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Ошибка загрузки медиа", "error");
        return false;
      }
    },
    [applyOutgoingSentDialogReset, replyToMessage, selectedDialog],
  );

  const handleReactMessage = useCallback(
    async (msgId: number, emoji: string) => {
      const dlg = selectedDialog;
      if (!dlg?.id || !emoji) return;
      const dlgId = dlg.id;

      // Optimistic toggle
      setMessagesByDialog((prev) => ({
        ...prev,
        [dlgId]: (prev[dlgId] || []).map((m) => {
          const mid = Number(m.telegram_message_id || m.id);
          if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
          const existing = parseMessageReactions(m);
          const idx = existing.findIndex((r) => r.emoji === emoji);
          let nextReacts: MessageReaction[];
          if (idx >= 0) {
            const cur = existing[idx];
            if (cur.me) {
              nextReacts =
                cur.count <= 1
                  ? existing.filter((_, i) => i !== idx)
                  : existing.map((r, i) => (i === idx ? { ...r, count: r.count - 1, me: false } : r));
            } else {
              nextReacts = existing.map((r, i) =>
                i === idx ? { ...r, count: r.count + 1, me: true } : r,
              );
            }
          } else {
            nextReacts = [...existing, { emoji, count: 1, me: true }];
          }
          return { ...m, reactions: nextReacts };
        }),
      }));

      try {
        const res = await toggleMessageReaction(dlgId, msgId, emoji);
        if (Array.isArray(res?.reactions)) {
          setMessagesByDialog((prev) => ({
            ...prev,
            [dlgId]: (prev[dlgId] || []).map((m) => {
              const mid = Number(m.telegram_message_id || m.id);
              if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
              return { ...m, reactions: res.reactions! };
            }),
          }));
        }
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось поставить реакцию", "error");
      }
    },
    [selectedDialog],
  );

  const handleForwardMessage = useCallback(
    async (msgId: number, targetDialogId: number): Promise<boolean> => {
      const dlg = selectedDialog;
      if (!dlg?.id) return false;
      try {
        await forwardDialogMessage(dlg.id, msgId, targetDialogId);
        notifyToast("Сообщение переслано", "ok");
        return true;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось переслать", "error");
        return false;
      }
    },
    [selectedDialog],
  );

  const handleDeleteMessage = useCallback(
    async (msgId: number, revoke = true): Promise<boolean> => {
      const dlg = selectedDialog;
      if (!dlg?.id) return false;
      const dlgId = dlg.id;
      try {
        const res = await deleteDialogMessage(dlgId, msgId, revoke);
        const delAt = res?.deleted_at || new Date().toISOString();
        const delBy = res?.deleted_by || "Влад";
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlgId]: (prev[dlgId] || []).map((m) => {
            const mid = Number(m.telegram_message_id || m.id);
            if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
            return { ...m, deleted_at: delAt, deleted_by: delBy };
          }),
        }));
        notifyToast("Сообщение удалено (сохранено в аудите)", "ok");
        return true;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось удалить сообщение", "error");
        return false;
      }
    },
    [selectedDialog],
  );

  const handlePinMessage = useCallback(
    async (msgId: number, unpin = false) => {
      const dlg = selectedDialog;
      if (!dlg?.id) return;
      const dlgId = dlg.id;
      try {
        await pinDialogMessage(dlgId, msgId, unpin);
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlgId]: (prev[dlgId] || []).map((m) => {
            const mid = Number(m.telegram_message_id || m.id);
            if (mid === Number(msgId) || Number(m.id) === Number(msgId)) {
              return { ...m, is_pinned: !unpin };
            }
            return unpin ? m : { ...m, is_pinned: false };
          }),
        }));
        notifyToast(unpin ? "Сообщение откреплено" : "Сообщение закреплено", "ok");
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось закрепить", "error");
      }
    },
    [selectedDialog],
  );

  const handleTranscribeMessage = useCallback(
    async (msgId: number) => {
      const dlg = selectedDialog;
      if (!dlg?.id) return;
      const dlgId = dlg.id;
      setMessagesByDialog((prev) => ({
        ...prev,
        [dlgId]: (prev[dlgId] || []).map((m) => {
          const mid = Number(m.telegram_message_id || m.id);
          if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
          return { ...m, transcript_status: "pending" };
        }),
      }));
      try {
        const res = await transcribeDialogMessage(dlgId, msgId);
        const text = res.transcript_text ?? res.text ?? null;
        const status = res.transcript_status ?? res.status ?? (text ? "ready" : "unavailable");
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlgId]: (prev[dlgId] || []).map((m) => {
            const mid = Number(m.telegram_message_id || m.id);
            if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
            return {
              ...m,
              transcript_text: text,
              transcript_status: status,
              transcript_engine: res.engine ?? m.transcript_engine,
            };
          }),
        }));
      } catch (err) {
        setMessagesByDialog((prev) => ({
          ...prev,
          [dlgId]: (prev[dlgId] || []).map((m) => {
            const mid = Number(m.telegram_message_id || m.id);
            if (mid !== Number(msgId) && Number(m.id) !== Number(msgId)) return m;
            return { ...m, transcript_status: "error" };
          }),
        }));
        notifyToast(err instanceof Error ? err.message : "Ошибка расшифровки", "error");
      }
    },
    [selectedDialog],
  );

  const handleAddInternalNote = useCallback(
    async (
      arg1: number | string,
      arg2?: string | string[],
      arg3?: string[],
    ): Promise<InternalNoteItem | null> => {
      const targetDialogId = typeof arg1 === "number" ? arg1 : selectedDialog?.id;
      const rawBody = typeof arg1 === "number" ? (typeof arg2 === "string" ? arg2 : "") : arg1;
      const mentions = typeof arg1 === "number" ? arg3 : Array.isArray(arg2) ? arg2 : undefined;
      const clean = String(rawBody || "").trim();
      if (!targetDialogId || !clean) return null;
      try {
        const created = await createInternalNote(targetDialogId, clean, mentions);
        setInternalNotesByDialog((prev) => ({
          ...prev,
          [targetDialogId]: [...(prev[targetDialogId] || []), created],
        }));
        notifyToast("Внутренняя заметка добавлена", "ok");
        return created;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось сохранить заметку", "error");
        return null;
      }
    },
    [selectedDialog],
  );

  const handleRunVideoMacro = useCallback(
    async (explicitLeadId?: number | null): Promise<boolean> => {
      const dlg = selectedDialog;
      const lead = selectedLead;
      const targetLeadId = explicitLeadId ?? lead?.id ?? dlg?.lead_id ?? null;
      if (!targetLeadId) {
        notifyToast("Сначала привяжите лида к этому чату", "error");
        return false;
      }
      try {
        await runVideoMacro(Number(targetLeadId), dlg?.id ?? null);
        const nowIso = new Date().toISOString();
        const snoozeIso = new Date(Date.now() + 24 * 3600 * 1000).toISOString();
        setLeads((prev) =>
          prev.map((l) =>
            Number(l.id) === Number(targetLeadId)
              ? { ...l, video_status: "videos_sent", videos_sent_at: nowIso, snooze_until: snoozeIso }
              : l,
          ),
        );
        setCardsByLeadId((prev) => ({
          ...prev,
          [Number(targetLeadId)]: {
            ...(prev[Number(targetLeadId)] || {}),
            video_status: "videos_sent",
            videos_sent_at: nowIso,
            snooze_until: snoozeIso,
          } as LeadItem,
        }));
        if (dlg?.id) {
          setDialogsById((prev) => ({
            ...prev,
            [dlg.id]: {
              ...prev[dlg.id],
              video_status: "videos_sent",
              videos_sent_at: nowIso,
              snooze_until: snoozeIso,
            },
          }));
          loadContextForDialog(dlg).catch(() => {});
        }
        notifyToast("Макрос: видосы отправлены + Snooze 24ч", "ok");
        return true;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Ошибка макроса видосов", "error");
        return false;
      }
    },
    [loadContextForDialog, selectedDialog, selectedLead],
  );

  const handleEnrichLead = useCallback(
    async (explicitLeadId?: number | null) => {
      const dlg = selectedDialog;
      const lead = selectedLead;
      const targetLeadId = explicitLeadId ?? lead?.id ?? dlg?.lead_id ?? null;
      if (!targetLeadId) {
        notifyToast("Лид не выбран", "error");
        return;
      }
      try {
        const res = await enrichLeadApi(Number(targetLeadId));
        if (res && typeof res === "object" && "id" in res) {
          const updated = res as LeadItem;
          setLeads((prev) =>
            prev.map((l) => (Number(l.id) === Number(targetLeadId) ? { ...l, ...updated } : l)),
          );
          setCardsByLeadId((prev) => ({
            ...prev,
            [Number(targetLeadId)]: { ...(prev[Number(targetLeadId)] || {}), ...updated },
          }));
        }
        if (dlg) {
          await loadContextForDialog(dlg);
        }
        notifyToast("Данные лида обновлены", "ok");
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось обновить данные", "error");
      }
    },
    [loadContextForDialog, selectedDialog, selectedLead],
  );

  const handleChatState = useCallback(
    async (
      dialogIdOrPatch:
        | number
        | { pinned?: boolean; muted?: boolean | number; archived?: boolean },
      maybePatch?: { pinned?: boolean; muted?: boolean | number; archived?: boolean },
    ) => {
      const isPatchFirst = typeof dialogIdOrPatch === "object" && dialogIdOrPatch !== null;
      const dialogId = isPatchFirst ? selectedDialog?.id : dialogIdOrPatch;
      const patch = isPatchFirst ? dialogIdOrPatch : maybePatch || {};
      if (!dialogId) return;
      setDialogsById((prev) => {
        const cur = prev[dialogId];
        if (!cur) return prev;
        return {
          ...prev,
          [dialogId]: {
            ...cur,
            ...(patch.pinned !== undefined ? { is_pinned_chat: patch.pinned } : {}),
            ...(patch.muted !== undefined ? { muted: patch.muted } : {}),
            ...(patch.archived !== undefined ? { archived: patch.archived } : {}),
          },
        };
      });
      try {
        await setDialogChatState(dialogId, patch);
        if (patch.archived) {
          notifyToast("Диалог убран в архив", "ok");
        } else if (patch.pinned !== undefined) {
          notifyToast(patch.pinned ? "Чат закреплён сверху" : "Чат откреплён", "ok");
        } else if (patch.muted !== undefined) {
          notifyToast(patch.muted ? "Уведомления отключены" : "Уведомления включены", "ok");
        }
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось обновить чат", "error");
      }
    },
    [selectedDialog?.id],
  );

  const handleMarkAllNotifsRead = useCallback(async (id?: number) => {
    const nowIso = new Date().toISOString();
    setNotifications((prev) =>
      prev.map((n) => (id == null || n.id === id ? { ...n, read_at: n.read_at || nowIso } : n)),
    );
    try {
      await markNotificationsRead(id);
    } catch {
      /* ignore non-fatal */
    }
  }, []);

  const handleSendTyping = useCallback(
    async (action: "typing" | "record_audio" | "record_round" | "cancel" = "typing") => {
      if (selectedDialogId == null) return;
      await sendTypingAction(selectedDialogId, action);
    },
    [selectedDialogId],
  );

  const handleStartDirectDialog = useCallback(
    async (payload: {
      handle: string;
      account_id?: number | null;
      name?: string | null;
    }): Promise<DialogItem | null> => {
      try {
        const accId = payload.account_id ?? connectedAccounts[0]?.id ?? null;
        const created = await startDirectDialogApi({ ...payload, account_id: accId });
        if (created?.id) {
          upsertDialogsBatch([created], false);
          await selectDialog(created, { markRead: true });
          notifyToast("Чат открыт", "ok");
          return created;
        }
        return null;
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось открыть чат", "error");
        return null;
      }
    },
    [connectedAccounts, selectDialog, upsertDialogsBatch],
  );

  const handleMarkUnread = useCallback(async () => {
    const dlg = selectedDialog;
    if (!dlg?.id) {
      setThreadError("Выберите разговор");
      notifyToast("Выберите разговор", "error");
      return;
    }
    try {
      pendingReadIdsRef.current.delete(dlg.id);
      const res = await markDialogUnreadApi(dlg.id);
      setPinnedDialogId(dlg.id);
      const nextUnread = Number(
        (res as { unread_count?: number })?.unread_count ??
          Math.max(1, Number(dlg.unread_count) || 0),
      );
      setDialogsById((prev) => {
        const updated = {
          ...prev,
          [dlg.id]: {
            ...(prev[dlg.id] || dlg),
            unread_count: nextUnread,
            last_from_peer: 1,
            is_waiting_our_answer: true,
          },
        };
        if (!(res && "counts" in res)) {
          setCounts(computeLocalCounts(Object.values(updated), sessionFilter, leads));
        }
        return updated;
      });
      if (res && "counts" in res) {
        setCounts(
          resolveCountsFromResponse(
            res as unknown as InboxResponsePayload,
            sessionFilter,
            connectedAccounts.length,
            allDialogsPool,
            leads,
          ),
        );
      }
      notifyToast("Диалог отмечен непрочитанным", "ok");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Не удалось отметить непрочитанным";
      setThreadError(msg);
      notifyToast(msg, "error");
    }
  }, [allDialogsPool, connectedAccounts.length, leads, selectedDialog, sessionFilter]);

  const handleMoveStage = useCallback(
    async (targetStatus: string) => {
      const dlg = selectedDialog;
      if (!dlg || !targetStatus) return;
      const existingLead = matchLeadForDialog(dlg, leads);
      const targetLeadId =
        existingLead?.id ??
        (dlg.lead_id != null && Number(dlg.lead_id) > 0 ? Number(dlg.lead_id) : null);
      try {
        let updated: LeadItem;
        if (targetLeadId != null) {
          updated = await patchLeadApi(targetLeadId, { status: targetStatus });
        } else {
          const accId = dlg.account_id || connectedAccounts[0]?.id || null;
          updated = await createLeadApi({
            account_id: accId,
            telegram_user_id: dlg.telegram_user_id ?? dlg.peer_id ?? null,
            username: dlg.username || null,
            name: dlg.name || dlg.title || dlg.username || "Контакт",
            phone: dlg.phone || null,
            status: targetStatus,
            dialog_id: dlg.id,
          });
        }
        const nextLeads = (() => {
          const cur = stateRef.current.leads;
          const idx = cur.findIndex((l) => Number(l.id) === Number(updated.id));
          if (idx >= 0) {
            const copy = [...cur];
            copy[idx] = { ...copy[idx], ...updated };
            return copy;
          }
          return [updated, ...cur];
        })();
        setLeads(nextLeads);
        const closedStage = isLeadStatusClosed(updated.status, updated.airtable_status);
        const buildDialogPatch = (row: DialogItem): Partial<DialogItem> => ({
          lead_id: updated.id,
          lead_status: updated.status,
          lead_airtable_status: updated.airtable_status ?? null,
          ...(closedStage
            ? {
                is_waiting_our_answer: false,
                waiting_our_answer: false,
                sla_level: "none",
                is_ghosting_rescue: false,
              }
            : {
                is_waiting_our_answer: Number(row.last_from_peer || 0) === 1,
                waiting_our_answer: Number(row.last_from_peer || 0) === 1,
              }),
        });
        setDialogsById((prev) => {
          const next = { ...prev };
          if (next[dlg.id]) {
            next[dlg.id] = { ...next[dlg.id], ...buildDialogPatch(next[dlg.id]) };
          }
          for (const key of Object.keys(next)) {
            const row = next[Number(key)];
            if (row && doesDialogMatchLead(row, updated)) {
              next[Number(key)] = { ...row, ...buildDialogPatch(row) };
            }
          }
          return next;
        });
        const nextPool = stateRef.current.allDialogsPool.map((row) =>
          Number(row.id) === Number(dlg.id) || doesDialogMatchLead(row, updated)
            ? { ...row, ...buildDialogPatch(row) }
            : row,
        );
        setAllDialogsPool(nextPool);
        setCounts(computeLocalCounts(nextPool, stateRef.current.sessionFilter, nextLeads));
        const ctxPatch = buildDialogPatch(dlg);
        window.__CRM_BRIDGE__?.onLeadUpdated?.(updated);
        loadContextForDialog({ ...dlg, ...ctxPatch }).catch(() => {});
        const stLabel = stages.find((s) => s.key === targetStatus)?.label || targetStatus;
        notifyToast(`Этап: «${stLabel}»`, "ok");
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось сменить этап", "error");
      }
    },
    [connectedAccounts, leads, loadContextForDialog, selectedDialog, stages],
  );

  const handleCreateLeadFromDialog = useCallback(async () => {
    const dlg = selectedDialog;
    if (!dlg) return;
    try {
      const created = await createLeadApi({
        account_id: dlg.account_id,
        telegram_user_id: dlg.telegram_user_id ?? dlg.peer_id ?? null,
        username: dlg.username || null,
        name: dlg.name || dlg.title || dlg.username || "Контакт",
        phone: dlg.phone || null,
        dialog_id: dlg.id,
      });
      const nextLeads = [created, ...stateRef.current.leads];
      setLeads(nextLeads);
      const leadPatch: Partial<DialogItem> = {
        lead_id: created.id,
        lead_status: created.status,
        lead_airtable_status: created.airtable_status ?? null,
      };
      setDialogsById((prev) => ({
        ...prev,
        [dlg.id]: { ...prev[dlg.id], ...leadPatch },
      }));
      const nextPool = stateRef.current.allDialogsPool.map((row) =>
        Number(row.id) === Number(dlg.id) || doesDialogMatchLead(row, created)
          ? { ...row, ...leadPatch }
          : row,
      );
      setAllDialogsPool(nextPool);
      setCounts(computeLocalCounts(nextPool, stateRef.current.sessionFilter, nextLeads));
      window.__CRM_BRIDGE__?.onLeadUpdated?.(created);
      loadContextForDialog({ ...dlg, ...leadPatch }).catch(() => {});
      notifyToast("Записан в лиды", "ok");
    } catch (err) {
      notifyToast(err instanceof Error ? err.message : "Не удалось создать лида", "error");
    }
  }, [loadContextForDialog, selectedDialog]);

  const handleSwitchAccount = useCallback(
    async (targetAccountId: number) => {
      const dlg = selectedDialog;
      if (!dlg) return;
      const targetAcc = accounts.find((a) => Number(a.id) === Number(targetAccountId));
      if (targetAcc && isAccountDead(targetAcc)) {
        notifyToast("Этот аккаунт недоступен или заморожен", "error");
        return;
      }
      setSwitchingAccount(true);
      try {
        const res = await switchDialogAccountApi({
          dialog_id: dlg.id,
          lead_id: dlg.lead_id ?? selectedLead?.id ?? null,
          peer_id: dlg.peer_id ?? dlg.telegram_user_id ?? null,
          username: dlg.username ?? selectedLead?.username ?? null,
          target_account_id: targetAccountId,
          name: dlg.name ?? selectedLead?.name ?? null,
          phone: dlg.phone ?? selectedLead?.phone ?? null,
        });
        if (res?.dialog?.id) {
          const basePeers = Array.isArray(dlg.peer_dialogs) ? [...dlg.peer_dialogs] : [];
          if (!basePeers.some((p) => Number(p.dialog_id) === Number(res.dialog.id))) {
            basePeers.push({
              dialog_id: Number(res.dialog.id),
              account_id: Number(res.dialog.account_id),
              unread_count: Number(res.dialog.unread_count || 0),
              last_message_at: res.dialog.last_message_at,
              last_from_peer: res.dialog.last_from_peer ?? undefined,
              is_waiting_our_answer: res.dialog.is_waiting_our_answer ?? undefined,
            });
          }
          const nextDlg: DialogItem = {
            ...res.dialog,
            peer_dialogs: basePeers,
          };
          const groupIds = new Set<number>([
            Number(dlg.id),
            Number(nextDlg.id),
            ...basePeers.map((p) => Number(p.dialog_id)),
          ]);
          setDialogsById((prev) => ({
            ...prev,
            [nextDlg.id]: nextDlg,
          }));
          setDialogOrder((prevOrder) => {
            const out: number[] = [];
            let inserted = false;
            for (const id of prevOrder) {
              if (groupIds.has(Number(id))) {
                if (!inserted) {
                  out.push(Number(nextDlg.id));
                  inserted = true;
                }
              } else {
                out.push(id);
              }
            }
            if (!inserted) out.unshift(Number(nextDlg.id));
            return out;
          });
          if (Array.isArray(res.messages)) {
            setMessagesByDialog((prev) => ({
              ...prev,
              [nextDlg.id]: mergeMessageLists(prev[nextDlg.id] || [], res.messages!),
            }));
          }
          await selectDialog(nextDlg, { markRead: false, forceReload: !res.messages?.length });
          notifyToast("Сессия переключена", "ok");
        }
      } catch (err) {
        notifyToast(err instanceof Error ? err.message : "Не удалось переключить аккаунт", "error");
      } finally {
        setSwitchingAccount(false);
      }
    },
    [accounts, selectDialog, selectedDialog, selectedLead],
  );

  const handleAddNote = useCallback(
    async (leadId: number, body: string) => {
      await addLeadNoteApi(leadId, body);
      const card = await fetchLeadCard(leadId).catch(() => null);
      if (card) {
        setCardsByLeadId((prev) => ({ ...prev, [leadId]: card }));
      }
      if (selectedDialog) {
        await loadContextForDialog(selectedDialog);
      }
      notifyToast("Заметка записана", "ok");
    },
    [loadContextForDialog, selectedDialog],
  );

  const handlePatchLeadField = useCallback(async (leadId: number, patch: Record<string, unknown>) => {
    const updated = await patchLeadApi(leadId, patch);
    const nextLeads = stateRef.current.leads.map((l) =>
      Number(l.id) === Number(leadId) ? { ...l, ...updated } : l,
    );
    setLeads(nextLeads);
    setCardsByLeadId((prev) => ({ ...prev, [leadId]: { ...(prev[leadId] || {}), ...updated } }));
    if (patch.status !== undefined || updated.status) {
      const closedStage = isLeadStatusClosed(updated.status, updated.airtable_status);
      const buildDialogPatch = (row: DialogItem): Partial<DialogItem> => ({
        lead_id: updated.id,
        lead_status: updated.status,
        lead_airtable_status: updated.airtable_status ?? null,
        ...(closedStage
          ? {
              is_waiting_our_answer: false,
              waiting_our_answer: false,
              sla_level: "none",
              is_ghosting_rescue: false,
            }
          : {
              is_waiting_our_answer: Number(row.last_from_peer || 0) === 1,
              waiting_our_answer: Number(row.last_from_peer || 0) === 1,
            }),
      });
      setDialogsById((prev) => {
        const next = { ...prev };
        for (const key of Object.keys(next)) {
          const row = next[Number(key)];
          if (row && doesDialogMatchLead(row, updated)) {
            next[Number(key)] = { ...row, ...buildDialogPatch(row) };
          }
        }
        return next;
      });
      const nextPool = stateRef.current.allDialogsPool.map((row) =>
        doesDialogMatchLead(row, updated) ? { ...row, ...buildDialogPatch(row) } : row,
      );
      setAllDialogsPool(nextPool);
      setCounts(computeLocalCounts(nextPool, stateRef.current.sessionFilter, nextLeads));
    }
    window.__CRM_BRIDGE__?.onLeadUpdated?.(updated);
    notifyToast("Сохранено", "ok");
  }, []);

  const handleCreateSnippet = useCallback(
    async (payload: { shortcut: string; title: string; body: string }) => {
      const created = await createSnippetApi(payload);
      const fresh = await fetchSnippetsApi().catch(() => [...snippets, created]);
      setSnippets(fresh);
      notifyToast(`Шаблон ${created.shortcut} добавлен`, "ok");
      return created;
    },
    [snippets],
  );

  const handleDeleteSnippet = useCallback(
    async (snippetId: number) => {
      await deleteSnippetApi(snippetId);
      const fresh = await fetchSnippetsApi().catch(() => snippets.filter((s) => s.id !== snippetId));
      setSnippets(fresh);
      notifyToast("Шаблон удалён", "ok");
    },
    [snippets],
  );

  // Listen to shell rail queue events
  useEffect(() => {
    const onQueueEvent = (ev: Event) => {
      const detail = (ev as CustomEvent<{ queue?: VladQueueKey }>).detail;
      if (detail?.queue) {
        handleSelectQueue(detail.queue);
      }
    };
    window.addEventListener("softugc:set-queue", onQueueEvent);
    return () => window.removeEventListener("softugc:set-queue", onQueueEvent);
  }, [handleSelectQueue]);

  // Register global window.__INBOX_V2_BRIDGE__
  useEffect(() => {
    window.__INBOX_V2_BRIDGE__ = {
      selectDialogById: async (dialogId: number) => {
        const findTarget = (list?: DialogItem[]): DialogItem | null => {
          const map = stateRef.current.dialogsById;
          if (map[dialogId]) return map[dialogId];
          for (const row of Object.values(map)) {
            if (row.peer_dialogs?.some((p) => Number(p.dialog_id) === dialogId)) {
              return row;
            }
          }
          if (Array.isArray(list)) {
            const direct = list.find(
              (r) =>
                Number(r.id) === dialogId ||
                r.peer_dialogs?.some((p) => Number(p.dialog_id) === dialogId),
            );
            if (direct) return direct;
          }
          return null;
        };
        setIsInboxActive(true);
        const existing = findTarget();
        if (existing) {
          await selectDialog(existing, { markRead: true });
          return;
        }
        if (inflightInboxLoadRef.current) {
          const inflightList = await inflightInboxLoadRef.current.promise.catch(
            () => [] as DialogItem[],
          );
          const afterInflight = findTarget(inflightList);
          if (afterInflight) {
            await selectDialog(afterInflight, { markRead: true });
            return;
          }
        }
        const loaded = await loadInboxList({ silent: false });
        const found = findTarget(loaded);
        if (found) await selectDialog(found, { markRead: true });
      },
      prefillDraftForDialog: async (dialogId: number, text: string) => {
        const cleanId = Number(dialogId);
        const cleanText = String(text || "");
        if (cleanText.trim()) {
          window.__PENDING_DEEP_LINK_DRAFT__ = { dialogId: cleanId, text: cleanText };
        }
        await window.__INBOX_V2_BRIDGE__?.selectDialogById?.(cleanId);
        if (!cleanText.trim()) return;
        const map = stateRef.current.dialogsById;
        let target: DialogItem | undefined = map[cleanId];
        if (!target) {
          target = Object.values(map).find(
            (row) =>
              Number(row.id) === cleanId ||
              row.peer_dialogs?.some((p) => Number(p.dialog_id) === cleanId),
          );
        }
        if (target) {
          writeDraft(target, cleanText);
          setDraftRevision((r) => r + 1);
        }
        window.dispatchEvent(
          new CustomEvent("softugc:prefill-draft", {
            detail: { dialogId: cleanId, text: cleanText },
          }),
        );
      },
      openLeadDialog: async (leadOrId: number | LeadItem) => {
        let lead =
          typeof leadOrId === "number"
            ? stateRef.current.leads.find((l) => Number(l.id) === Number(leadOrId))
            : leadOrId;
        if (!lead && typeof leadOrId === "number") {
          const fetchedLeads = await fetchLeadsApi().catch(() => [] as LeadItem[]);
          if (Array.isArray(fetchedLeads) && fetchedLeads.length) {
            setLeads(fetchedLeads);
            lead = fetchedLeads.find((l) => Number(l.id) === Number(leadOrId));
          }
        }
        if (!lead) return;
        const cleanUser = String(lead.username || "").replace(/^@+/, "").toLowerCase();
        const allVals = Object.values(stateRef.current.dialogsById);
        let found = allVals.find(
          (d) =>
            (lead.id && Number(d.lead_id) === Number(lead.id)) ||
            (lead.telegram_user_id &&
              Number(d.telegram_user_id ?? d.peer_id) === Number(lead.telegram_user_id)) ||
            (cleanUser &&
              String(d.username || "").replace(/^@+/, "").toLowerCase() === cleanUser),
        );
        if (!found) {
          const connected = stateRef.current.accounts.filter((a) => a.status === "connected");
          const accId = lead.account_id || connected[0]?.id;
          if (accId) {
            try {
              found = await openDialogByLeadApi({
                lead_id: lead.id,
                account_id: Number(accId),
                telegram_user_id: lead.telegram_user_id ?? null,
                username: cleanUser || null,
                name: lead.name || cleanUser || "Контакт",
                phone: lead.phone || null,
              });
            } catch {
              found = undefined;
            }
          }
        }
        if (!found) {
          notifyToast("Этот чат ещё не открыт в списке", "error");
          return;
        }
        if (stateRef.current.inboxMode === "unified") {
          const existingPrimary = findUnifiedPrimaryId(
            stateRef.current.dialogsById,
            stateRef.current.dialogOrder,
            found,
          );
          if (existingPrimary != null && existingPrimary !== Number(found.id)) {
            const existingRow = stateRef.current.dialogsById[existingPrimary];
            const peers = Array.isArray(existingRow?.peer_dialogs)
              ? [...existingRow.peer_dialogs]
              : [];
            if (!peers.some((p) => Number(p.dialog_id) === Number(found!.id))) {
              peers.push({
                dialog_id: Number(found.id),
                account_id: Number(found.account_id),
                unread_count: Number(found.unread_count || 0),
                last_message_at: found.last_message_at,
                last_from_peer: found.last_from_peer ?? undefined,
                is_waiting_our_answer: found.is_waiting_our_answer ?? undefined,
              });
            }
            found = { ...found, peer_dialogs: peers };
            setDialogsById((prev) => ({ ...prev, [found!.id]: found! }));
            setDialogOrder((prevOrder) =>
              prevOrder.map((id) => (id === existingPrimary ? Number(found!.id) : id)),
            );
          } else {
            upsertDialogsBatch([found], false);
          }
        } else {
          upsertDialogsBatch([found], false);
        }
        window.__CRM_BRIDGE__?.switchSheet?.("inbox");
        await selectDialog(found, { markRead: true });
      },
      refresh: async (opts?: { accountId?: string | number }) => {
        const nextSess = opts?.accountId != null ? String(opts.accountId) : undefined;
        if (nextSess != null) setSessionFilter(nextSess);
        const listPromise =
          nextSess == null && inflightInboxLoadRef.current
            ? inflightInboxLoadRef.current.promise
            : loadInboxList({ silent: true, ...(nextSess != null ? { session: nextSess } : {}) });
        await Promise.all([
          listPromise,
          fetchSnippetsApi().then(setSnippets).catch(() => {}),
        ]);
      },
      setAccounts: (nextAccounts: AccountItem[]) => {
        if (Array.isArray(nextAccounts)) setAccounts(nextAccounts);
      },
      setLeads: (nextLeads: LeadItem[]) => {
        if (Array.isArray(nextLeads)) setLeads(nextLeads);
      },
      setStages: (nextStages: StageItem[]) => {
        if (Array.isArray(nextStages) && nextStages.length) setStages(nextStages);
      },
      setQueue: (queue: VladQueueKey) => {
        handleSelectQueue(queue);
      },
      setVladQueue: (queue: VladQueueKey) => {
        handleSelectQueue(queue);
      },
      setFolderId: (folderId: number | null) => {
        handleSelectFolder(folderId);
      },
      getState: () => {
        const cur = stateRef.current;
        return {
          activeDialogId: cur.selectedDialogId,
          mode: cur.inboxMode,
          searchMode: cur.searchMode,
          sessionFilter: cur.sessionFilter,
          activeQueue: cur.activeQueue,
          counts: cur.counts,
          dialogCount: cur.dialogOrder.length,
          liveOk: cur.liveOk,
        };
      },
    };
  }, [handleSelectFolder, handleSelectQueue, loadInboxList, selectDialog, upsertDialogsBatch]);

  const selectedMessages = selectedDialogId != null ? messagesByDialog[selectedDialogId] || [] : [];
  const selectedProfileKey = selectedDialog
    ? `${selectedDialog.id}:${selectedDialog.lead_id ?? selectedLead?.id ?? "none"}`
    : "";
  const selectedProfile = selectedProfileKey ? profilesByKey[selectedProfileKey] || null : null;
  const resolvedLeadId =
    selectedLead?.id ?? selectedDialog?.lead_id ?? selectedProfile?.lead?.id ?? null;
  const selectedLeadCard =
    resolvedLeadId != null
      ? cardsByLeadId[Number(resolvedLeadId)] || selectedProfile?.lead || selectedLead || null
      : selectedProfile?.lead || null;

  const internalNotes =
    selectedDialogId != null ? internalNotesByDialog[selectedDialogId] || [] : [];
  const presenceUsers = selectedDialogId != null ? presenceByDialog[selectedDialogId] || [] : [];
  const hasMoreMessages =
    selectedDialogId != null ? Boolean(hasMoreByDialog[selectedDialogId]) : false;
  const unreadNotificationsCount = useMemo(
    () => notifications.filter((n) => !n.read_at).length,
    [notifications],
  );

  const hasDraftForDialog = useCallback(
    (d: DialogItem): boolean => {
      const k = draftKeyForDialog(d);
      return Boolean(k && draftKeys.has(k));
    },
    [draftKeys],
  );

  const allDialogs = useMemo(
    () => (allDialogsPool.length ? allDialogsPool : visibleDialogs),
    [allDialogsPool, visibleDialogs],
  );

  return {
    accounts,
    connectedAccounts,
    hasWhatsappAccount,
    leads,
    stages,
    snippets,
    folders,
    inboxMode,
    searchMode,
    sessionFilter,
    activeChips,
    activeQueue,
    activeFolderId,
    query,
    telegramSubmittedQuery,
    visibleDialogs,
    allDialogs,
    inboxViewState: effectiveInboxViewState,
    inboxError,
    counts,
    workspaceTotalDialogs,
    liveOk,
    syncing,
    selectedDialog,
    selectedLead: selectedLeadCard,
    selectedProfile,
    selectedMessages,
    internalNotes,
    notifications,
    unreadNotificationsCount,
    presenceUsers,
    hasMoreMessages,
    loadingOlderMessages,
    threadViewState,
    threadError,
    replyToMessage,
    editingMessage,
    switchingAccount,
    setReplyToMessage,
    setEditingMessage,
    setActiveQueue,
    setActiveFolderId,
    setDraftRevision,
    hasDraftForDialog,
    selectDialog,
    handleQueryChange,
    handleSearchSubmit,
    handleSearchModeChange,
    handleSessionChange,
    handleInboxModeChange,
    handleToggleChip,
    handleSelectQueue,
    handleSelectFolder,
    handleSyncNow,
    handleLoadOlderMessages,
    handleSendText,
    handleSendScheduledText,
    handleSendAndSnooze,
    handleSendMedia,
    handleSendMediaMultipart,
    handleReactMessage,
    handleForwardMessage,
    handleDeleteMessage,
    handlePinMessage,
    handleTranscribeMessage,
    handleAddInternalNote,
    handleRunVideoMacro,
    handleEnrichLead,
    handleChatState,
    handleMarkAllNotifsRead,
    handleSendTyping,
    handleStartDirectDialog,
    handleMarkUnread,
    handleMoveStage,
    handleCreateLeadFromDialog,
    handleSwitchAccount,
    handleAddNote,
    handlePatchLeadField,
    handleCreateSnippet,
    handleDeleteSnippet,
  };
}
