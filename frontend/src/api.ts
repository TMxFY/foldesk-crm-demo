import type {
  AbRp100AnalyticsResponse,
  AccountFailoverResponse,
  AccountHealthMatrixResponse,
  AccountItem,
  AiDraftMode,
  AiReplyDraftResponse,
  CalendarEventItem,
  ClientProfileData,
  DialogItem,
  FolderItem,
  InboxResponsePayload,
  InternalNoteItem,
  LeadItem,
  LeadsBootResponse,
  MessageItem,
  MessageReaction,
  NotificationItem,
  PresenceItem,
  SendAndSnoozeResponse,
  SnippetItem,
  StageItem,
  TodayFocusData,
} from "./types";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function parseApiResponse<T>(resp: Response): Promise<T> {
  const text = await resp.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!resp.ok) {
    const detail =
      parsed && typeof parsed === "object" && "detail" in parsed
        ? String((parsed as { detail: unknown }).detail)
        : parsed && typeof parsed === "object" && "error" in parsed
          ? String((parsed as { error: unknown }).error)
          : typeof parsed === "string" && parsed
            ? parsed
            : `HTTP ${resp.status}`;
    throw new ApiError(resp.status, detail);
  }
  return parsed as T;
}

const GET_CACHE_TTL_MS = 60000;
const INBOX_DEDUP_TTL_MS = 2000;
const MSG_PREFETCH_TTL_MS = 15000;
const _getCache = new Map<string, { expiresAt: number; promise: Promise<unknown> }>();
const _msgPrefetchCache = new Map<number, { expiresAt: number; promise: Promise<MessageItem[]> }>();

