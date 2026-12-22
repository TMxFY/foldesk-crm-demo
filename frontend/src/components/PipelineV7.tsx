import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, CheckCheck, Plus, Search, X } from "lucide-react";
import {
  addLeadNoteApi,
  apiFetch,
  createLeadApi,
  fetchClientProfile,
  fetchInboxCountsApi,
  fetchLeadsApi,
  fetchLeadsBootApi,
  fetchStagesApi,
  invalidateLeadsCache,
  invalidateStagesCache,
  patchLeadApi,
} from "../api";
import type { ClientProfileData, LeadItem, LeadsBootMeta, StageItem } from "../types";
import {
  formatAccountUsername,
  formatMoney,
  formatShortTime,
  getInitials,
  isLeadStatusClosed,
  safeHref,
} from "../utils/format";

type PipeLead = LeadItem & {
  avatar_url?: string | null;
  last_message_preview?: string | null;
  last_message_at?: string | null;
  segment?: string | null;
  is_waiting_our_answer?: boolean;
  read_status?: "replied" | "read" | "unread" | "not_sent";
  last_message_is_read?: boolean | null;
  read_at?: string | null;
  read_outbox_max_id?: number;
  last_from_peer?: number | null;
  created_at?: string | null;
  updated_at?: string | null;
};

type InboxMapEntry = {
  dialogId: number;
  avatarUrl?: string;
  lastMessageIsRead?: boolean;
  lastFromPeer?: number;
  accountUsername?: string | null;
  accountName?: string | null;
};

type PipeMode = "kanban" | "table";
type PipeFilter = "all" | "waiting_videos" | "videos_silent_24h" | "calls";

const PRIMARY_STAGE_KEYS = ["new", "talking", "call_scheduled", "waiting", "won"] as const;

const STAGE_META_FALLBACK: Record<string, { label: string; color: string }> = {
  new: { label: "Лид", color: "#8E8E93" },
  talking: { label: "Разговор", color: "#38BDF8" },
  call_scheduled: { label: "Созвон назначен", color: "#1E7CF5" },
  waiting: { label: "Ждём", color: "#E5B842" },
  on_hold: { label: "На паузе", color: "#636366" },
  won: { label: "Выигран", color: "#30D158" },
  lost: { label: "Проигран", color: "#FF453A" },
  unqualified: { label: "Неквал", color: "#FB923C" },
};

const VIDEO_STATUS_OPTIONS = [
  { key: "none", label: "Не задано" },
  { key: "waiting_videos", label: "Ждёт видосы" },
  { key: "videos_sent", label: "Видосы отпр." },
  { key: "videos_silent_24h", label: "Тишина >24ч" },
];

const AVATAR_PALETTE = [
  "#2D323E",
  "#2A3342",
  "#2B3835",
  "#342E42",
  "#3A312C",
  "#263646",
];

function avatarColorFor(lead: PipeLead): string {
  const idNum = Number(lead.id) || 0;
  return AVATAR_PALETTE[Math.abs(idNum) % AVATAR_PALETTE.length];
}

function LeadAvatar({
  src,
  name,
  fallbackColor,
  className = "avatar-xs",
}: {
  src?: string;
  name: string;
  fallbackColor: string;
  className?: string;
}) {
  const [broken, setBroken] = useState(false);

  useEffect(() => {
    setBroken(false);
  }, [src]);

  const showImg = Boolean(src) && !broken;
  return (
    <div
      className={className}
      aria-hidden="true"
      style={showImg ? undefined : { background: fallbackColor }}
    >
      {showImg ? (
        <img
          src={src}
          alt=""
          role="presentation"
          loading="lazy"
          decoding="async"
          onError={() => setBroken(true)}
        />
      ) : (
        getInitials(name)
      )}
    </div>
  );
}

function parseLeadAmount(lead: PipeLead): number {
  const raw = lead.amount ?? lead.monthly_value ?? 0;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : 0;
}

function normalizeHandle(raw: string | null | undefined): string {
  const clean = String(raw || "").trim().replace(/^@+/, "");
  return clean ? `@${clean}` : "";
}

const STAGE_SORT_PRIORITY: Record<string, number> = {
  call_scheduled: 0,
  talking: 1,
  waiting: 2,
  new: 3,
  won: 4,
  on_hold: 5,
  lost: 6,
  unqualified: 7,
};

function cleanLeadPreviewText(raw: string): string {
  return raw
    .replace(/^Cold outreach\s*[—–-]\s*/i, "")
    .replace(/^(?:\[[a-z0-9_ -]+\]\s*)+/i, "")
    .trim();
}

function getLeadPreview(lead: PipeLead): string {
  const candidates = [
    lead.last_message_preview,
    lead.note,
    lead.next_step,
    lead.who_is_summary,
    lead.who_is,
    lead.description,
  ];
  for (const c of candidates) {
    const cleaned = cleanLeadPreviewText(String(c || "").trim());
    if (cleaned) return cleaned;
  }
  return "Нет последних сообщений";
}

function renderVideoChip(videoStatus: string | null | undefined) {
  if (videoStatus === "waiting_videos") {
    return <span className="status-chip-sm warn">Ждёт видосы</span>;
  }
  if (videoStatus === "videos_silent_24h") {
    return <span className="status-chip-sm danger">Тишина &gt;24ч</span>;
  }
  if (videoStatus === "videos_sent") {
    return <span className="status-chip-sm ok">Видосы отпр.</span>;
  }
  return null;
}

function renderLeadReadChip(
  lead: PipeLead,
  inboxInfo?: { lastMessageIsRead?: boolean; lastFromPeer?: number },
  showTime?: boolean,
) {
  if (lead.read_status === "replied") {
    return (
      <span className="read-pill-sm is-replied" title="Лид ответил">
        <CheckCheck size={11} strokeWidth={2.3} aria-hidden="true" /> Ответил
      </span>
    );
  }
  if (
    lead.read_status === "read" ||
    lead.last_message_is_read === true ||
    (inboxInfo?.lastFromPeer === 0 && inboxInfo?.lastMessageIsRead === true)
  ) {
    const timeLabel = showTime && lead.read_at ? formatShortTime(lead.read_at) : "";
    return (
      <span
        className="read-pill-sm is-read"
        title={lead.read_at ? `Прочитал: ${lead.read_at}` : "Лид прочитал сообщение"}
      >
        <CheckCheck size={11} strokeWidth={2.3} aria-hidden="true" /> Прочитал
        {timeLabel ? ` · ${timeLabel}` : ""}
      </span>
    );
  }
  if (
    lead.read_status === "unread" ||
    lead.last_message_is_read === false ||
    (inboxInfo?.lastFromPeer === 0 && inboxInfo?.lastMessageIsRead === false)
  ) {
    return (
      <span className="read-pill-sm is-unread" title="Отправлено, лид ещё не прочитал">
        <Check size={11} strokeWidth={2.2} aria-hidden="true" /> Не прочитал
      </span>
    );
  }
  return null;
}

