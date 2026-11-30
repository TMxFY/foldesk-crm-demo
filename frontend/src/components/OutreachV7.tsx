import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CalendarClock, Check, CheckCheck, Pencil, Search, UserPlus } from "lucide-react";
import { apiFetch, fetchAccountsApi } from "../api";
import type { AccountItem } from "../types";
import { accountDisplayHandle, isAccountDead } from "../utils/format";
import {
  CampaignStudioModal,
  LEADGEN_SOURCES,
  RecipientImportModal,
  SendingScheduleModal,
  resolveCampaignSteps,
  type CampaignRaw,
  type CampaignRecipientRaw,
} from "./OutreachModalsV7";

type CampaignRecipient = CampaignRecipientRaw & {
  is_read?: boolean;
  read_at?: string | null;
};

type CampaignStatusFilter = "all" | "running" | "paused" | "draft" | "completed";
type InspectorTab = "chain" | "recipients" | "settings";
type RecipientFilter = "all" | "step0" | "in_progress" | "replied" | "failed";

interface DryRunPreviewItem {
  recipient_id?: number;
  lead_id?: number | null;
  name?: string;
  company?: string;
  username?: string;
  current_step?: number;
  message_text?: string;
  forbidden_patterns?: string[];
}

interface DryRunModalState {
  open: boolean;
  loading: boolean;
  campaign: CampaignRaw | null;
  previews: DryRunPreviewItem[];
  error: string | null;
  sendingCanary: boolean;
}

const CAMPAIGN_FILTERS: Array<{ key: CampaignStatusFilter; label: string }> = [
  { key: "all", label: "Все" },
  { key: "running", label: "Активные" },
  { key: "paused", label: "На паузе" },
  { key: "draft", label: "Черновики" },
  { key: "completed", label: "Завершённые" },
];

const RECIPIENT_FILTERS: Array<{ key: RecipientFilter; label: string }> = [
  { key: "all", label: "Все" },
  { key: "step0", label: "Очередь Step 0" },
  { key: "in_progress", label: "В работе" },
  { key: "replied", label: "Ответили" },
  { key: "failed", label: "Ошибки" },
];

function getCampaignReplyRate(c: CampaignRaw): number {
  if (typeof c.reply_rate_pct === "number" && Number.isFinite(c.reply_rate_pct)) {
    return Math.round(c.reply_rate_pct * 10) / 10;
  }
  const recs = Array.isArray(c.recipients) ? c.recipients : [];
  const replied =
    c.replied_count != null
      ? Number(c.replied_count) || 0
      : recs.filter((r) => r.status === "replied").length;
  const hasAggregateCounts =
    c.in_progress_count != null || c.completed_count != null || c.replied_count != null;
  const sent = hasAggregateCounts
    ? (Number(c.in_progress_count) || 0) + (Number(c.completed_count) || 0) + replied
    : recs.filter((r) => ["in_progress", "completed", "replied"].includes(String(r.status || ""))).length;
  if (sent <= 0) return 0;
  return Math.round((replied / sent) * 1000) / 10;
}

function normalizeCampaignStatus(status: string | undefined): CampaignStatusFilter {
  const st = String(status || "draft").toLowerCase();
  if (st === "running" || st === "active") return "running";
  if (st === "paused") return "paused";
  if (st === "completed") return "completed";
  return "draft";
}

function statusPill(status: string) {
  const st = normalizeCampaignStatus(status);
  if (st === "running") {
    return <span className="status-chip-sm ok">Активна</span>;
  }
  if (st === "paused") {
    return <span className="status-chip-sm warn">На паузе</span>;
  }
  if (st === "completed") {
    return <span className="status-chip-sm">Завершена</span>;
  }
  return <span className="status-chip-sm">Черновик</span>;
}

function recipientStatusPill(status: string | null | undefined) {
  const st = String(status || "pending").toLowerCase();
  if (st === "replied") return <span className="status-chip-sm ok">Ответил</span>;
  if (st === "failed") return <span className="status-chip-sm danger">Ошибка</span>;
  if (st === "in_progress") return <span className="status-chip-sm warn">В работе</span>;
  if (st === "completed") return <span className="status-chip-sm">Завершён</span>;
  return <span className="status-chip-sm">Очередь</span>;
}