function invalidateGetCaches(mutatedPath?: string): void {
  _getCache.clear();
  if (mutatedPath) {
    const dlgMatch = mutatedPath.match(/^\/api\/(?:inbox\/)?dialogs\/(\d+)\//);
    if (dlgMatch) {
      _msgPrefetchCache.delete(Number(dlgMatch[1]));
    } else if (mutatedPath.includes("/sync") || mutatedPath.includes("/open-by-lead")) {
      _msgPrefetchCache.clear();
    }
  }
}

export function invalidateDialogMessagesCache(dialogId?: number): void {
  if (dialogId == null) {
    _msgPrefetchCache.clear();
    return;
  }
  const id = Number(dialogId);
  if (Number.isFinite(id) && id > 0) {
    _msgPrefetchCache.delete(id);
  }
}

export function invalidateLeadsCache(): void {
  _getCache.delete("leads:compact");
  for (const key of Array.from(_getCache.keys())) {
    if (key.startsWith("leads:boot:")) {
      _getCache.delete(key);
    }
  }
}

export function invalidateStagesCache(): void {
  _getCache.delete("stages");
}

function cachedGet<T>(key: string, fetcher: () => Promise<T>, ttlMs = GET_CACHE_TTL_MS): Promise<T> {
  const now = Date.now();
  const hit = _getCache.get(key);
  if (hit && hit.expiresAt > now) {
    return hit.promise as Promise<T>;
  }
  const promise = fetcher().catch((err) => {
    const cur = _getCache.get(key);
    if (cur && cur.promise === promise) {
      _getCache.delete(key);
    }
    throw err;
  });
  _getCache.set(key, { expiresAt: now + ttlMs, promise });
  return promise;
}

export async function apiFetch<T = unknown>(
  path: string,
  options?: { method?: string; body?: unknown; signal?: AbortSignal },
): Promise<T> {
  const method = (options?.method || "GET").toUpperCase();
  if (
    method !== "GET" &&
    !path.endsWith("/presence") &&
    !path.endsWith("/typing")
  ) {
    invalidateGetCaches(path);
  }
  const headers: Record<string, string> = {};
  let body: string | undefined;
  if (options?.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  const resp = await fetch(path, {
    method,
    headers,
    body,
    credentials: "same-origin",
    signal: options?.signal,
  });
  return parseApiResponse<T>(resp);
}

export function normalizeInboxResponse(raw: InboxResponsePayload | DialogItem[]): InboxResponsePayload {
  if (Array.isArray(raw)) {
    return { dialogs: raw };
  }
  return {
    dialogs: Array.isArray(raw?.dialogs) ? raw.dialogs : [],
    counts: raw?.counts ?? null,
    queue_counts: raw?.queue_counts ?? null,
    all_counts: raw?.all_counts ?? null,
    raw_counts: raw?.raw_counts ?? null,
    workspace_total_dialogs: raw?.workspace_total_dialogs ?? raw?.total_dialogs ?? null,
    total_dialogs: raw?.total_dialogs ?? raw?.workspace_total_dialogs ?? null,
    grouped_total_leads: raw?.grouped_total_leads ?? null,
    q_applied: raw?.q_applied,
    search_applied: raw?.search_applied,
  };
}

export async function fetchInbox(params: {
  accountId: string;
  groupByLead: boolean;
  chips: string[];
  q: string;
  queue?: string;
  folderId?: number | null;
}): Promise<InboxResponsePayload> {
  const qs = new URLSearchParams({
    account_id: params.accountId || "0",
    crm_only: "1",
    with_counts: "1",
    compact: "1",
  });
  if (params.groupByLead) qs.set("group_by_lead", "1");
  if (params.chips.length) qs.set("chip", params.chips.join(","));
  if (params.q.trim()) qs.set("q", params.q.trim());
  if (params.queue && params.queue !== "all") qs.set("queue", params.queue);
  if (params.folderId != null) qs.set("folder_id", String(params.folderId));

  const qsStr = qs.toString();
  return cachedGet(
    `inbox:${qsStr}`,
    async () => {
      const res = await apiFetch<InboxResponsePayload | DialogItem[]>(`/api/inbox?${qsStr}`);
      return normalizeInboxResponse(res);
    },
    INBOX_DEDUP_TTL_MS,
  );
}

export async function searchTelegramInbox(accountId: string, q: string): Promise<DialogItem[]> {
  const qs = new URLSearchParams({
    account_id: accountId || "0",
    q,
    crm_only: "1",
  });
  try {
    const res = await apiFetch<DialogItem[] | InboxResponsePayload>(
      `/api/inbox/telegram-search?${qs.toString()}`,
    );
    return Array.isArray(res) ? res : res.dialogs || [];
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      const res = await apiFetch<DialogItem[] | InboxResponsePayload>(
        `/api/accounts/${encodeURIComponent(accountId || "0")}/dialogs?q=${encodeURIComponent(q)}&crm_only=1`,
      );
      return Array.isArray(res) ? res : res.dialogs || [];
    }
    throw err;
  }
}

export async function syncInboxNow(accountId: number | null): Promise<void> {
  await apiFetch("/api/inbox/sync", {
    method: "POST",
    body: { account_id: accountId, crm_only: true },
  });
}

export function prefetchDialogMessages(dialogId: number, limit = 50): Promise<MessageItem[]> {
  const id = Number(dialogId);
  if (!Number.isFinite(id) || id <= 0) return Promise.resolve([]);
  const now = Date.now();
  const hit = _msgPrefetchCache.get(id);
  if (hit && hit.expiresAt > now) {
    return hit.promise;
  }
  const promise = apiFetch<MessageItem[] | { messages?: MessageItem[] }>(
    `/api/dialogs/${id}/messages?limit=${limit}&fast=1`,
  )
    .then((res) => (Array.isArray(res) ? res : Array.isArray(res?.messages) ? res.messages : []))
    .catch((err) => {
      const cur = _msgPrefetchCache.get(id);
      if (cur && cur.promise === promise) {
        _msgPrefetchCache.delete(id);
      }
      throw err;
    });
  _msgPrefetchCache.set(id, { expiresAt: now + MSG_PREFETCH_TTL_MS, promise });
  return promise;
}

export async function fetchDialogMessages(
  dialogId: number,
  opts?: { beforeId?: number | null; limit?: number; q?: string; fast?: boolean },
): Promise<MessageItem[]> {
  if (
    opts?.fast &&
    opts?.beforeId == null &&
    !(opts?.q && opts.q.trim()) &&
    (opts?.limit == null || opts.limit === 50)
  ) {
    const hit = _msgPrefetchCache.get(Number(dialogId));
    if (hit && hit.expiresAt > Date.now()) {
      return hit.promise;
    }
  }
  const qs = new URLSearchParams();
  if (opts?.beforeId != null) qs.set("before_id", String(opts.beforeId));
  if (opts?.limit != null) qs.set("limit", String(opts.limit));
  if (opts?.q && opts.q.trim()) qs.set("q", opts.q.trim());
  if (opts?.fast) qs.set("fast", "1");
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const fetcher = () =>
    apiFetch<MessageItem[] | { messages?: MessageItem[] }>(
      `/api/dialogs/${dialogId}/messages${suffix}`,
    ).then((res) => (Array.isArray(res) ? res : Array.isArray(res?.messages) ? res.messages : []));
  if (
    opts?.fast &&
    opts?.beforeId == null &&
    !(opts?.q && opts.q.trim()) &&
    (opts?.limit == null || opts.limit === 50)
  ) {
    const promise = fetcher().catch((err) => {
      const cur = _msgPrefetchCache.get(Number(dialogId));
      if (cur && cur.promise === promise) _msgPrefetchCache.delete(Number(dialogId));
      throw err;
    });
    _msgPrefetchCache.set(Number(dialogId), {
      expiresAt: Date.now() + MSG_PREFETCH_TTL_MS,
      promise,
    });
    return promise;
  }
  return fetcher();
}

export async function sendDialogMessage(
  dialogId: number,
  text: string,
  replyToMsgId?: number | null,
  opts?: { schedule_date?: string | null },
): Promise<MessageItem> {
  return apiFetch<MessageItem>(`/api/dialogs/${dialogId}/messages`, {
    method: "POST",
    body: {
      text,
      ...(replyToMsgId != null ? { reply_to_msg_id: Number(replyToMsgId) } : {}),
      ...(opts?.schedule_date ? { schedule_date: opts.schedule_date } : {}),
    },
  });
}

export async function editDialogMessage(
  dialogId: number,
  msgId: number,
  text: string,
): Promise<MessageItem> {
  return apiFetch<MessageItem>(`/api/dialogs/${dialogId}/messages/${msgId}`, {
    method: "PATCH",
    body: { text },
  });
}

export async function sendDialogMedia(
  dialogId: number,
  payload: {
    media_type: string;
    filename: string;
    mime_type: string;
    data_base64: string;
    caption?: string;
    duration?: number;
    reply_to_msg_id?: number | null;
    schedule_date?: string | null;
  },
): Promise<MessageItem> {
  return apiFetch<MessageItem>(`/api/dialogs/${dialogId}/media`, {
    method: "POST",
    body: payload,
  });
}

export async function sendDialogMediaMultipart(
  dialogId: number,
  formData: FormData,
): Promise<MessageItem> {
  invalidateGetCaches(`/api/dialogs/${dialogId}/media`);
  const tryPost = async (url: string): Promise<Response> =>
    fetch(url, {
      method: "POST",
      body: formData,
      credentials: "same-origin",
    });

  let resp = await tryPost(`/api/dialogs/${dialogId}/media/upload`);
  if (resp.status === 404 || resp.status === 405) {
    resp = await tryPost(`/api/dialogs/${dialogId}/media`);
  }
  return parseApiResponse<MessageItem>(resp);
}

export async function toggleMessageReaction(
  dialogId: number,
  msgId: number,
  emoji: string,
): Promise<{ ok?: boolean; reactions?: MessageReaction[] }> {
  return apiFetch<{ ok?: boolean; reactions?: MessageReaction[] }>(
    `/api/dialogs/${dialogId}/messages/${msgId}/reactions`,
    {
      method: "POST",
      body: { emoji },
    },
  );
}

export async function forwardDialogMessage(
  dialogId: number,
  msgId: number,
  targetDialogId: number,
): Promise<MessageItem | { ok: boolean }> {
  return apiFetch<MessageItem | { ok: boolean }>(
    `/api/dialogs/${dialogId}/messages/${msgId}/forward`,
    {
      method: "POST",
      body: { target_dialog_id: targetDialogId },
    },
  );
}

export async function deleteDialogMessage(
  dialogId: number,
  msgId: number,
  revoke = true,
): Promise<{ ok?: boolean; deleted_at?: string; deleted_by?: string }> {
  return apiFetch<{ ok?: boolean; deleted_at?: string; deleted_by?: string }>(
    `/api/dialogs/${dialogId}/messages/${msgId}?revoke=${revoke ? 1 : 0}`,
    { method: "DELETE" },
  );
}

export async function pinDialogMessage(
  dialogId: number,
  msgId: number,
  unpin = false,
): Promise<{ ok?: boolean; is_pinned?: boolean }> {
  return apiFetch<{ ok?: boolean; is_pinned?: boolean }>(
    `/api/dialogs/${dialogId}/messages/${msgId}/pin`,
    {
      method: "POST",
      body: { unpin },
    },
  );
}

export async function transcribeDialogMessage(
  dialogId: number,
  msgId: number,
): Promise<{
  status?: string;
  transcript_text?: string | null;
  transcript_status?: string | null;
  text?: string | null;
  engine?: string | null;
}> {
  return apiFetch(`/api/dialogs/${dialogId}/messages/${msgId}/transcribe`, {
    method: "POST",
  });
}

export async function sendTypingAction(
  dialogId: number,
  action: "typing" | "record_audio" | "record_round" | "cancel" = "typing",
): Promise<void> {
  try {
    await apiFetch(`/api/dialogs/${dialogId}/typing`, {
      method: "POST",
      body: { action },
    });
  } catch {
    /* non-fatal typing indicator */
  }
}

export async function sendPresenceHeartbeat(
  dialogId: number,
  action = "viewing",
): Promise<PresenceItem[]> {
  try {
    const res = await apiFetch<PresenceItem[] | { users?: PresenceItem[]; presence?: PresenceItem[] }>(
      `/api/dialogs/${dialogId}/presence`,
      {
        method: "POST",
        body: { action },
      },
    );
    if (Array.isArray(res)) return res;
    if (Array.isArray(res?.users)) return res.users;
    if (Array.isArray(res?.presence)) return res.presence;
    return [];
  } catch {
    return [];
  }
}

export async function setDialogChatState(
  dialogId: number,
  patch: { pinned?: boolean; muted?: boolean | number; archived?: boolean },
): Promise<Record<string, unknown>> {
  try {
    return await apiFetch<Record<string, unknown>>(`/api/dialogs/${dialogId}/state`, {
      method: "POST",
      body: patch,
    });
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      return apiFetch<Record<string, unknown>>(`/api/dialogs/${dialogId}`, {
        method: "PATCH",
        body: patch,
      });
    }
    throw err;
  }
}