function resolveLeadAccount(
  lead: PipeLead,
  inboxInfo?: InboxMapEntry,
  drawerOutreach?: {
    sent_account_username?: string | null;
    sent_account_name?: string | null;
    assigned_account_username?: string | null;
    assigned_account_name?: string | null;
  } | null,
  drawerProfile?: ClientProfileData | null,
): { handle: string; name: string; title: string } {
  const firstDlg = Array.isArray(drawerProfile?.dialogs) ? drawerProfile.dialogs[0] : null;
  const dlgAccU = firstDlg && typeof firstDlg.account_username === "string" ? firstDlg.account_username : null;
  const dlgAccName = firstDlg && typeof firstDlg.account_name === "string" ? firstDlg.account_name : null;

  const rawU =
    drawerOutreach?.sent_account_username ||
    lead.sent_account_username ||
    lead.account_username ||
    inboxInfo?.accountUsername ||
    drawerOutreach?.assigned_account_username ||
    dlgAccU ||
    "";
  const rawName = String(
    drawerOutreach?.sent_account_name ||
      lead.account_name ||
      inboxInfo?.accountName ||
      drawerOutreach?.assigned_account_name ||
      dlgAccName ||
      "",
  ).trim();
  const handle = formatAccountUsername(rawU, rawName, lead.account_phone);
  const title = rawName && handle && rawName !== handle ? `${rawName} (${handle})` : handle;
  return { handle, name: rawName, title };
}

function normalizeWebsiteHref(raw: string | null | undefined): string | undefined {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return undefined;
  const withProto = /^https?:\/\//i.test(trimmed) || trimmed.startsWith("/") ? trimmed : `https://${trimmed}`;
  return safeHref(withProto);
}

function normalizeSocialHref(raw: string | null | undefined, kind: "tg" | "ig"): string | undefined {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return undefined;
  if (/^https?:\/\//i.test(trimmed) || /^tg:/i.test(trimmed)) {
    return safeHref(trimmed);
  }
  const handle = trimmed.replace(/^@+/, "").replace(/^\/+/, "");
  if (!handle) return undefined;
  if (kind === "tg") return safeHref(`https://t.me/${encodeURIComponent(handle)}`);
  return safeHref(`https://instagram.com/${encodeURIComponent(handle)}`);
}