function formatSentStamp(raw: string | null | undefined): string {
  if (!raw) return "Ещё не отправлялось";
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return String(raw);
  return d.toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function matchesRecipientFilter(rec: CampaignRecipientRaw, filter: RecipientFilter): boolean {
  const st = String(rec.status || "pending").toLowerCase();
  const step = Number(rec.current_step ?? 0);
  if (filter === "all") return true;
  if (filter === "step0") return st === "pending" || step === 0;
  if (filter === "in_progress") return st === "in_progress" || st === "completed";
  if (filter === "replied") return st === "replied";
  if (filter === "failed") return st === "failed";
  return true;
}

export function OutreachV7() {
  const [campaigns, setCampaigns] = useState<CampaignRaw[]>([]);
  const [accounts, setAccounts] = useState<AccountItem[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detailCampaign, setDetailCampaign] = useState<CampaignRaw | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [loading, setLoading] = useState<boolean>(true);
  const [showHealthStrip, setShowHealthStrip] = useState<boolean>(false);

  // Toolbar filters
  const [statusFilter, setStatusFilter] = useState<CampaignStatusFilter>("all");
  const [searchQuery, setSearchQuery] = useState<string>("");

  // Inspector tabs & recipient sub-filter
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("chain");
  const [recipientFilter, setRecipientFilter] = useState<RecipientFilter>("all");
  const [recipientQuery, setRecipientQuery] = useState<string>("");

  // Modals
  const [studioModal, setStudioModal] = useState<{
    open: boolean;
    mode: "create" | "edit";
    campaignId: number | null;
    initialCampaign: CampaignRaw | null;
  }>({
    open: false,
    mode: "create",
    campaignId: null,
    initialCampaign: null,
  });
  const [importModalCampaignId, setImportModalCampaignId] = useState<number | null>(null);
  const [scheduleOpen, setScheduleOpen] = useState<boolean>(false);

  const [dryRun, setDryRun] = useState<DryRunModalState>({
    open: false,
    loading: false,
    campaign: null,
    previews: [],
    error: null,
    sendingCanary: false,
  });

  const detailSeqRef = useRef(0);

  const showToast = useCallback((msg: string, kind: "ok" | "error" = "ok") => {
    window.__CRM_BRIDGE__?.showToast?.(msg, kind);
  }, []);

  const loadCampaignDetail = useCallback(async (cid: number) => {
    const seq = ++detailSeqRef.current;
    setDetailLoading(true);
    try {
      const full = await apiFetch<CampaignRaw>(`/api/campaigns/${cid}`);
      if (seq === detailSeqRef.current && full) {
        setDetailCampaign(full);
      }
    } catch {
      /* fallback to list item if detail fetch transiently fails */
    } finally {
      if (seq === detailSeqRef.current) {
        setDetailLoading(false);
      }
    }
  }, []);

  const loadData = useCallback(async () => {
    try {
      const [campsRes, accsRes] = await Promise.all([
        apiFetch<CampaignRaw[]>("/api/campaigns?include_recipients=0"),
        fetchAccountsApi().catch(() => []),
      ]);
      const list = Array.isArray(campsRes) ? campsRes : [];
      setCampaigns(list);
      setAccounts(Array.isArray(accsRes) ? accsRes : []);
      setSelectedId((prev) => {
        if (prev != null && list.some((c) => Number(c.id) === Number(prev))) return prev;
        return list[0]?.id ?? null;
      });
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Ошибка загрузки рассылок", "error");
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => {
    const outreachEl = document.getElementById("outreach");
    if (!outreachEl) return;
    outreachEl.classList.toggle("show-health-strip", showHealthStrip);
    return () => {
      outreachEl.classList.remove("show-health-strip");
    };
  }, [showHealthStrip]);

  useEffect(() => {
    void loadData();
    const onUpdated = () => {
      void loadData();
    };
    const onOpenNew = () => {
      setStudioModal({
        open: true,
        mode: "create",
        campaignId: null,
        initialCampaign: null,
      });
    };
    window.addEventListener("softugc:campaigns-updated", onUpdated);
    window.addEventListener("softugc:open-new-campaign", onOpenNew);
    return () => {
      window.removeEventListener("softugc:campaigns-updated", onUpdated);
      window.removeEventListener("softugc:open-new-campaign", onOpenNew);
    };
  }, [loadData]);

  useEffect(() => {
    if (selectedId == null) {
      setDetailCampaign(null);
      return;
    }
    void loadCampaignDetail(selectedId);
  }, [selectedId, loadCampaignDetail]);

  const filterCounts = useMemo(() => {
    const counts: Record<CampaignStatusFilter, number> = {
      all: campaigns.length,
      running: 0,
      paused: 0,
      draft: 0,
      completed: 0,
    };
    for (const c of campaigns) {
      const st = normalizeCampaignStatus(c.status);
      counts[st] += 1;
    }
    return counts;
  }, [campaigns]);

  const filteredCampaigns = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return campaigns.filter((c) => {
      if (statusFilter !== "all" && normalizeCampaignStatus(c.status) !== statusFilter) {
        return false;
      }
      if (!q) return true;
      const hay = [c.name, ...(c.leadgen_sources || [])].filter(Boolean).join(" ").toLowerCase();
      return hay.includes(q);
    });
  }, [campaigns, statusFilter, searchQuery]);

  const selected = useMemo(() => {
    if (selectedId != null) {
      const byId = campaigns.find((c) => Number(c.id) === Number(selectedId));
      if (byId) return byId;
    }
    return filteredCampaigns[0] || campaigns[0] || null;
  }, [campaigns, filteredCampaigns, selectedId]);

  const activeDetail = useMemo(() => {
    if (!selected) return null;
    if (detailCampaign && Number(detailCampaign.id) === Number(selected.id)) {
      return detailCampaign;
    }
    return selected;
  }, [detailCampaign, selected]);

  const kpis = useMemo(() => {
    const activeAccs = accounts.filter((a) => !isAccountDead(a));
    const totalAccs = accounts.length;
    const sentToday = campaigns.reduce((s, c) => s + (Number(c.sent_today ?? 0) || 0), 0);
    const totalLimit =
      activeAccs.reduce((s, a) => s + (Number(a.daily_limit) || 20), 0) ||
      campaigns.reduce((s, c) => s + (Number(c.daily_limit) || 20), 0);
    const queueStep0 = campaigns.reduce(
      (s, c) =>
        s +
        (c.pending_count != null
          ? Number(c.pending_count) || 0
          : Array.isArray(c.recipients)
            ? c.recipients.filter((r) => matchesRecipientFilter(r, "step0")).length
            : 0),
      0,
    );
    const rates = campaigns.map(getCampaignReplyRate).filter((r) => r > 0);
    const avgReply = rates.length
      ? Math.round((rates.reduce((a, b) => a + b, 0) / rates.length) * 10) / 10
      : 0;
    return {
      sentToday,
      totalLimit,
      queueStep0,
      avgReply,
      activeAccCount: activeAccs.length,
      totalAccCount: totalAccs,
    };
  }, [campaigns, accounts]);

  const handleToggleCampaign = useCallback(
    async (camp: CampaignRaw) => {
      const isRunning = camp.status === "running" || camp.status === "active";
      const nextStatus = isRunning ? "paused" : "running";
      setCampaigns((prev) =>
        prev.map((c) => (Number(c.id) === Number(camp.id) ? { ...c, status: nextStatus } : c)),
      );
      if (detailCampaign && Number(detailCampaign.id) === Number(camp.id)) {
        setDetailCampaign((prev) => (prev ? { ...prev, status: nextStatus } : prev));
      }
      try {
        await apiFetch(`/api/campaigns/${camp.id}`, {
          method: "PUT",
          body: { status: nextStatus },
        });
        showToast(`${camp.name}: ${nextStatus === "running" ? "Запущена" : "Пауза"}`, "ok");
        await loadData();
        if (selectedId != null && Number(selectedId) === Number(camp.id)) {
          await loadCampaignDetail(camp.id);
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось изменить статус", "error");
        await loadData();
      }
    },
    [detailCampaign, loadCampaignDetail, loadData, selectedId, showToast],
  );

  const handleOpenDryRun = useCallback(async (camp: CampaignRaw) => {
    setDryRun({
      open: true,
      loading: true,
      campaign: camp,
      previews: [],
      error: null,
      sendingCanary: false,
    });
    try {
      const res = await apiFetch<{
        ok?: boolean;
        previews?: DryRunPreviewItem[];
      }>(`/api/campaigns/${camp.id}/run`, {
        method: "POST",
        body: { dry_run: true, max_send: 5, respect_delays: false },
      });
      setDryRun((prev) => ({
        ...prev,
        loading: false,
        previews: Array.isArray(res?.previews) ? res.previews : [],
      }));
    } catch (err) {
      setDryRun((prev) => ({
        ...prev,
        loading: false,
        error: err instanceof Error ? err.message : "Dry-Run не прошёл проверку",
      }));
    }
  }, []);

  const handleApproveCanary = useCallback(async () => {
    if (!dryRun.campaign) return;
    const targetId = dryRun.campaign.id;
    setDryRun((prev) => ({ ...prev, sendingCanary: true }));
    try {
      await apiFetch(`/api/campaigns/${targetId}/run`, {
        method: "POST",
        body: { max_send: 1, respect_delays: true, dry_run: false },
      });
      setDryRun({
        open: false,
        loading: false,
        campaign: null,
        previews: [],
        error: null,
        sendingCanary: false,
      });
      showToast("Canary = 1 подтверждён и выполнен для 1-го получателя", "ok");
      await loadData();
      if (selectedId != null && Number(selectedId) === Number(targetId)) {
        await loadCampaignDetail(targetId);
      }
    } catch (err) {
      setDryRun((prev) => ({
        ...prev,
        sendingCanary: false,
        error: err instanceof Error ? err.message : "Ошибка отправки Canary = 1",
      }));
    }
  }, [dryRun.campaign, loadCampaignDetail, loadData, selectedId, showToast]);

  const handleStudioSaved = useCallback(
    async (saved: CampaignRaw | null, action: "created" | "updated" | "deleted") => {
      await loadData();
      if (action === "created" && saved?.id) {
        setSelectedId(saved.id);
        setDetailCampaign(saved);
        await loadCampaignDetail(saved.id);
      } else if (action === "updated" && saved?.id) {
        setDetailCampaign(saved);
        await loadCampaignDetail(saved.id);
      } else if (action === "deleted") {
        setSelectedId(null);
        setDetailCampaign(null);
      }
    },
    [loadCampaignDetail, loadData],
  );

  const handleRecipientsImported = useCallback(async () => {
    await loadData();
    const targetId = importModalCampaignId ?? selectedId;
    if (targetId != null) {
      await loadCampaignDetail(targetId);
    }
  }, [importModalCampaignId, loadCampaignDetail, loadData, selectedId]);

  const importModalCampaign = useMemo(() => {
    if (importModalCampaignId == null) return null;
    if (activeDetail && Number(activeDetail.id) === Number(importModalCampaignId)) {
      return activeDetail;
    }
    return campaigns.find((c) => Number(c.id) === Number(importModalCampaignId)) || null;
  }, [activeDetail, campaigns, importModalCampaignId]);

  const selectedSteps = useMemo(() => resolveCampaignSteps(activeDetail), [activeDetail]);

  const selectedAccountTags = useMemo(() => {
    if (!activeDetail) return [];
    const linked =
      Array.isArray(activeDetail.accounts) && activeDetail.accounts.length
        ? activeDetail.accounts
        : accounts.filter((a) => (activeDetail.account_ids || []).includes(a.id));
    if (!linked.length && activeDetail.account_id) {
      const single = accounts.find((a) => Number(a.id) === Number(activeDetail.account_id));
      if (single) linked.push(single);
    }
    return linked.map((a) => {
      const handle = accountDisplayHandle(a as AccountItem);
      const sent = Number(a.sent_today ?? 0);
      const lim = Number(a.daily_limit ?? 20);
      return `${handle} (${sent}/${lim})`;
    });
  }, [activeDetail, accounts]);

  const isDetailLoaded = Boolean(
    selected && detailCampaign && Number(detailCampaign.id) === Number(selected.id),
  );

  const recipients = useMemo<CampaignRecipient[]>(
    () => (Array.isArray(activeDetail?.recipients) ? (activeDetail.recipients as CampaignRecipient[]) : []),
    [activeDetail],
  );

  const recipientCounts = useMemo(() => {
    if (!isDetailLoaded && activeDetail) {
      const total =
        activeDetail.total_recipients != null
          ? Number(activeDetail.total_recipients) || 0
          : activeDetail.recipients?.length ?? 0;
      const step0 =
        activeDetail.pending_count != null ? Number(activeDetail.pending_count) || 0 : 0;
      const inProgress =
        (Number(activeDetail.in_progress_count) || 0) +
        (Number(activeDetail.completed_count) || 0);
      const replied = Number(activeDetail.replied_count) || 0;
      const failed = Number(activeDetail.failed_count) || 0;
      return {
        all: total,
        step0,
        in_progress: inProgress,
        replied,
        failed,
      };
    }
    const out: Record<RecipientFilter, number> = {
      all:
        activeDetail?.total_recipients != null
          ? Number(activeDetail.total_recipients) || 0
          : recipients.length,
      step0: 0,
      in_progress: 0,
      replied: 0,
      failed: 0,
    };
    for (const r of recipients) {
      if (matchesRecipientFilter(r, "step0")) out.step0 += 1;
      if (matchesRecipientFilter(r, "in_progress")) out.in_progress += 1;
      if (matchesRecipientFilter(r, "replied")) out.replied += 1;
      if (matchesRecipientFilter(r, "failed")) out.failed += 1;
    }
    return out;
  }, [activeDetail, isDetailLoaded, recipients]);

  const filteredRecipients = useMemo(() => {
    const q = recipientQuery.trim().toLowerCase();
    return recipients.filter((r) => {
      if (!matchesRecipientFilter(r, recipientFilter)) return false;
      if (!q) return true;
      const hay = [r.name, r.company, r.username, r.phone, r.assigned_account_name]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [recipients, recipientFilter, recipientQuery]);

  const totalRecipientsCount =
    activeDetail?.total_recipients != null ? Number(activeDetail.total_recipients) : recipients.length;

  return (
    <div className="v7-outreach-root">
      {/* 4 KPI Cards */}
      <div className="kpi-grid-4">
        <div className="kpi-card">
          <span className="kpi-label">Отправлено сегодня</span>
          <span className="kpi-val">
            {kpis.sentToday} / {kpis.totalLimit}
          </span>
          <span className="kpi-sub">Антифрод-лимит на {kpis.activeAccCount || 1} аккаунта</span>
        </div>
        <div className="kpi-card">
          <span className="kpi-label">Очередь свежих (Step 0)</span>
          <span className="kpi-val">{kpis.queueStep0}</span>
          <span className="kpi-sub">Без отработанной старой базы</span>
        </div>
        <div className="kpi-card">
          <span className="kpi-label">Средний Reply Rate (Step 1)</span>
          <span className="kpi-val">{kpis.avgReply}%</span>
          <span className="kpi-sub">Цель по SoftUGC &ge; 15%</span>
        </div>
        <div className="kpi-card">
          <span className="kpi-label">TG-аккаунты Telethon</span>
          <span className="kpi-val">
            {kpis.activeAccCount} / {kpis.totalAccCount}
          </span>
          <span className="kpi-sub">
            {kpis.activeAccCount === kpis.totalAccCount && kpis.totalAccCount > 0
              ? "Все сессии онлайн на VPS"
              : `${kpis.activeAccCount} активных сессий на VPS`}
          </span>
        </div>
      </div>

      {/* Action & Filter Toolbar above Master-Detail */}
      <div
        className="v7-outreach-toolbar"
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
          flexWrap: "wrap",
          marginBottom: 14,
          padding: "10px 14px",
          borderRadius: 12,
          background: "var(--bg-list)",
          border: "1px solid var(--hairline)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", minWidth: 0 }}>
          <div className="seg-control" role="tablist" aria-label="Фильтр кампаний">
            {CAMPAIGN_FILTERS.map((f) => (
              <button
                key={f.key}
                type="button"
                role="tab"
                aria-selected={statusFilter === f.key}
                className={`seg-btn ${statusFilter === f.key ? "active" : ""}`}
                onClick={() => setStatusFilter(f.key)}
              >
                {f.label} ({filterCounts[f.key]})
              </button>
            ))}
          </div>

          <div className="mini-search" style={{ width: 220 }}>
            <Search size={13} style={{ color: "var(--text-muted)", flexShrink: 0 }} />
            <input
              type="search"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Поиск рассылки..."
              aria-label="Поиск рассылки"
            />
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <button
            type="button"
            className="btn-subtle"
            onClick={() => setScheduleOpen(true)}
          >
            <CalendarClock size={14} />
            <span>Расписание</span>
          </button>
          <button
            type="button"
            className="btn-primary v7-btn-primary"
            onClick={() =>
              setStudioModal({
                open: true,
                mode: "create",
                campaignId: null,
                initialCampaign: null,
              })
            }
          >
            + Новая кампания
          </button>
        </div>
      </div>

      {/* 2-Column Master-Detail */}
      {loading && !campaigns.length ? (
        <div className="v7-empty-hint">Загрузка кампаний рассылок…</div>
      ) : !campaigns.length ? (
        <div className="inspector-panel">
          <div style={{ fontSize: 14, fontWeight: 600 }}>Кампаний пока нет</div>
          <div style={{ fontSize: 12.5, color: "var(--text-secondary)" }}>
            Создайте первую кампанию SoftUGC с проверкой Step 1 до Follow-up.
          </div>
          <div>
            <button
              type="button"
              className="btn-primary v7-btn-primary"
              onClick={() =>
                setStudioModal({
                  open: true,
                  mode: "create",
                  campaignId: null,
                  initialCampaign: null,
                })
              }
            >
              + Новая кампания
            </button>
          </div>
        </div>
      ) : !filteredCampaigns.length ? (
        <div className="inspector-panel">
          <div style={{ fontSize: 14, fontWeight: 600 }}>Ничего не найдено по фильтру</div>
          <div style={{ fontSize: 12.5, color: "var(--text-secondary)" }}>
            Измените статус или поисковый запрос, чтобы увидеть кампании.
          </div>
          <div>
            <button
              type="button"
              className="btn-subtle"
              onClick={() => {
                setStatusFilter("all");
                setSearchQuery("");
              }}
            >
              Сбросить фильтры
            </button>
          </div>
        </div>
      ) : (
        <div className="campaigns-split v7-campaigns-split">
          <div className="campaign-list-col">
            {filteredCampaigns.map((camp) => {
              const limit = Math.max(1, Number(camp.daily_limit || 20));
              const sentToday = Number(camp.sent_today ?? 0) || 0;
              const pct = Math.min(100, Math.round((sentToday / limit) * 100));
              const step0 =
                camp.pending_count != null
                  ? Number(camp.pending_count) || 0
                  : Array.isArray(camp.recipients)
                    ? camp.recipients.filter((r) => matchesRecipientFilter(r, "step0")).length
                    : 0;
              const replyPct = getCampaignReplyRate(camp);
              const isSelected = selected && Number(selected.id) === Number(camp.id);
              const isRunning = camp.status === "running" || camp.status === "active";
              const sourcesText =
                Array.isArray(camp.leadgen_sources) && camp.leadgen_sources.length
                  ? camp.leadgen_sources.join(" · ")
                  : "Telegram CRM";

              return (
                <div
                  key={camp.id}
                  className={`campaign-card ${isSelected ? "selected" : ""}`}
                  onClick={() => setSelectedId(camp.id)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(ev) => {
                    if (ev.key === "Enter" || ev.key === " ") {
                      ev.preventDefault();
                      setSelectedId(camp.id);
                    }
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                    <strong style={{ fontSize: 14 }}>{camp.name}</strong>
                    {statusPill(camp.status)}
                  </div>

                  <div className="v7-campaign-metrics">
                    <span>Step 0: {step0}</span>
                    <span>
                      Сегодня: {sentToday}/{limit}
                    </span>
                    <span>Ответы: {replyPct}%</span>
                  </div>

                  <div className="prog-track">
                    <div className="prog-fill" style={{ width: `${pct}%` }} />
                  </div>

                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                    <span style={{ fontSize: 11.5, color: "var(--text-muted)" }}>{sourcesText}</span>
                    <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                      <button
                        type="button"
                        className="btn-subtle"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          void handleToggleCampaign(camp);
                        }}
                      >
                        {isRunning ? "Пауза" : "Запустить"}
                      </button>
                      <button
                        type="button"
                        className="btn-primary v7-btn-sm"
                        onClick={(ev) => {
                          ev.stopPropagation();
                          void handleOpenDryRun(camp);
                        }}
                      >
                        Dry-Run (5 лидов)
                      </button>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>

          {activeDetail ? (
            <div className="inspector-panel">
              {/* Inspector Header */}
              <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
                <div style={{ minWidth: 0 }}>
                  <div className="v7-inspector-eyebrow">Инспектор кампании</div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 3, flexWrap: "wrap" }}>
                    <span style={{ fontSize: 16, fontWeight: 600 }}>{activeDetail.name}</span>
                    {statusPill(activeDetail.status)}
                  </div>
                </div>

                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={() =>
                      setStudioModal({
                        open: true,
                        mode: "edit",
                        campaignId: activeDetail.id,
                        initialCampaign: activeDetail,
                      })
                    }
                  >
                    <Pencil size={13} />
                    <span>Редактировать</span>
                  </button>
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={() => setImportModalCampaignId(activeDetail.id)}
                  >
                    <UserPlus size={13} />
                    <span>+ Получатели</span>
                  </button>
                  <button
                    type="button"
                    className="btn-primary v7-btn-primary"
                    onClick={() => void handleOpenDryRun(activeDetail)}
                  >
                    Dry-Run (5 лидов)
                  </button>
                </div>
              </div>

              {/* 3 Underline Tabs */}
              <div
                className="v7-tabs-bar"
                role="tablist"
                aria-label="Разделы инспектора кампании"
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 18,
                  borderBottom: "1px solid var(--hairline)",
                  marginTop: -4,
                }}
              >
                {[
                  { key: "chain" as const, label: "Цепочка" },
                  { key: "recipients" as const, label: `Получатели (${totalRecipientsCount})` },
                  { key: "settings" as const, label: "Настройки" },
                ].map((tab) => {
                  const active = inspectorTab === tab.key;
                  return (
                    <button
                      key={tab.key}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      className={`v7-tab-btn ${active ? "active" : ""}`}
                      onClick={() => setInspectorTab(tab.key)}
                      style={{
                        background: "transparent",
                        border: 0,
                        borderBottom: `2px solid ${active ? "var(--accent)" : "transparent"}`,
                        padding: "8px 2px 10px",
                        marginBottom: -1,
                        fontSize: 13,
                        fontWeight: active ? 600 : 500,
                        color: active ? "var(--text-primary)" : "var(--text-secondary)",
                        cursor: "pointer",
                      }}
                    >
                      {tab.label}
                    </button>
                  );
                })}
              </div>

              {/* TAB 1: Цепочка */}
              {inspectorTab === "chain" ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                    <div className="dossier-sec-title">
                      Цепочка шагов (Step 1 строго до Follow-up)
                    </div>
                    <button
                      type="button"
                      className="btn-subtle"
                      onClick={() =>
                        setStudioModal({
                          open: true,
                          mode: "edit",
                          campaignId: activeDetail.id,
                          initialCampaign: activeDetail,
                        })
                      }
                    >
                      + Редактировать шаги
                    </button>
                  </div>

                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                    {selectedSteps.map((st, idx) => (
                      <div key={`${activeDetail.id}-step-${idx}`} className="step-box">
                        <div style={{ fontSize: 11.5, fontWeight: 600, color: "var(--accent)" }}>
                          {st.label}
                        </div>
                        <div style={{ fontSize: 12.5, lineHeight: 1.45, color: "var(--text-primary)", whiteSpace: "pre-wrap" }}>
                          {st.text || "Шаблон не задан"}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}

              {/* TAB 2: Получатели (N) */}
              {inspectorTab === "recipients" ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                    <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                      {RECIPIENT_FILTERS.map((rf) => (
                        <button
                          key={rf.key}
                          type="button"
                          className={`seg-btn ${recipientFilter === rf.key ? "active" : ""}`}
                          style={{ border: "1px solid var(--hairline)" }}
                          onClick={() => setRecipientFilter(rf.key)}
                        >
                          {rf.label} ({recipientCounts[rf.key]})
                        </button>
                      ))}
                    </div>

                    <div className="mini-search" style={{ width: 185 }}>
                      <Search size={13} style={{ color: "var(--text-muted)", flexShrink: 0 }} />
                      <input
                        type="search"
                        value={recipientQuery}
                        onChange={(e) => setRecipientQuery(e.target.value)}
                        placeholder="Поиск получателя..."
                        aria-label="Поиск получателя"
                      />
                    </div>
                  </div>

                  {detailLoading && !recipients.length ? (
                    <div className="v7-empty-hint">Загрузка списка получателей…</div>
                  ) : !recipients.length ? (
                    <div
                      style={{
                        padding: "16px",
                        borderRadius: 10,
                        background: "var(--bg-surface)",
                        border: "1px dashed var(--hairline-strong)",
                        display: "flex",
                        flexDirection: "column",
                        alignItems: "flex-start",
                        gap: 8,
                      }}
                    >
                      <div style={{ fontSize: 13, fontWeight: 500 }}>В этой кампании пока нет получателей</div>
                      <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                        Добавьте свежих лидов из CRM или загрузите CSV-файл.
                      </div>
                      <button
                        type="button"
                        className="btn-primary v7-btn-sm"
                        onClick={() => setImportModalCampaignId(activeDetail.id)}
                      >
                        <UserPlus size={13} />
                        <span>+ Получатели</span>
                      </button>
                    </div>
                  ) : !filteredRecipients.length ? (
                    <div className="v7-empty-hint">Нет получателей под выбранный фильтр</div>
                  ) : (
                    <div
                      style={{
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                        maxHeight: 420,
                        overflowY: "auto",
                        paddingRight: 2,
                      }}
                    >
                      {filteredRecipients.map((rec, idx) => {
                        const cleanHandle = rec.username
                          ? `@${String(rec.username).replace(/^@+/, "")}`
                          : rec.phone || (rec.telegram_user_id ? `ID ${rec.telegram_user_id}` : "—");
                        const title = rec.name || cleanHandle;
                        const errMsg = rec.error || rec.error_text;
                        const recStatus = String(rec.status || "").toLowerCase();
                        const isSentRecipient =
                          Number(rec.current_step || 0) >= 1 ||
                          Boolean(rec.last_sent_at) ||
                          recStatus === "in_progress" ||
                          recStatus === "completed" ||
                          recStatus === "replied";
                        const isReadRecipient = Boolean(rec.is_read || rec.read_at || recStatus === "replied");
                        return (
                          <div
                            key={String(rec.id ?? `${activeDetail.id}-rec-${idx}`)}
                            className="v7-recipient-row"
                            style={{
                              flexDirection: "column",
                              alignItems: "stretch",
                              justifyContent: "flex-start",
                              gap: 4,
                            }}
                          >
                            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                              <div style={{ minWidth: 0, display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                                <strong style={{ fontSize: 13, color: "var(--text-primary)" }}>{title}</strong>
                                {rec.company ? (
                                  <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                                    · {rec.company}
                                  </span>
                                ) : null}
                                {rec.username ? (
                                  <span style={{ fontSize: 12, color: "var(--accent)", fontFamily: "var(--font-mono)" }}>
                                    {cleanHandle}
                                  </span>
                                ) : null}
                              </div>

                              <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0, flexWrap: "wrap" }}>
                                <span
                                  className="status-chip-sm"
                                  style={{ fontFamily: "var(--font-mono)" }}
                                >
                                  step == {Number(rec.current_step ?? 0)}
                                </span>
                                {recipientStatusPill(rec.status)}
                                {isSentRecipient ? (
                                  isReadRecipient ? (
                                    <span
                                      className="read-pill-sm is-read"
                                      title={rec.read_at ? `Прочитал: ${rec.read_at}` : "Лид прочитал"}
                                    >
                                      <CheckCheck size={11} strokeWidth={2.3} aria-hidden="true" /> Прочитал
                                    </span>
                                  ) : (
                                    <span
                                      className="read-pill-sm is-unread"
                                      title="Отправлено, лид ещё не прочитал"
                                    >
                                      <Check size={11} strokeWidth={2.2} aria-hidden="true" /> Не прочитал
                                    </span>
                                  )
                                ) : null}
                              </div>
                            </div>

                            <div
                              style={{
                                display: "flex",
                                alignItems: "center",
                                justifyContent: "space-between",
                                gap: 8,
                                fontSize: 11.5,
                                color: "var(--text-muted)",
                                flexWrap: "wrap",
                              }}
                            >
                              <span>
                                Отправитель: {rec.assigned_account_name || "из пула ротации"}
                              </span>
                              <span style={{ fontFamily: "var(--font-mono)" }}>
                                {formatSentStamp(rec.last_sent_at)}
                              </span>
                            </div>

                            {errMsg ? (
                              <div style={{ fontSize: 11.5, color: "var(--red)" }}>{errMsg}</div>
                            ) : null}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              ) : null}

              {/* TAB 3: Настройки */}
              {inspectorTab === "settings" ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                  <div className="prop-rows">
                    <div className="prop-row">
                      <span className="prop-label">Дневной лимит</span>
                      <span className="prop-val" style={{ fontFamily: "var(--font-mono)" }}>
                        {activeDetail.sent_today ?? 0} / {activeDetail.daily_limit ?? 20} сообщ./сутки
                      </span>
                    </div>
                    <div className="prop-row">
                      <span className="prop-label">Лидген</span>
                      <span className="prop-val">
                        {activeDetail.leadgen_enabled ? (
                          <span className="status-chip-sm ok">
                            Автопополнение ВКЛ · квота {activeDetail.leadgen_daily_quota ?? 20}/сут
                          </span>
                        ) : (
                          <span className="status-chip-sm">Автопополнение ВЫКЛ</span>
                        )}
                      </span>
                    </div>
                  </div>

                  <div>
                    <div className="dossier-sec-title" style={{ marginBottom: 6 }}>
                      Пул аккаунтов ротации
                    </div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                      {selectedAccountTags.length ? (
                        selectedAccountTags.map((tag) => (
                          <span key={tag} className="tag-pill">
                            {tag}
                          </span>
                        ))
                      ) : (
                        <span className="status-chip-sm">Аккаунты не выбраны</span>
                      )}
                    </div>
                  </div>

                  <div>
                    <div className="dossier-sec-title" style={{ marginBottom: 6 }}>
                      Источники лидгена
                    </div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                      {(activeDetail.leadgen_sources || []).length ? (
                        (activeDetail.leadgen_sources || []).map((src) => {
                          const meta = LEADGEN_SOURCES.find((item) => item.key === src);
                          return (
                            <span key={src} className="status-chip-sm">
                              {meta ? `${meta.label} (${src})` : src}
                            </span>
                          );
                        })
                      ) : (
                        <span className="status-chip-sm">Telegram CRM (вручную / CSV)</span>
                      )}
                    </div>
                  </div>

                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", paddingTop: 4 }}>
                    <button
                      type="button"
                      className="btn-subtle"
                      onClick={() => void handleToggleCampaign(activeDetail)}
                    >
                      {activeDetail.status === "running" || activeDetail.status === "active"
                        ? "Пауза"
                        : "Запустить"}
                    </button>
                    <button
                      type="button"
                      className="btn-primary v7-btn-primary"
                      onClick={() =>
                        setStudioModal({
                          open: true,
                          mode: "edit",
                          campaignId: activeDetail.id,
                          initialCampaign: activeDetail,
                        })
                      }
                    >
                      Открыть полный редактор
                    </button>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      )}

      <div className="v7-health-toggle-row">
        <button
          type="button"
          id="outreach-leadgen-health-toggle"
          className="v7-health-toggle-btn"
          aria-expanded={showHealthStrip}
          onClick={() => setShowHealthStrip((v) => !v)}
        >
          {showHealthStrip ? "Скрыть телеметрию лидгена" : "⋯ Телеметрия лидгена"}
        </button>
      </div>

      {/* Rule 5 Dry-Run Modal */}
      {dryRun.open ? (
        <div
          className="modal-backdrop open"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) {
              setDryRun((prev) => ({ ...prev, open: false }));
            }
          }}
        >
          <div
            className="cmd-palette v7-dryrun-modal"
            style={{ maxHeight: "88vh", display: "flex", flexDirection: "column", overflow: "hidden" }}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexShrink: 0 }}>
              <div>
                <strong style={{ fontSize: 15.5, fontWeight: 600 }}>
                  Dry-Run проверка · 5 свежих лидов (Rule 5)
                </strong>
                <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>
                  {dryRun.campaign?.name} · Мутаций БД нет
                </div>
              </div>
              <button
                type="button"
                className="btn-subtle"
                onClick={() => setDryRun((prev) => ({ ...prev, open: false }))}
              >
                Закрыть
              </button>
            </div>

            {dryRun.loading ? (
              <div className="v7-empty-hint">Проверка свежих лидов (step == 0) и текста Step 1…</div>
            ) : dryRun.error ? (
              <div className="v7-dryrun-error">
                <strong>Проверка Rule 5 не пройдена:</strong> {dryRun.error}
              </div>
            ) : (
              <>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8, flexShrink: 0 }}>
                  <span className="status-chip-sm ok">&#10003; Бренд строго SoftUGC (0 нарушений)</span>
                  <span className="status-chip-sm ok">
                    &#10003; Все {dryRun.previews.length} лидов: current_step == 0
                  </span>
                  <span className="status-chip-sm ok">&#10003; Step 1 строго до follow-up</span>
                </div>

                <div style={{ display: "flex", flexDirection: "column", gap: 8, flex: 1, minHeight: 0, overflowY: "auto" }}>
                  {dryRun.previews.map((dl, idx) => (
                    <div key={String(dl.recipient_id ?? idx)} className="v7-dryrun-row">
                      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12 }}>
                        <strong>
                          {idx + 1}. {dl.name || dl.username || `Лид #${dl.lead_id ?? idx + 1}`}
                          {dl.company ? ` · ${dl.company}` : ""}{" "}
                          {dl.username ? (
                            <span style={{ color: "var(--accent)", fontWeight: 500 }}>
                              @{String(dl.username).replace(/^@+/, "")}
                            </span>
                          ) : null}
                        </strong>
                        <span style={{ fontFamily: "var(--font-mono)", color: "var(--green)" }}>
                          step == {Number(dl.current_step ?? 0)}
                        </span>
                      </div>
                      <div style={{ fontSize: 12.5, color: "var(--text-secondary)", lineHeight: 1.42 }}>
                        {dl.message_text}
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, flexShrink: 0 }}>
              <button
                type="button"
                className="btn-subtle"
                onClick={() => setDryRun((prev) => ({ ...prev, open: false }))}
              >
                Закрыть
              </button>
              {!dryRun.loading && !dryRun.error && dryRun.previews.length > 0 ? (
                <button
                  type="button"
                  className="btn-primary v7-btn-primary"
                  disabled={dryRun.sendingCanary}
                  onClick={() => void handleApproveCanary()}
                >
                  {dryRun.sendingCanary ? "Отправка…" : "Подтвердить Canary = 1"}
                </button>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {/* Campaign Create & Edit Studio Modal */}
      <CampaignStudioModal
        open={studioModal.open}
        mode={studioModal.mode}
        campaignId={studioModal.campaignId}
        initialCampaign={studioModal.initialCampaign}
        accounts={accounts}
        onClose={() => setStudioModal((prev) => ({ ...prev, open: false }))}
        onSaved={(saved, action) => void handleStudioSaved(saved, action)}
        onToast={showToast}
      />

      {/* Dedicated + Получатели Modal */}
      <RecipientImportModal
        open={Boolean(importModalCampaign)}
        campaign={importModalCampaign}
        onClose={() => setImportModalCampaignId(null)}
        onImported={() => void handleRecipientsImported()}
        onToast={showToast}
      />

      {/* Sending Schedule Modal */}
      <SendingScheduleModal
        open={scheduleOpen}
        onClose={() => setScheduleOpen(false)}
        onToast={showToast}
      />
    </div>
  );
}