export async function markDialogReadApi(dialogId: number): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>(`/api/inbox/dialogs/${dialogId}/read?crm_only=1`, {
    method: "POST",
  });
}

export async function markDialogUnreadApi(dialogId: number): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>(`/api/inbox/dialogs/${dialogId}/unread?crm_only=1`, {
    method: "POST",
  });
}

export async function startDirectDialogApi(payload: {
  handle: string;
  account_id?: number | null;
  name?: string | null;
}): Promise<DialogItem> {
  return apiFetch<DialogItem>("/api/dialogs/start-direct", {
    method: "POST",
    body: payload,
  });
}

export async function switchDialogAccountApi(payload: {
  dialog_id?: number | null;
  lead_id?: number | null;
  peer_id?: number | null;
  username?: string | null;
  target_account_id: number;
  name?: string | null;
  phone?: string | null;
}): Promise<{ ok: boolean; dialog: DialogItem; messages?: MessageItem[]; created?: boolean }> {
  try {
    return await apiFetch<{ ok: boolean; dialog: DialogItem; messages?: MessageItem[]; created?: boolean }>(
      "/api/dialogs/switch-account",
      {
        method: "POST",
        body: {
          dialog_id: payload.dialog_id ?? null,
          lead_id: payload.lead_id ?? null,
          peer_id: payload.peer_id ?? null,
          username: payload.username ?? null,
          target_account_id: payload.target_account_id,
        },
      },
    );
  } catch (err) {
    if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
      const dlg = await apiFetch<DialogItem>("/api/dialogs/open-by-lead", {
        method: "POST",
        body: {
          lead_id: payload.lead_id ?? null,
          account_id: payload.target_account_id,
          telegram_user_id: payload.peer_id ?? null,
          username: payload.username ?? null,
          phone: payload.phone ?? null,
          name: payload.name || payload.username || "Контакт",
        },
      });
      const msgs = dlg?.id ? await fetchDialogMessages(dlg.id).catch(() => []) : [];
      return { ok: true, dialog: dlg, messages: msgs, created: false };
    }
    throw err;
  }
}