export function PipelineV7() {
  const [leads, setLeads] = useState<PipeLead[]>([]);
  const [bootMeta, setBootMeta] = useState<LeadsBootMeta | null>(null);
  const [stages, setStages] = useState<StageItem[]>([]);
  const [inboxMap, setInboxMap] = useState<Record<number, InboxMapEntry>>({});
  const [loading, setLoading] = useState<boolean>(true);
  const [mode, setMode] = useState<PipeMode>("kanban");
  const [filter, setFilter] = useState<PipeFilter>("all");
  const [query, setQuery] = useState<string>("");
  const [tableLimit, setTableLimit] = useState<number>(50);
  const [colLimits, setColLimits] = useState<Record<string, number>>({});
  const KANBAN_COL_PAGE_SIZE = 40;
  const [dragLeadId, setDragLeadId] = useState<number | null>(null);
  const [dragOverStage, setDragOverStage] = useState<string | null>(null);

  // 460px Apple Lead Drawer state
  const [drawerLeadId, setDrawerLeadId] = useState<number | null>(null);
  const [drawerProfile, setDrawerProfile] = useState<ClientProfileData | null>(null);
  const [drawerLoading, setDrawerLoading] = useState<boolean>(false);
  const [budgetDraft, setBudgetDraft] = useState<string>("");
  const [whoIsDraft, setWhoIsDraft] = useState<string>("");
  const [noteDraft, setNoteDraft] = useState<string>("");
  const [savingNote, setSavingNote] = useState<boolean>(false);

  // New deal modal state
  const [newOpen, setNewOpen] = useState<boolean>(false);
  const [newName, setNewName] = useState<string>("");
  const [newHandle, setNewHandle] = useState<string>("");
  const [newCompany, setNewCompany] = useState<string>("");
  const [newAmount, setNewAmount] = useState<string>("4500");
  const [newNote, setNewNote] = useState<string>("");
  const [creating, setCreating] = useState<boolean>(false);

  const profileReqSeq = useRef(0);
  const whoIsDirtyRef = useRef<boolean>(false);
  const fullLoadedRef = useRef<boolean>(false);
  const fullWantedRef = useRef<boolean>(false);
  const leadsReqSeqRef = useRef<number>(0);
  const loadingFullRef = useRef<Promise<void> | null>(null);

  const showToast = useCallback((msg: string, kind: "ok" | "error" = "ok") => {
    window.__CRM_BRIDGE__?.showToast?.(msg, kind);
  }, []);

  const buildInboxMapFromLeads = useCallback((leadRows: PipeLead[]): Record<number, InboxMapEntry> => {
    const nextMap: Record<number, InboxMapEntry> = {};
    for (const lead of leadRows) {
      const lid = Number(lead?.id);
      const did = Number(lead?.dialog_id);
      if (lid > 0 && did > 0 && !nextMap[lid]) {
        nextMap[lid] = {
          dialogId: did,
          avatarUrl: typeof lead.avatar_url === "string" ? lead.avatar_url : undefined,
          lastMessageIsRead:
            typeof lead.last_message_is_read === "boolean"
              ? lead.last_message_is_read
              : undefined,
          lastFromPeer:
            lead.last_from_peer != null && Number.isFinite(Number(lead.last_from_peer))
              ? Number(lead.last_from_peer)
              : undefined,
          accountUsername:
            typeof (lead.sent_account_username || lead.account_username) === "string"
              ? lead.sent_account_username || lead.account_username
              : null,
          accountName: typeof lead.account_name === "string" ? lead.account_name : null,
        };
      }
    }
    return nextMap;
  }, []);

  const applyLeadListState = useCallback(
    (nextLeads: PipeLead[], meta: LeadsBootMeta | null) => {
      const isTruncated = Boolean(meta?.truncated);
      setLeads(nextLeads);
      setBootMeta(isTruncated ? meta : null);
      fullLoadedRef.current = !isTruncated;
      window.__CRM_BRIDGE__?.setWorkspaceLeads?.(nextLeads, isTruncated ? meta : null);
      setInboxMap(buildInboxMapFromLeads(nextLeads));
    },
    [buildInboxMapFromLeads],
  );

  const loadData = useCallback(async (opts?: { forceStages?: boolean }) => {
    const mySeq = ++leadsReqSeqRef.current;
    try {
      const wantFull =
        fullLoadedRef.current || fullWantedRef.current || Boolean(loadingFullRef.current);
      const leadsPromise = wantFull
        ? fetchLeadsApi().then((items) => ({
            items: Array.isArray(items) ? items : [],
            meta: null as LeadsBootMeta | null,
          }))
        : fetchLeadsBootApi(KANBAN_COL_PAGE_SIZE).then((res) => ({
            items: Array.isArray(res?.items) ? res.items : [],
            meta: res as LeadsBootMeta,
          }));
      const [leadsBundle, stagesRes, countsRes] = await Promise.all([
        leadsPromise,
        fetchStagesApi(Boolean(opts?.forceStages)).catch(() => []),
        fetchInboxCountsApi(),
      ]);
      const nextLeads = leadsBundle.items as PipeLead[];
      if (mySeq >= leadsReqSeqRef.current) {
        applyLeadListState(nextLeads, leadsBundle.meta);
      }
      if (Array.isArray(stagesRes) && stagesRes.length) {
        setStages(stagesRes);
      }
      const totalDialogs =
        countsRes?.workspace_total_dialogs != null
          ? Number(countsRes.workspace_total_dialogs)
          : countsRes?.total_dialogs != null
            ? Number(countsRes.total_dialogs)
            : null;
      if (totalDialogs != null && Number.isFinite(totalDialogs)) {
        window.__CRM_BRIDGE__?.setWorkspaceDialogsTotal?.(totalDialogs);
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Не удалось загрузить воронку", "error");
    } finally {
      setLoading(false);
    }
  }, [applyLeadListState, showToast]);

  const ensureFullLeadsLoaded = useCallback(async () => {
    fullWantedRef.current = true;
    if (fullLoadedRef.current) return;
    if (loadingFullRef.current) {
      await loadingFullRef.current;
      return;
    }
    const mySeq = ++leadsReqSeqRef.current;
    let run!: Promise<void>;
    run = (async () => {
      try {
        const fullRes = await fetchLeadsApi();
        const nextLeads = Array.isArray(fullRes) ? (fullRes as PipeLead[]) : [];
        if (mySeq >= leadsReqSeqRef.current) {
          applyLeadListState(nextLeads, null);
        }
      } catch (err) {
        showToast(
          err instanceof Error ? err.message : "Не удалось загрузить полный список сделок",
          "error",
        );
      } finally {
        if (loadingFullRef.current === run) {
          loadingFullRef.current = null;
        }
      }
    })();
    loadingFullRef.current = run;
    await run;
  }, [applyLeadListState, showToast]);

  useEffect(() => {
    if (!fullLoadedRef.current && (query.trim() !== "" || filter !== "all" || mode === "table")) {
      void ensureFullLeadsLoaded();
    }
  }, [query, filter, mode, ensureFullLeadsLoaded]);

  useEffect(() => {
    void loadData();
    const onLeadsUpdated = () => {
      invalidateLeadsCache();
      void loadData();
    };
    const onSheetChanged = (ev: Event) => {
      const detail = (ev as CustomEvent<{ sheet?: string }>).detail;
      if (detail?.sheet === "leads" || detail?.sheet === "s07" || detail?.sheet === "pipeline") {
        void loadData();
      }
    };
    window.addEventListener("softugc:leads-updated", onLeadsUpdated);
    window.addEventListener("softugc:sheet-changed", onSheetChanged);
    return () => {
      window.removeEventListener("softugc:leads-updated", onLeadsUpdated);
      window.removeEventListener("softugc:sheet-changed", onSheetChanged);
    };
  }, [loadData]);

  // Build ordered columns matching v3-c1-pipeline-dark.png (5 primary + any custom stages)
  const columns = useMemo(() => {
    const byKey = new Map<string, StageItem>();
    for (const s of stages) {
      if (s?.key) byKey.set(s.key, s);
    }
    const result: Array<{ key: string; label: string; color: string }> = [];
    const seen = new Set<string>();
    for (const k of PRIMARY_STAGE_KEYS) {
      const st = byKey.get(k);
      const fb = STAGE_META_FALLBACK[k];
      result.push({
        key: k,
        label: st?.label || fb.label,
        color: st?.color || fb.color,
      });
      seen.add(k);
    }
    for (const st of stages) {
      if (!st?.key || seen.has(st.key)) continue;
      if (st.key === "on_hold" || st.key === "lost" || st.key === "unqualified") {
        const srvCount = bootMeta?.truncated ? Number(bootMeta.stage_counts?.[st.key] ?? 0) : 0;
        const hasCards = srvCount > 0 || leads.some((l) => l.status === st.key);
        if (!hasCards) continue;
      }
      const fb = STAGE_META_FALLBACK[st.key];
      result.push({
        key: st.key,
        label: st.label || fb?.label || st.key,
        color: st.color || fb?.color || "#8E8E93",
      });
      seen.add(st.key);
    }
    return result;
  }, [stages, leads, bootMeta]);

  const allStageOptions = useMemo(() => {
    const out: Array<{ key: string; label: string; color: string }> = [];
    const seen = new Set<string>();
    for (const col of columns) {
      out.push(col);
      seen.add(col.key);
    }
    for (const [k, meta] of Object.entries(STAGE_META_FALLBACK)) {
      if (!seen.has(k)) {
        out.push({ key: k, label: meta.label, color: meta.color });
        seen.add(k);
      }
    }
    return out;
  }, [columns]);

  const filteredLeads = useMemo(() => {
    const q = query.trim().toLowerCase();
    return leads.filter((l) => {
      if (filter === "waiting_videos") {
        if (isLeadStatusClosed(l.status, l.airtable_status)) return false;
        if (l.video_status !== "waiting_videos") return false;
      }
      if (filter === "videos_silent_24h") {
        if (isLeadStatusClosed(l.status, l.airtable_status)) return false;
        if (l.video_status !== "videos_silent_24h") return false;
      }
      if (filter === "calls") {
        if (isLeadStatusClosed(l.status, l.airtable_status)) return false;
        if (
          l.status !== "call_scheduled" &&
          !String(l.call_at || "").trim() &&
          !String(l.airtable_status || "").toLowerCase().includes("call")
        ) {
          return false;
        }
      }
      if (!q) return true;
      const inboxInfo = inboxMap[Number(l.id)];
      const rawAccU = l.sent_account_username || l.account_username || inboxInfo?.accountUsername;
      const cleanAccU = rawAccU ? String(rawAccU).replace(/^@+/, "") : "";
      const hay = [
        l.name,
        l.company,
        l.username,
        l.phone,
        l.niche,
        l.lead_source,
        l.account_name,
        inboxInfo?.accountName,
        cleanAccU,
        cleanAccU ? `@${cleanAccU}` : null,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [leads, filter, query, inboxMap]);

  const totalPoolMoney = useMemo(
    () =>
      leads
        .filter(
          (l) =>
            !isLeadStatusClosed(l.status, l.airtable_status) ||
            String(l.status || "").toLowerCase() === "won" ||
            String(l.airtable_status || "").trim().toLowerCase() === "signed",
        )
        .reduce((s, l) => s + parseLeadAmount(l), 0),
    [leads],
  );
  const activeDealsCount = useMemo(
    () => leads.filter((l) => !isLeadStatusClosed(l.status, l.airtable_status)).length,
    [leads],
  );

  useEffect(() => {
    setTableLimit(50);
  }, [filter, query, mode]);

  const sortedTableLeads = useMemo(() => {
    return [...filteredLeads].sort((a, b) => {
      const pa = STAGE_SORT_PRIORITY[a.status || "new"] ?? 3;
      const pb = STAGE_SORT_PRIORITY[b.status || "new"] ?? 3;
      if (pa !== pb) return pa - pb;
      const aa = parseLeadAmount(a);
      const ab = parseLeadAmount(b);
      if (aa !== ab) return ab - aa;
      const ta = String(a.last_message_at || a.updated_at || a.created_at || "");
      const tb = String(b.last_message_at || b.updated_at || b.created_at || "");
      return tb.localeCompare(ta);
    });
  }, [filteredLeads]);

  const visibleTableLeads = useMemo(
    () => sortedTableLeads.slice(0, tableLimit),
    [sortedTableLeads, tableLimit],
  );

  const showTableAccountCol = useMemo(
    () =>
      visibleTableLeads.some(
        (lead) => Boolean(resolveLeadAccount(lead, inboxMap[Number(lead.id)]).handle),
      ),
    [visibleTableLeads, inboxMap],
  );

  const showTableVideoCol = useMemo(
    () =>
      visibleTableLeads.some(
        (lead) => Boolean(lead.video_status && lead.video_status !== "none"),
      ),
    [visibleTableLeads],
  );

  const counts = useMemo(
    () => ({
      all: leads.length,
      waiting_videos: leads.filter(
        (l) => l.video_status === "waiting_videos" && !isLeadStatusClosed(l.status, l.airtable_status),
      ).length,
      videos_silent_24h: leads.filter(
        (l) => l.video_status === "videos_silent_24h" && !isLeadStatusClosed(l.status, l.airtable_status),
      ).length,
      calls: leads.filter(
        (l) =>
          !isLeadStatusClosed(l.status, l.airtable_status) &&
          (l.status === "call_scheduled" ||
            Boolean(String(l.call_at || "").trim()) ||
            String(l.airtable_status || "").toLowerCase().includes("call")),
      ).length,
    }),
    [leads],
  );

  const drawerLead = useMemo(
    () => leads.find((l) => Number(l.id) === Number(drawerLeadId)) || null,
    [leads, drawerLeadId],
  );

  const openDrawer = useCallback(async (lead: PipeLead) => {
    const lid = Number(lead.id);
    setDrawerLeadId(lid);
    whoIsDirtyRef.current = false;
    setBudgetDraft(String(parseLeadAmount(lead)));
    setWhoIsDraft(String(lead.who_is_summary || lead.who_is || lead.role || ""));
    setNoteDraft("");
    setDrawerProfile(null);
    setDrawerLoading(true);
    const seq = ++profileReqSeq.current;
    try {
      const prof = await fetchClientProfile(lead.dialog_id ?? null, lid);
      if (seq === profileReqSeq.current) {
        setDrawerProfile(prof);
        if (prof?.lead && !whoIsDirtyRef.current) {
          setWhoIsDraft(String(prof.lead?.who_is_summary || prof.lead?.who_is || prof.lead?.role || ""));
        }
      }
    } catch {
      /* fallback to lead row fields */
    } finally {
      if (seq === profileReqSeq.current) {
        setDrawerLoading(false);
      }
    }
  }, []);

  const closeDrawer = useCallback(() => {
    setDrawerLeadId(null);
    setDrawerProfile(null);
  }, []);

  useEffect(() => {
    if (drawerLeadId == null) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") closeDrawer();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawerLeadId, closeDrawer]);

  const handlePatchLead = useCallback(
    async (leadId: number, patch: Record<string, unknown>, toastMsg?: string) => {
      setLeads((prev) =>
        prev.map((item) => (Number(item.id) === Number(leadId) ? { ...item, ...patch } : item)),
      );
      setDrawerProfile((prev) =>
        prev?.lead && Number(prev.lead.id) === Number(leadId)
          ? { ...prev, lead: { ...prev.lead, ...patch } }
          : prev,
      );
      try {
        const updated = await patchLeadApi(leadId, patch);
        setLeads((prev) =>
          prev.map((item) =>
            Number(item.id) === Number(leadId) ? { ...item, ...(updated as PipeLead) } : item,
          ),
        );
        setDrawerProfile((prev) =>
          prev?.lead && Number(prev.lead.id) === Number(leadId)
            ? { ...prev, lead: { ...prev.lead, ...(updated as PipeLead) } }
            : prev,
        );
        window.__CRM_BRIDGE__?.onLeadUpdated?.(updated);
        if (!window.__CRM_BRIDGE__?.onLeadUpdated && !fullLoadedRef.current) {
          invalidateLeadsCache();
          void loadData();
        }
        if (toastMsg) showToast(toastMsg, "ok");
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Ошибка сохранения сделки", "error");
        void loadData();
      }
    },
    [loadData, showToast],
  );

  const handleAddStage = useCallback(async () => {
    const raw = window.prompt("Название новой стадии воронки:");
    const label = String(raw || "").trim();
    if (!label) return;
    try {
      await apiFetch("/api/pipeline/stages", {
        method: "POST",
        body: { label },
      });
      invalidateStagesCache();
      const bridged = window.__CRM_BRIDGE__?.invalidateStages
        ? await window.__CRM_BRIDGE__.invalidateStages()
        : null;
      if (Array.isArray(bridged) && bridged.length > 0) {
        setStages(bridged);
        await loadData();
      } else {
        await loadData({ forceStages: true });
      }
      showToast(`Стадия «${label}» добавлена`, "ok");
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Не удалось добавить стадию", "error");
    }
  }, [loadData, showToast]);

  const handleRenameStage = useCallback(
    async (stageKey: string, currentLabel: string) => {
      const raw = window.prompt("Новое название стадии:", currentLabel);
      const label = String(raw || "").trim();
      if (!label || label === currentLabel) return;
      try {
        await apiFetch(`/api/pipeline/stages/${encodeURIComponent(stageKey)}`, {
          method: "PATCH",
          body: { label },
        });
        invalidateStagesCache();
        const bridged = window.__CRM_BRIDGE__?.invalidateStages
          ? await window.__CRM_BRIDGE__.invalidateStages()
          : null;
        if (Array.isArray(bridged) && bridged.length > 0) {
          setStages(bridged);
          await loadData();
        } else {
          await loadData({ forceStages: true });
        }
        showToast(`Стадия переименована в «${label}»`, "ok");
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось переименовать стадию", "error");
      }
    },
    [loadData, showToast],
  );

  const handleCreateLead = useCallback(
    async (ev: React.FormEvent) => {
      ev.preventDefault();
      if (!newName.trim() && !newHandle.trim()) return;
      setCreating(true);
      try {
        const amountNum = Number(String(newAmount).replace(/[^\d.]/g, "")) || 0;
        const created = await createLeadApi({
          name: newName.trim() || newHandle.trim().replace(/^@+/, ""),
          username: newHandle.trim().replace(/^@+/, "") || null,
          company: newCompany.trim() || null,
          amount: amountNum,
          status: "new",
          note: newNote.trim() || null,
        });
        setLeads((prev) => [created as PipeLead, ...prev]);
        window.__CRM_BRIDGE__?.onLeadUpdated?.(created);
        if (!window.__CRM_BRIDGE__?.onLeadUpdated && !fullLoadedRef.current) {
          invalidateLeadsCache();
          void loadData();
        }
        setNewOpen(false);
        setNewName("");
        setNewHandle("");
        setNewCompany("");
        setNewAmount("4500");
        setNewNote("");
        showToast("Сделка создана", "ok");
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось создать сделку", "error");
      } finally {
        setCreating(false);
      }
    },
    [newName, newHandle, newCompany, newAmount, newNote, loadData, showToast],
  );

  const handleOpenChat = useCallback(
    async (lead: PipeLead) => {
      closeDrawer();
      window.__CRM_BRIDGE__?.switchSheet?.("inbox");
      const bridge = window.__INBOX_V2_BRIDGE__;
      if (bridge) {
        if (lead.dialog_id && typeof bridge.selectDialogById === "function") {
          await bridge.selectDialogById(lead.dialog_id);
          return;
        }
        if (typeof bridge.openLeadDialog === "function") {
          await bridge.openLeadDialog(lead);
          return;
        }
      }
      showToast("Открыт раздел Входящие", "ok");
    },
    [closeDrawer, showToast],
  );

  const handleAddDrawerNote = useCallback(
    async (ev: React.FormEvent) => {
      ev.preventDefault();
      if (!drawerLead || !noteDraft.trim()) return;
      setSavingNote(true);
      const text = noteDraft.trim();
      try {
        await addLeadNoteApi(drawerLead.id, text);
        setNoteDraft("");
        const prof = await fetchClientProfile(drawerLead.dialog_id ?? null, drawerLead.id).catch(() => null);
        if (prof) setDrawerProfile(prof);
        showToast("Заметка сохранена", "ok");
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось сохранить заметку", "error");
      } finally {
        setSavingNote(false);
      }
    },
    [drawerLead, noteDraft, showToast],
  );

  const stageLabelFor = useCallback(
    (key: string) => {
      const found = allStageOptions.find((s) => s.key === key);
      return found || { key, label: key, color: "#8E8E93" };
    },
    [allStageOptions],
  );

  const effDrawerLead: PipeLead | null = drawerLead
    ? drawerProfile?.lead && Number(drawerProfile.lead.id) === Number(drawerLead.id)
      ? { ...drawerLead, ...(drawerProfile.lead as PipeLead) }
      : drawerLead
    : (drawerProfile?.lead as PipeLead | undefined) ?? null;
  const drawerTg = drawerProfile?.telegram_profile || null;
  const drawerOutreach = Array.isArray(drawerProfile?.outreach) ? drawerProfile.outreach[0] : null;
  const drawerRecentMessages = Array.isArray(drawerProfile?.recent_messages)
    ? drawerProfile.recent_messages.slice(-4)
    : [];
  const drawerNotes = Array.isArray(effDrawerLead?.notes) ? effDrawerLead.notes.slice(0, 3) : [];

  const drawerWebsiteHref = normalizeWebsiteHref(effDrawerLead?.website || effDrawerLead?.url);
  const drawerIgHref = normalizeSocialHref(effDrawerLead?.instagram_url, "ig");
  const drawerTgChannelHref = normalizeSocialHref(
    effDrawerLead?.telegram_channel || drawerTg?.personal_channel,
    "tg",
  );
  const resolveLeadAvatar = useCallback(
    (lead: PipeLead): string | undefined => {
      const direct = safeHref(lead.avatar_url);
      if (direct) return direct;
      const mapped = inboxMap[Number(lead.id)];
      const mappedHref = safeHref(mapped?.avatarUrl);
      if (mappedHref) return mappedHref;
      const effDialogId = lead.dialog_id ?? mapped?.dialogId;
      return effDialogId ? `/api/dialogs/${effDialogId}/avatar` : undefined;
    },
    [inboxMap],
  );

  const drawerAvatarUrl =
    (effDrawerLead ? resolveLeadAvatar(effDrawerLead) : undefined) || safeHref(drawerTg?.avatar_url);
  const drawerProfileLead = drawerProfile?.lead as PipeLead | null | undefined;
  const drawerReadLead: PipeLead | null = effDrawerLead
    ? {
        ...effDrawerLead,
        read_status: drawerProfileLead?.read_status ?? effDrawerLead.read_status,
        last_message_is_read:
          drawerProfileLead?.last_message_is_read !== undefined
            ? drawerProfileLead.last_message_is_read
            : effDrawerLead.last_message_is_read,
        read_at: drawerProfileLead?.read_at ?? effDrawerLead.read_at,
        read_outbox_max_id: drawerProfileLead?.read_outbox_max_id ?? effDrawerLead.read_outbox_max_id,
      }
    : null;
  const drawerReadChip = drawerReadLead
    ? renderLeadReadChip(drawerReadLead, inboxMap[Number(drawerReadLead.id)], true)
    : null;
  const drawerAcc = effDrawerLead
    ? resolveLeadAccount(effDrawerLead, inboxMap[Number(effDrawerLead.id)], drawerOutreach, drawerProfile)
    : { handle: "", name: "", title: "" };

  const useServerAgg = Boolean(bootMeta?.truncated && filter === "all" && !query.trim());
  const headerActiveDeals = useServerAgg ? bootMeta!.totals.active_leads_count : activeDealsCount;
  const headerTotalLeads = useServerAgg ? bootMeta!.totals.total_leads : leads.length;
  const headerPoolMoney = useServerAgg ? bootMeta!.totals.total_pool_money : totalPoolMoney;
  const displayCounts = useServerAgg ? bootMeta!.chip_counts : counts;

  return (
    <div className="v7-subview-root">
      {/* 1. HEADER */}
      <header className="subview-header">
        <div className="subview-title-group">
          <div className="subview-title-row">
            <h2 className="subview-title">Воронка сделок SoftUGC</h2>
            <span className="tag-pill" id="leads-summary-pill">
              {headerActiveDeals} активных · {headerTotalLeads} всего · {formatMoney(headerPoolMoney)}/мес
            </span>
          </div>
          <div className="subview-subtitle">
            Синхронизация с Airtable · Клик по карточке открывает досье лида и быстрый переход в переписку
          </div>
        </div>

        <div className="subview-controls">
          <div className="mini-search">
            <Search size={13} style={{ color: "var(--text-muted)", flexShrink: 0 }} />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Поиск по лиду..."
              aria-label="Поиск по лиду"
            />
          </div>

          <div className="seg-control" id="leads-view-toggle" role="group" aria-label="Вид воронки">
            <button
              type="button"
              id="leads-view-kanban-btn"
              data-leads-subview="kanban"
              className={`seg-btn ${mode === "kanban" ? "active" : ""}`}
              aria-pressed={mode === "kanban"}
              onClick={() => setMode("kanban")}
            >
              Канбан
            </button>
            <button
              type="button"
              id="leads-view-table-btn"
              data-leads-subview="table"
              className={`seg-btn ${mode === "table" ? "active" : ""}`}
              aria-pressed={mode === "table"}
              onClick={() => setMode("table")}
            >
              Таблица
            </button>
          </div>

          <button
            type="button"
            id="add-stage-btn"
            className="btn-subtle"
            onClick={() => void handleAddStage()}
            title="Добавить стадию"
          >
            + Стадия
          </button>

          <button
            type="button"
            id="open-lead-popup-board"
            className="btn-primary v7-btn-primary"
            onClick={() => setNewOpen(true)}
          >
            <Plus size={14} />
            <span>Новая сделка</span>
          </button>
        </div>
      </header>

      {/* 2. BODY */}
      <div className="subview-scroll">
        <div className="chip-bar" style={{ marginBottom: 16 }}>
          <button
            type="button"
            className={`chip-filter ${filter === "all" ? "active" : ""}`}
            onClick={() => setFilter("all")}
          >
            Все сделки ({displayCounts.all})
          </button>
          <button
            type="button"
            className={`chip-filter ${filter === "waiting_videos" ? "active" : ""}`}
            onClick={() => setFilter("waiting_videos")}
          >
            Ждут видосы ({displayCounts.waiting_videos})
          </button>
          <button
            type="button"
            className={`chip-filter ${filter === "videos_silent_24h" ? "active" : ""}`}
            onClick={() => setFilter("videos_silent_24h")}
          >
            Тишина &gt;24ч ({displayCounts.videos_silent_24h})
          </button>
          <button
            type="button"
            className={`chip-filter ${filter === "calls" ? "active" : ""}`}
            onClick={() => setFilter("calls")}
          >
            С созвоном ({displayCounts.calls})
          </button>
        </div>

        {loading && !leads.length ? (
          <div className="v7-empty-hint">Загрузка воронки сделок…</div>
        ) : mode === "kanban" ? (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 6,
            }}
          >
            {columns.length >= 5 ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  fontSize: 11,
                  color: "var(--text-muted)",
                  paddingInline: 2,
                }}
              >
                <span>Колонки воронки ({columns.length})</span>
                <span>Прокрутите по горизонтали →</span>
              </div>
            ) : null}
            <div
              id="board"
              className="kanban-grid-5"
              style={{
                gridTemplateColumns: `repeat(${Math.max(5, columns.length)}, minmax(205px, 1fr))`,
              }}
              role="region"
              aria-label="Доска воронки"
            >
            {columns.map((col) => {
              const items = filteredLeads.filter((l) => (l.status || "new") === col.key);
              const colCountTotal = useServerAgg
                ? Number(bootMeta!.stage_counts?.[col.key] ?? items.length)
                : items.length;
              const colSum = useServerAgg
                ? Number(bootMeta!.stage_sums?.[col.key] ?? 0)
                : items.reduce((s, l) => s + parseLeadAmount(l), 0);
              const isDragOver = dragOverStage === col.key;
              return (
                <div
                  key={col.key}
                  className={`kanban-col col ${isDragOver ? "is-drag-over" : ""}`}
                  data-stage={col.key}
                  onDragOver={(ev) => {
                    ev.preventDefault();
                    if (dragOverStage !== col.key) setDragOverStage(col.key);
                  }}
                  onDragLeave={() => {
                    if (dragOverStage === col.key) setDragOverStage(null);
                  }}
                  onDrop={(ev) => {
                    ev.preventDefault();
                    setDragOverStage(null);
                    const rawId = ev.dataTransfer?.getData("text/plain") || String(dragLeadId || "");
                    const lid = Number(rawId);
                    setDragLeadId(null);
                    if (!lid) return;
                    const targetLead = leads.find((x) => Number(x.id) === lid);
                    if (!targetLead || targetLead.status === col.key) return;
                    void handlePatchLead(lid, { status: col.key }, `Стадия: ${col.label}`);
                  }}
                >
                  <header className="kanban-col-head">
                    <span className="kanban-col-title-wrap">
                      <span
                        className="stage-dot"
                        data-stage={col.key}
                        data-stage-color={col.color}
                        style={{ background: col.color }}
                        aria-hidden="true"
                      />
                      <h3
                        className="kanban-col-title"
                        onDoubleClick={() => void handleRenameStage(col.key, col.label)}
                        title="Двойной клик — переименовать стадию"
                      >
                        {col.label}
                      </h3>
                      <span className="col-count kanban-col-count" data-col-count={colCountTotal}>
                        {colCountTotal}
                      </span>
                    </span>
                    <span className="col-sum kanban-col-sum" data-col-sum={colSum}>
                      {formatMoney(colSum)}
                    </span>
                  </header>

                  {colCountTotal > 0 && items.length > 0 ? (
                    (() => {
                      const effectiveLimit = query.trim()
                        ? Math.max(80, colLimits[col.key] ?? KANBAN_COL_PAGE_SIZE)
                        : (colLimits[col.key] ?? KANBAN_COL_PAGE_SIZE);
                      const visibleItems = items.slice(0, effectiveLimit);
                      const remaining = Math.max(0, colCountTotal - visibleItems.length);
                      return (
                        <>
                          {visibleItems.map((lead) => {
                            const amt = parseLeadAmount(lead);
                            const photo = resolveLeadAvatar(lead);
                            const displayName =
                              lead.name || normalizeHandle(lead.username) || `Лид #${lead.id}`;
                            const subLabel =
                              lead.company ||
                              normalizeHandle(lead.username) ||
                              lead.niche ||
                              "Telegram CRM";
                            const vChip = renderVideoChip(lead.video_status);
                            const readChip = renderLeadReadChip(lead, inboxMap[Number(lead.id)]);
                            const leadAcc = resolveLeadAccount(lead, inboxMap[Number(lead.id)]);
                            const timeLabel = formatShortTime(
                              lead.last_message_at || lead.last_contacted,
                            );
                            return (
                              <button
                                key={lead.id}
                                type="button"
                                className="kanban-card lead-card"
                                data-lead-id={lead.id}
                                data-status={lead.status}
                                data-amount={amt}
                                draggable
                                onDragStart={(ev) => {
                                  setDragLeadId(lead.id);
                                  ev.dataTransfer?.setData("text/plain", String(lead.id));
                                }}
                                onDragEnd={() => {
                                  setDragLeadId(null);
                                  setDragOverStage(null);
                                }}
                                onClick={() => void openDrawer(lead)}
                              >
                                <div className="kanban-card-top">
                                  <div className="kanban-lead-row">
                                    <LeadAvatar
                                      src={photo}
                                      name={displayName}
                                      fallbackColor={avatarColorFor(lead)}
                                    />
                                    <div className="kanban-lead-text">
                                      <div className="kanban-lead-name">{displayName}</div>
                                      <div className="kanban-lead-company">{subLabel}</div>
                                    </div>
                                  </div>
                                  <span
                                    className="card-amount kanban-card-amount"
                                    data-card-amount={amt}
                                  >
                                    {formatMoney(amt, lead.currency || "USD")}
                                  </span>
                                </div>

                                <div className="kanban-card-meta">
                                  <span
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 5,
                                      flexWrap: "wrap",
                                      minWidth: 0,
                                    }}
                                  >
                                    {readChip}
                                    {leadAcc.handle ? (
                                      <span
                                        className="account-handle-pill"
                                        data-account-handle={leadAcc.handle}
                                        title={leadAcc.title}
                                      >
                                        {leadAcc.handle}
                                      </span>
                                    ) : null}
                                    {vChip ||
                                      (!readChip && !leadAcc.handle ? (
                                        <span className="kanban-card-source">
                                          {lead.lead_source || "Telegram CRM"}
                                        </span>
                                      ) : null)}
                                  </span>
                                  <span className="kanban-card-time">{timeLabel || "—"}</span>
                                </div>

                                <div className="kanban-card-preview">{getLeadPreview(lead)}</div>
                              </button>
                            );
                          })}
                          {remaining > 0 ? (
                            <button
                              type="button"
                              className="btn ghost sm kanban-load-more"
                              onClick={() => {
                                if (!fullLoadedRef.current) {
                                  void ensureFullLeadsLoaded();
                                }
                                setColLimits((prev) => ({
                                  ...prev,
                                  [col.key]:
                                    (prev[col.key] ?? KANBAN_COL_PAGE_SIZE) + KANBAN_COL_PAGE_SIZE,
                                }));
                              }}
                            >
                              Показать ещё {Math.min(KANBAN_COL_PAGE_SIZE, remaining)} (осталось{" "}
                              {remaining})
                            </button>
                          ) : null}
                        </>
                      );
                    })()
                  ) : (
                    <div className="kanban-empty-col">Нет сделок</div>
                  )}
                </div>
              );
            })}
            </div>
          </div>
        ) : (
          <div className="crm-table-wrap">
            <table className="crm-table">
              <thead>
                <tr>
                  <th>Лид и компания</th>
                  {showTableAccountCol ? <th>Аккаунт</th> : null}
                  <th>Стадия (Airtable)</th>
                  {showTableVideoCol ? <th>Статус видосов</th> : null}
                  <th>Бюджет</th>
                  <th>Созвон / Snooze</th>
                  <th>Источник</th>
                </tr>
              </thead>
              <tbody>
                {visibleTableLeads.map((lead) => {
                  const st = stageLabelFor(lead.status || "new");
                  const amt = parseLeadAmount(lead);
                  const photo = resolveLeadAvatar(lead);
                  const displayName = lead.name || normalizeHandle(lead.username) || `Лид #${lead.id}`;
                  const handle = normalizeHandle(lead.username);
                  const leadAcc = resolveLeadAccount(lead, inboxMap[Number(lead.id)]);
                  return (
                    <tr key={lead.id} onClick={() => void openDrawer(lead)}>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                          <LeadAvatar
                            src={photo}
                            name={displayName}
                            fallbackColor={avatarColorFor(lead)}
                          />
                          <div>
                            <div style={{ fontWeight: 600 }}>{displayName}</div>
                            <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                              {[lead.company, handle].filter(Boolean).join(" · ") || "—"}
                            </div>
                          </div>
                        </div>
                      </td>
                      {showTableAccountCol ? (
                        <td>
                          {leadAcc.handle ? (
                            <span
                              className="account-handle-pill"
                              data-account-handle={leadAcc.handle}
                              title={leadAcc.title}
                            >
                              {leadAcc.handle}
                            </span>
                          ) : (
                            <span style={{ color: "var(--text-muted)" }}>—</span>
                          )}
                        </td>
                      ) : null}
                      <td style={{ whiteSpace: "nowrap" }}>
                        <div style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "nowrap" }}>
                          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                            <span className="stage-dot" style={{ background: st.color }} />
                            {st.label}
                          </span>
                          {renderLeadReadChip(lead, inboxMap[Number(lead.id)])}
                        </div>
                      </td>
                      {showTableVideoCol ? (
                        <td style={{ whiteSpace: "nowrap" }}>
                          {renderVideoChip(lead.video_status) || <span style={{ color: "var(--text-muted)" }}>—</span>}
                        </td>
                      ) : null}
                      <td style={{ fontFamily: "var(--font-mono)", fontWeight: 600, whiteSpace: "nowrap" }}>
                        {amt > 0 ? formatMoney(amt, lead.currency || "USD") : "—"}
                      </td>
                      <td style={{ fontSize: 12.5, color: "var(--text-secondary)", whiteSpace: "nowrap" }}>
                        {lead.call_at ? formatShortTime(lead.call_at) : "Назначить созвон"}
                      </td>
                      <td style={{ fontSize: 12, color: "var(--text-muted)", whiteSpace: "nowrap" }}>
                        {lead.lead_source || "Telegram CRM"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {sortedTableLeads.length > visibleTableLeads.length ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  padding: "12px 16px",
                  borderTop: "1px solid var(--hairline)",
                  fontSize: 12,
                  color: "var(--text-secondary)",
                }}
              >
                <span>
                  Показано {visibleTableLeads.length} из {sortedTableLeads.length} сделок
                </span>
                <button
                  type="button"
                  className="btn-subtle"
                  onClick={() => setTableLimit((n) => n + 50)}
                >
                  Показать ещё {Math.min(50, sortedTableLeads.length - visibleTableLeads.length)}
                </button>
              </div>
            ) : null}
          </div>
        )}
      </div>

      {/* 3. 460px APPLE LEAD DRAWER */}
      {effDrawerLead ? (
        <div
          className="drawer-backdrop open"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) closeDrawer();
          }}
        >
          <aside className="lead-drawer" role="dialog" aria-label="Карточка лида">
            <div className="drawer-head">
              <div style={{ display: "flex", alignItems: "center", gap: 12, minWidth: 0 }}>
                <LeadAvatar
                  className="v7-drawer-avatar"
                  src={drawerAvatarUrl}
                  name={effDrawerLead.name || effDrawerLead.username || `Лид #${effDrawerLead.id}`}
                  fallbackColor={avatarColorFor(effDrawerLead)}
                />
                <div style={{ minWidth: 0 }}>
                  <div className="v7-drawer-title">
                    {effDrawerLead.name || normalizeHandle(effDrawerLead.username) || `Лид #${effDrawerLead.id}`}
                  </div>
                  <div className="v7-drawer-sub">
                    {[normalizeHandle(effDrawerLead.username || drawerTg?.username), effDrawerLead.company]
                      .filter(Boolean)
                      .join(" · ") || "Telegram CRM"}
                  </div>
                  {drawerReadChip ? (
                    <div style={{ marginTop: 6, display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                      {drawerReadChip}
                    </div>
                  ) : null}
                </div>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexShrink: 0 }}>
                <button
                  type="button"
                  className="btn-primary v7-btn-primary"
                  onClick={() => void handleOpenChat(effDrawerLead)}
                >
                  Открыть переписку
                </button>
                <button
                  type="button"
                  className="v7-icon-close"
                  aria-label="Закрыть карточку"
                  onClick={closeDrawer}
                >
                  <X size={16} />
                </button>
              </div>
            </div>

            <div className="drawer-body" id="lead-card">
              <div className="drawer-section">
                <span className="dossier-sec-title">Параметры сделки</span>
                <div className="prop-rows">
                  <div className="prop-row">
                    <span className="prop-label">Аккаунт</span>
                    <div className="prop-val">
                      {drawerAcc.handle ? (
                        <>
                          <span
                            className="account-handle-pill"
                            data-drawer-account={drawerAcc.handle}
                            title={drawerAcc.title}
                          >
                            {drawerAcc.handle}
                          </span>
                          {drawerAcc.name && drawerAcc.name !== drawerAcc.handle ? (
                            <span style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
                              {drawerAcc.name}
                            </span>
                          ) : null}
                        </>
                      ) : (
                        <span style={{ color: "var(--text-muted)" }}>—</span>
                      )}
                    </div>
                  </div>
                  <div className="prop-row">
                    <span className="prop-label">Стадия</span>
                    <div className="prop-val">
                      <select
                        className="prop-select"
                        aria-label="Статус"
                        value={effDrawerLead.status || "new"}
                        onChange={(ev) =>
                          void handlePatchLead(effDrawerLead.id, { status: ev.target.value }, "Стадия обновлена")
                        }
                      >
                        {allStageOptions.map((st) => (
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
                        className="prop-select"
                        aria-label="Статус видосов"
                        value={effDrawerLead.video_status || "none"}
                        onChange={(ev) =>
                          void handlePatchLead(
                            effDrawerLead.id,
                            { video_status: ev.target.value },
                            "Статус видосов обновлён",
                          )
                        }
                      >
                        {VIDEO_STATUS_OPTIONS.map((v) => (
                          <option key={v.key} value={v.key}>
                            {v.label}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>

                  <div className="prop-row">
                    <span className="prop-label">Бюджет</span>
                    <div className="prop-val">
                      <input
                        className="prop-input lead-amount-input"
                        type="text"
                        inputMode="numeric"
                        aria-label="Бюджет"
                        value={budgetDraft}
                        onChange={(ev) => setBudgetDraft(ev.target.value)}
                        onBlur={() => {
                          const parsed = Number(String(budgetDraft).replace(/[^\d]/g, "")) || 0;
                          if (parsed !== parseLeadAmount(effDrawerLead)) {
                            void handlePatchLead(effDrawerLead.id, { amount: parsed }, `Бюджет: ${formatMoney(parsed)}`);
                          }
                        }}
                        onKeyDown={(ev) => {
                          if (ev.key === "Enter") {
                            (ev.currentTarget as HTMLInputElement).blur();
                          }
                        }}
                      />
                    </div>
                  </div>

                  <div className="prop-row">
                    <span className="prop-label">Созвон</span>
                    <button
                      type="button"
                      className="prop-val v7-link-btn"
                      onClick={() => {
                        closeDrawer();
                        window.__CRM_BRIDGE__?.switchSheet?.("calendar");
                      }}
                    >
                      {effDrawerLead.call_at ? formatShortTime(effDrawerLead.call_at) : "Назначить созвон"}
                    </button>
                  </div>
                </div>
              </div>

              <div className="drawer-section">
                <span className="dossier-sec-title">Кто это</span>
                <textarea
                  className="who-is-editor"
                  rows={3}
                  placeholder="Краткое досье лида: роль, боли, объём роликов…"
                  value={whoIsDraft}
                  onChange={(ev) => {
                    whoIsDirtyRef.current = true;
                    setWhoIsDraft(ev.target.value);
                  }}
                  onBlur={() => {
                    if (!whoIsDirtyRef.current) return;
                    const current = String(effDrawerLead.who_is_summary || effDrawerLead.who_is || "");
                    whoIsDirtyRef.current = false;
                    if (whoIsDraft.trim() !== current.trim()) {
                      void handlePatchLead(
                        effDrawerLead.id,
                        { who_is_summary: whoIsDraft.trim() },
                        "Досье «Кто это» сохранено",
                      );
                    }
                  }}
                />
              </div>

              <div className="drawer-section">
                <span className="dossier-sec-title">Как нашёлся лид</span>
                <div style={{ fontSize: 12.5, color: "var(--text-secondary)" }}>
                  {[
                    effDrawerLead.lead_source || "Telegram CRM",
                    effDrawerLead.scraper_source,
                    effDrawerLead.campaign_name || drawerOutreach?.campaign_name,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </div>
                {(effDrawerLead.step1_hook || drawerOutreach?.hook) ? (
                  <div className="hook-quote">
                    {effDrawerLead.step1_hook || drawerOutreach?.hook}
                  </div>
                ) : null}
              </div>

              <div className="drawer-section">
                <span className="dossier-sec-title">Компания и ссылки</span>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 10, fontSize: 12.5 }}>
                  {drawerWebsiteHref ? (
                    <a
                      className="dossier-link"
                      href={drawerWebsiteHref}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {String(effDrawerLead.website || effDrawerLead.url || "").replace(/^https?:\/\//i, "")}
                    </a>
                  ) : null}
                  {drawerIgHref ? (
                    <a className="dossier-link" href={drawerIgHref} target="_blank" rel="noreferrer">
                      IG: {effDrawerLead.instagram_url}
                    </a>
                  ) : effDrawerLead.instagram_url ? (
                    <span style={{ color: "var(--text-secondary)" }}>IG: {effDrawerLead.instagram_url}</span>
                  ) : null}
                  {drawerTgChannelHref ? (
                    <a className="dossier-link" href={drawerTgChannelHref} target="_blank" rel="noreferrer">
                      TG: {effDrawerLead.telegram_channel || drawerTg?.personal_channel}
                    </a>
                  ) : null}
                  {!drawerWebsiteHref && !drawerIgHref && !drawerTgChannelHref ? (
                    <span style={{ color: "var(--text-muted)" }}>Ссылки не указаны</span>
                  ) : null}
                </div>
                {effDrawerLead.description || drawerTg?.bio ? (
                  <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                    {effDrawerLead.description || drawerTg?.bio}
                  </div>
                ) : null}
              </div>

              <div className="drawer-section">
                <span className="dossier-sec-title">Последние сообщения</span>
                {drawerLoading ? (
                  <div style={{ fontSize: 12, color: "var(--text-muted)" }}>Загрузка истории…</div>
                ) : null}
                {drawerNotes.map((n) => (
                  <div key={`note-${n.id}`} className="drawer-msg-preview">
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        fontSize: 11,
                        color: "var(--text-muted)",
                        marginBottom: 3,
                      }}
                    >
                      <strong style={{ color: "var(--amber-muted)" }}>Заметка</strong>
                      <span>{formatShortTime(n.created_at)}</span>
                    </div>
                    <div>{n.body}</div>
                  </div>
                ))}
                {drawerRecentMessages.map((m, idx) => {
                  const dir = String(m.direction || "in");
                  const msgAccHandle =
                    dir === "out"
                      ? formatAccountUsername(
                          typeof m.account_username === "string" ? m.account_username : "",
                          typeof m.account_name === "string" ? m.account_name : "",
                        ) || drawerAcc.handle
                      : "";
                  const senderLabel =
                    dir === "note"
                      ? "Заметка"
                      : dir === "out"
                        ? msgAccHandle
                          ? `Вы · ${msgAccHandle}`
                          : "Вы"
                        : effDrawerLead.name || "Лид";
                  const senderColor =
                    dir === "note"
                      ? "var(--amber-muted)"
                      : dir === "out"
                        ? "var(--accent)"
                        : "var(--text-primary)";
                  const isOutRead = dir === "out" && Boolean(m.is_read || m.read_at);
                  const readAtStr = typeof m.read_at === "string" && m.read_at ? m.read_at : null;
                  return (
                    <div key={`msg-${String(m.id ?? idx)}`} className="drawer-msg-preview">
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          gap: 8,
                          fontSize: 11,
                          color: "var(--text-muted)",
                          marginBottom: 3,
                        }}
                      >
                        <strong style={{ color: senderColor }}>{senderLabel}</strong>
                        <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                          <span>{formatShortTime(String(m.sent_at || ""))}</span>
                          {dir === "out" ? (
                            <span
                              className={`drawer-msg-read${isOutRead ? " is-read" : ""}`}
                              title={
                                isOutRead
                                  ? readAtStr
                                    ? `Прочитано: ${readAtStr}`
                                    : "Лид прочитал"
                                  : "Отправлено, не прочитано"
                              }
                            >
                              {isOutRead ? (
                                <CheckCheck size={12} strokeWidth={2.3} aria-hidden="true" />
                              ) : (
                                <Check size={11} strokeWidth={2.2} aria-hidden="true" />
                              )}
                            </span>
                          ) : null}
                        </span>
                      </div>
                      <div>{String(m.text || (m.media_type ? `[${m.media_type}]` : "Медиа"))}</div>
                    </div>
                  );
                })}
                {!drawerLoading && !drawerNotes.length && !drawerRecentMessages.length ? (
                  <div style={{ fontSize: 12, color: "var(--text-muted)" }}>Сообщений пока нет</div>
                ) : null}

                <form className="v7-drawer-note-form" onSubmit={(ev) => void handleAddDrawerNote(ev)}>
                  <input
                    type="text"
                    className="prop-input"
                    placeholder="Добавить заметку по сделке..."
                    value={noteDraft}
                    onChange={(ev) => setNoteDraft(ev.target.value)}
                  />
                  <button type="submit" className="btn-subtle" disabled={savingNote || !noteDraft.trim()}>
                    {savingNote ? "…" : "Сохранить"}
                  </button>
                </form>
              </div>
            </div>
          </aside>
        </div>
      ) : null}

      {/* 4. NEW DEAL MODAL */}
      {newOpen ? (
        <div
          className="modal-backdrop open"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) setNewOpen(false);
          }}
        >
          <form className="cmd-palette v7-modal-card" onSubmit={(ev) => void handleCreateLead(ev)}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <strong style={{ fontSize: 15, fontWeight: 600 }}>Новая сделка SoftUGC</strong>
              <button
                type="button"
                className="v7-icon-close"
                aria-label="Закрыть"
                onClick={() => setNewOpen(false)}
              >
                <X size={16} />
              </button>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              <input
                className="modal-input"
                placeholder="Имя контакта (например: Марина Соколова)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                autoFocus
              />
              <input
                className="modal-input"
                placeholder="@username или телефон"
                value={newHandle}
                onChange={(e) => setNewHandle(e.target.value)}
              />
              <input
                className="modal-input"
                placeholder="Компания / бренд"
                value={newCompany}
                onChange={(e) => setNewCompany(e.target.value)}
              />
              <input
                className="modal-input"
                type="number"
                placeholder="Бюджет ($/мес)"
                value={newAmount}
                onChange={(e) => setNewAmount(e.target.value)}
              />
              <textarea
                className="who-is-editor"
                rows={2}
                placeholder="Контекст сделки..."
                value={newNote}
                onChange={(e) => setNewNote(e.target.value)}
              />
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button type="button" className="btn-subtle" onClick={() => setNewOpen(false)}>
                Отмена
              </button>
              <button type="submit" className="btn-primary v7-btn-primary" disabled={creating}>
                {creating ? "Создание…" : "Создать сделку"}
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