export async function openDialogByLeadApi(payload: {
  lead_id?: number | null;
  account_id: number;
  telegram_user_id?: number | null;
  username?: string | null;
  phone?: string | null;
  name?: string | null;
}): Promise<DialogItem> {
  return apiFetch<DialogItem>("/api/dialogs/open-by-lead", {
    method: "POST",
    body: payload,
  });
}

export async function fetchInternalNotes(dialogId: number): Promise<InternalNoteItem[]> {
  try {
    const res = await apiFetch<InternalNoteItem[] | { notes?: InternalNoteItem[] }>(
      `/api/dialogs/${dialogId}/notes`,
    );
    if (Array.isArray(res)) return res;
    return Array.isArray(res?.notes) ? res.notes : [];
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return [];
    throw err;
  }
}

export async function createInternalNote(
  dialogId: number,
  body: string,
  mentions?: string[],
): Promise<InternalNoteItem> {
  return apiFetch<InternalNoteItem>(`/api/dialogs/${dialogId}/notes`, {
    method: "POST",
    body: { body, ...(mentions?.length ? { mentions } : {}) },
  });
}

export async function runVideoMacro(
  leadId: number,
  dialogId?: number | null,
): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>(`/api/leads/${leadId}/macros/videos-sent`, {
    method: "POST",
    body: dialogId != null ? { dialog_id: dialogId } : {},
  });
}

export async function enrichLeadApi(leadId: number): Promise<LeadItem | Record<string, unknown>> {
  return apiFetch<LeadItem | Record<string, unknown>>(`/api/leads/${leadId}/enrich`, {
    method: "POST",
  });
}

export async function fetchNotifications(unreadOnly = false): Promise<NotificationItem[]> {
  try {
    const res = await apiFetch<NotificationItem[] | { notifications?: NotificationItem[]; items?: NotificationItem[] }>(
      `/api/notifications?unread_only=${unreadOnly ? 1 : 0}`,
    );
    if (Array.isArray(res)) return res;
    if (Array.isArray(res?.notifications)) return res.notifications;
    if (Array.isArray(res?.items)) return res.items;
    return [];
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) return [];
    throw err;
  }
}

export async function markNotificationsRead(id?: number): Promise<void> {
  await apiFetch("/api/notifications/read", {
    method: "POST",
    body: id != null ? { id } : {},
  });
}

export async function fetchCalendar(params?: {
  start_date?: string;
  end_date?: string;
  event_type?: string;
  lead_id?: number;
  include_completed?: boolean;
}): Promise<{ items: CalendarEventItem[]; [key: string]: unknown }> {
  const qs = new URLSearchParams();
  if (params?.start_date) qs.set("start_date", params.start_date);
  if (params?.end_date) qs.set("end_date", params.end_date);
  if (params?.event_type) qs.set("event_type", params.event_type);
  if (params?.lead_id != null) qs.set("lead_id", String(params.lead_id));
  if (params?.include_completed === false) qs.set("include_completed", "0");
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await apiFetch<{ items?: CalendarEventItem[] } | CalendarEventItem[]>(
    `/api/calendar${suffix}`,
  );
  if (Array.isArray(res)) return { items: res };
  return { ...res, items: Array.isArray(res?.items) ? res.items : [] };
}

export async function createCalendarEvent(payload: {
  title: string;
  start_at: string;
  end_at?: string | null;
  event_type?: string;
  all_day?: boolean;
  lead_id?: number | null;
  meet_link?: string | null;
  notes?: string | null;
  status?: string;
}): Promise<CalendarEventItem> {
  return apiFetch<CalendarEventItem>("/api/calendar/events", {
    method: "POST",
    body: payload,
  });
}

export async function rescheduleCalendarItem(payload: {
  uid?: string;
  item_kind?: string;
  item_id?: number;
  new_start_at: string;
  new_end_at?: string | null;
}): Promise<Record<string, unknown>> {
  return apiFetch<Record<string, unknown>>("/api/calendar/reschedule", {
    method: "POST",
    body: payload,
  });
}

export async function fetchFocusToday(): Promise<TodayFocusData> {
  try {
    return await apiFetch<TodayFocusData>("/api/focus/today");
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      return { calls: [], silent_24h: [], waiting_videos: [] };
    }
    throw err;
  }
}

export async function fetchFoldersApi(accountId?: number): Promise<FolderItem[]> {
  const path = accountId != null ? `/api/accounts/${accountId}/folders` : "/api/folders";
  return cachedGet(`folders:${path}`, async () => {
    try {
      const res = await apiFetch<FolderItem[] | { folders?: FolderItem[] }>(path);
      if (Array.isArray(res)) return res;
      return Array.isArray(res?.folders) ? res.folders : [];
    } catch {
      return [];
    }
  });
}

export async function fetchClientProfile(
  dialogId: number | null,
  leadId: number | null,
): Promise<ClientProfileData> {
  if (dialogId != null) {
    return apiFetch<ClientProfileData>(`/api/dialogs/${dialogId}/profile`);
  }
  return apiFetch<ClientProfileData>(`/api/leads/${leadId}/profile`);
}

export async function fetchLeadCard(leadId: number): Promise<LeadItem> {
  return apiFetch<LeadItem>(`/api/leads/${leadId}/card`);
}

export async function patchLeadApi(leadId: number, patch: Record<string, unknown>): Promise<LeadItem> {
  return apiFetch<LeadItem>(`/api/leads/${leadId}`, {
    method: "PATCH",
    body: patch,
  });
}

export async function createLeadApi(payload: Record<string, unknown>): Promise<LeadItem> {
  return apiFetch<LeadItem>("/api/leads", {
    method: "POST",
    body: payload,
  });
}

export async function addLeadNoteApi(leadId: number, body: string): Promise<void> {
  await apiFetch(`/api/leads/${leadId}/notes`, {
    method: "POST",
    body: { body },
  });
}

export async function fetchSnippetsApi(): Promise<SnippetItem[]> {
  return cachedGet("snippets", async () => {
    const res = await apiFetch<SnippetItem[]>("/api/snippets");
    return Array.isArray(res) ? res : [];
  });
}

export async function createSnippetApi(payload: {
  shortcut: string;
  title: string;
  body: string;
}): Promise<SnippetItem> {
  return apiFetch<SnippetItem>("/api/snippets", {
    method: "POST",
    body: payload,
  });
}

export async function deleteSnippetApi(snippetId: number): Promise<void> {
  await apiFetch(`/api/snippets/${snippetId}`, { method: "DELETE" });
}

export async function fetchAccountsApi(): Promise<AccountItem[]> {
  return cachedGet("accounts", async () => {
    const res = await apiFetch<AccountItem[]>("/api/accounts");
    return Array.isArray(res) ? res : [];
  });
}

export async function fetchLeadsApi(): Promise<LeadItem[]> {
  return cachedGet("leads:compact", async () => {
    const res = await apiFetch<LeadItem[]>("/api/leads?compact=1");
    return Array.isArray(res) ? res : [];
  });
}

export async function fetchLeadsBootApi(perStage = 40): Promise<LeadsBootResponse> {
  const safePerStage = Math.max(1, Math.min(500, Math.round(Number(perStage) || 40)));
  return cachedGet(`leads:boot:${safePerStage}`, async () => {
    const res = await apiFetch<LeadsBootResponse | LeadItem[]>(
      `/api/leads?compact=1&per_stage=${safePerStage}`,
    );
    if (Array.isArray(res)) {
      return {
        items: res,
        total: res.length,
        truncated: false,
        per_stage: safePerStage,
        stage_counts: {},
        stage_sums: {},
        totals: {
          total_leads: res.length,
          pipeline_value: 0,
          won_value: 0,
          lost_value: 0,
          total_pool_money: 0,
          active_leads_count: res.length,
          won_leads_count: 0,
        },
        chip_counts: { all: res.length, waiting_videos: 0, videos_silent_24h: 0, calls: 0, whales: 0 },
      };
    }
    return {
      ...res,
      items: Array.isArray(res?.items) ? res.items : [],
    };
  });
}

export async function fetchStagesApi(force = false): Promise<StageItem[]> {
  if (force) {
    _getCache.delete("stages");
  }
  return cachedGet("stages", async () => {
    if (!force) {
      const pending = window.__CRM_BRIDGE__?.getStagesPromise?.();
      if (pending) {
        const bridged = await pending.catch(() => null);
        if (Array.isArray(bridged) && bridged.length > 0) {
          return bridged;
        }
      }
      const boot = window.__CRM_BRIDGE__?.getBootData?.();
      if (boot?.stagesLoaded && Array.isArray(boot.stages) && boot.stages.length > 0) {
        return boot.stages;
      }
    }
    const res = await apiFetch<StageItem[]>("/api/pipeline/stages");
    return Array.isArray(res) ? res : [];
  });
}

export async function fetchInboxCountsApi(): Promise<{
  workspace_total_dialogs?: number | null;
  total_dialogs?: number | null;
} | null> {
  return cachedGet("inbox:counts:crm_only", async () => {
    try {
      return await apiFetch<{
        workspace_total_dialogs?: number | null;
        total_dialogs?: number | null;
      }>("/api/inbox/counts?account_id=0&crm_only=1");
    } catch {
      return null;
    }
  });
}

export async function fetchAiReplyDraft(
  dialogId: number,
  mode: AiDraftMode,
): Promise<AiReplyDraftResponse> {
  return apiFetch<AiReplyDraftResponse>(`/api/dialogs/${dialogId}/ai-draft`, {
    method: "POST",
    body: { mode },
  });
}

export async function sendAndSnoozeMessage(
  dialogId: number,
  text: string,
  snoozeHours: number,
): Promise<SendAndSnoozeResponse> {
  return apiFetch<SendAndSnoozeResponse>(`/api/dialogs/${dialogId}/send-snooze`, {
    method: "POST",
    body: {
      text,
      snooze_hours: snoozeHours,
      snooze_cancel_on_reply: true,
    },
  });
}

export async function fetchAccountHealthMatrix(): Promise<AccountHealthMatrixResponse> {
  return apiFetch<AccountHealthMatrixResponse>("/api/accounts/health-matrix");
}

export async function triggerAccountFailover(
  accountId: number,
): Promise<AccountFailoverResponse> {
  return apiFetch<AccountFailoverResponse>(`/api/accounts/${accountId}/failover`, {
    method: "POST",
  });
}

export async function fetchAbRp100Analytics(): Promise<AbRp100AnalyticsResponse> {
  return apiFetch<AbRp100AnalyticsResponse>("/api/analytics/ab-rp100");
}

export interface LeadgenDailyProviderSpend {
  provider: string;
  calls: number;
  hits: number;
  cost_usd: number;
}

export interface LeadgenDailyEndpointSpend {
  provider: string;
  endpoint: string;
  calls: number;
  hits: number;
  cost_usd: number;
  cost_per_call_usd: number;
  share_pct: number;
}

export interface LeadgenDailySeriesPoint {
  date: string;
  label: string;
  spend_usd: number;
  spend_treg_usd?: number;
  spend_monid_usd?: number;
  search_calls?: number;
  search_hits?: number;
  leads_found: number;
  leads_tg_ready: number;
  cpl_usd?: number | null;
  replies_received: number;
}

export interface LeadgenLastActiveDay {
  date: string;
  label: string;
  spend_usd: number;
  search_calls: number;
  leads_found: number;
  leads_tg_ready: number;
}

export interface LeadgenDailyAnalyticsPayload {
  period: string;
  today: string;
  spend_today_usd: number;
  spend_period_usd: number;
  daily_cap_usd: number;
  active_spend_days_period?: number;
  avg_spend_per_active_day_usd?: number;
  avg_spend_per_day_usd?: number;
  by_provider_today: LeadgenDailyProviderSpend[];
  by_provider_period: LeadgenDailyProviderSpend[];
  by_endpoint_today?: LeadgenDailyEndpointSpend[];
  by_endpoint_period?: LeadgenDailyEndpointSpend[];
  search_calls_today?: number;
  search_hits_today?: number;
  search_calls_period?: number;
  search_hits_period?: number;
  balances: {
    treg_usd: number | null;
    monid_usd: number | null;
    paid_allowed: boolean | null;
    stop_reason: string | null;
    updated_at: string | null;
  };
  leads_today: number;
  leads_today_tg_ready: number;
  leads_period: number;
  leads_period_tg_ready: number;
  active_lead_days_period?: number;
  avg_leads_per_active_day?: number;
  last_active_day?: LeadgenLastActiveDay | null;
  total_leads_crm: number;
  cpl_today_usd: number | null;
  cpl_period_usd: number | null;
  replies_today: number;
  replies_period: number;
  unread_waiting_count: number;
  all_waiting_count: number;
  daily_series: LeadgenDailySeriesPoint[];
}

export interface EnrichmentBudgetSnapshot {
  spent_usd?: number;
  daily_cap_usd?: number;
  treg_balance_usd?: number | null;
  monid_balance_usd?: number | null;
  paid_allowed?: boolean;
  low_balance_warning?: boolean;
  stop_reason?: string;
}

export async function fetchLeadgenDailyAnalytics(
  period: string,
): Promise<LeadgenDailyAnalyticsPayload> {
  return apiFetch<LeadgenDailyAnalyticsPayload>(
    `/api/analytics/leadgen-daily?period=${encodeURIComponent(period)}`,
  );
}

export async function fetchEnrichmentBudgetSnapshot(
  refresh = false,
): Promise<EnrichmentBudgetSnapshot> {
  return apiFetch<EnrichmentBudgetSnapshot>(
    refresh ? "/api/leadgen/enrichment-budget?refresh=1" : "/api/leadgen/enrichment-budget",
  );
}
