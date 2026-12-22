import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw } from "lucide-react";
import {
  apiFetch,
  fetchAccountsApi,
  fetchEnrichmentBudgetSnapshot,
  fetchLeadgenDailyAnalytics,
  fetchLeadsApi,
  type EnrichmentBudgetSnapshot,
  type LeadgenDailyAnalyticsPayload,
} from "../api";
import type { AccountItem, LeadItem } from "../types";
import { accountDisplayHandle, formatMoney, isAccountDead, isLeadStatusClosed } from "../utils/format";
import {
  AnalyticsChartsStyles,
  ChannelsSourcesCard,
  DynamicsFlowCard,
  FunnelConversionCard,
  LeadgenDailyBreakdownSection,
  ReplyHeatmapCard,
  type ChannelsAndSourcesData,
  type DailyFlowPoint,
  type FunnelDropoffStep,
  type FunnelStepBar,
  type ReplyHeatmapData,
  type RevenueTimelinePoint,
} from "./AnalyticsChartsV7";

type AnalyticsPeriod = "7d" | "30d" | "90d" | "all";

const PERIOD_OPTIONS: Array<{ key: AnalyticsPeriod; label: string; caption: string }> = [
  { key: "7d", label: "7 дней", caption: "Последние 7 дней" },
  { key: "30d", label: "30 дней", caption: "Последние 30 дней" },
  { key: "90d", label: "90 дней", caption: "Последние 90 дней" },
  { key: "all", label: "Всё время", caption: "За всё время" },
];

interface AnalyticsFunnelStage {
  key: string;
  label?: string;
  count?: number;
  amount?: number;
}

interface AnalyticsCampaignItem {
  id: number;
  name: string;
  status: string;
  total_recipients?: number;
  sent?: number;
  sent_today?: number;
  read?: number;
  replied?: number;
  pending?: number;
  failed?: number;
  open_rate_pct?: number;
  reply_rate_pct?: number;
  converted_to_talking?: number;
  converted_to_won?: number;
}

interface AnalyticsAccountItem {
  id: number;
  handle?: string;
  telegram_username?: string | null;
  name?: string | null;
  phone?: string | null;
  provider?: string;
  status?: string;
  health?: string;
  is_dropped?: boolean;
  sent_today?: number;
  daily_limit?: number;
  utilization_pct?: number;
  dialogs_count?: number;
  replies_count?: number;
  campaign_sent_count?: number;
  campaign_replied_count?: number;
  reply_rate_pct?: number;
}

interface AnalyticsSummaryPayload {
  period?: string;
  funnel?: {
    total_leads?: number;
    active_leads?: number;
    won_leads?: number;
    lost_leads?: number;
    pipeline_value?: number;
    won_value?: number;
    lost_value?: number;
    total_value?: number;
    monthly_value?: number;
    win_rate_pct?: number;
    closed_win_rate_pct?: number;
    stages?: AnalyticsFunnelStage[];
  };
  outreach?: {
    total_campaigns?: number;
    running_campaigns?: number;
    sent?: number;
    read?: number;
    open_rate_pct?: number;
    replied?: number;
    pending?: number;
    reply_rate_pct?: number;
    converted_to_talking?: number;
    converted_to_won?: number;
    campaigns?: AnalyticsCampaignItem[];
  };
  accounts?: {
    total_accounts?: number;
    connected_accounts?: number;
    healthy_accounts?: number;
    dropped_accounts_count?: number;
    sent_today?: number;
    daily_limit?: number;
    pool_utilization_pct?: number;
    utilization_pct?: number;
    items?: AnalyticsAccountItem[];
  };
  charts?: {
    daily_flow?: DailyFlowPoint[];
    revenue_timeline?: RevenueTimelinePoint[];
    funnel_dropoff?: FunnelDropoffStep[];
    channels_and_sources?: ChannelsAndSourcesData;
    reply_heatmap?: ReplyHeatmapData;
  };
  monthly_value?: number;
  win_rate_pct?: number;
}

function pctLabel(num: number, den: number): string {
  if (den <= 0 || num <= 0) return "0%";
  const val = (num / den) * 100;
  return `${val.toFixed(1).replace(/\.0$/, "")}%`;
}

function campaignStatusMeta(status: string): { label: string; cls: string } {
  const st = String(status || "draft").toLowerCase();
  if (st === "running" || st === "active") return { label: "Активна", cls: "ok" };
  if (st === "paused") return { label: "На паузе", cls: "warn" };
  if (st === "completed") return { label: "Завершена", cls: "" };
  return { label: "Черновик", cls: "" };
}

function formatUsd(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return "—";
  return `$${Number(val).toFixed(2)}`;
}

export function AnalyticsV7() {
  const [period, setPeriod] = useState<AnalyticsPeriod>("30d");
  const [summary, setSummary] = useState<AnalyticsSummaryPayload | null>(null);
  const [leadgenDaily, setLeadgenDaily] = useState<LeadgenDailyAnalyticsPayload | null>(null);
  const [liveBudget, setLiveBudget] = useState<EnrichmentBudgetSnapshot | null>(null);
  const [leads, setLeads] = useState<LeadItem[]>([]);
  const [accounts, setAccounts] = useState<AccountItem[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const reqSeqRef = useRef<number>(0);
  const liveBudgetInFlightRef = useRef<boolean>(false);
  const lastLiveBudgetTsRef = useRef<number>(0);

  const refreshLiveBudget = useCallback(async (force = false) => {
    const isAnalyticsActive =
      document.querySelector(".workspace")?.getAttribute("data-active-sheet") === "analytics";
    if (!force && !isAnalyticsActive) return;
    if (liveBudgetInFlightRef.current) return;
    if (!force && Date.now() - lastLiveBudgetTsRef.current < 60_000) return;

    liveBudgetInFlightRef.current = true;
    try {
      const budgetRes = await fetchEnrichmentBudgetSnapshot(force);
      if (budgetRes) {
        setLiveBudget(budgetRes);
        lastLiveBudgetTsRef.current = Date.now();
      }
    } catch {
      /* keep SQLite balance snapshot on transient error */
    } finally {
      liveBudgetInFlightRef.current = false;
    }
  }, []);

  const loadData = useCallback(
    async (targetPeriod: AnalyticsPeriod, isManual = false) => {
      const seq = ++reqSeqRef.current;
      if (isManual) setRefreshing(true);
      else setLoading(true);
      try {
        // Live Treg/Monid balance check runs non-blocking and only while Analytics sheet is active
        void refreshLiveBudget(isManual);

        const [sumRes, dailyRes, leadsRes, accsRes] = await Promise.all([
          apiFetch<AnalyticsSummaryPayload>(
            `/api/analytics/summary?period=${targetPeriod}${isManual ? "&fresh=1" : ""}`,
          ),
          fetchLeadgenDailyAnalytics(targetPeriod).catch(() => null),
          fetchLeadsApi().catch(() => []),
          fetchAccountsApi().catch(() => []),
        ]);
        if (seq !== reqSeqRef.current) return;
        setSummary(sumRes || null);
        setLeadgenDaily(dailyRes || null);
        setLeads(Array.isArray(leadsRes) ? leadsRes : []);
        setAccounts(Array.isArray(accsRes) ? accsRes : []);
      } catch {
        /* keep prior state on transient error */
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [refreshLiveBudget],
  );

  useEffect(() => {
    void loadData(period);
  }, [loadData, period]);

  useEffect(() => {
    const ws = document.querySelector(".workspace");
    if (!ws) return;
    if (ws.getAttribute("data-active-sheet") === "analytics") {
      void refreshLiveBudget(false);
    }
    const obs = new MutationObserver(() => {
      if (ws.getAttribute("data-active-sheet") === "analytics") {
        void refreshLiveBudget(false);
      }
    });
    obs.observe(ws, { attributes: true, attributeFilter: ["data-active-sheet"] });
    return () => obs.disconnect();
  }, [refreshLiveBudget]);

  useEffect(() => {
    const onForceRefresh = () => {
      void loadData(period, true);
    };
    const onPassiveLeadsRefresh = () => {
      void loadData(period, false);
    };
    window.addEventListener("softugc:analytics-updated", onForceRefresh);
    window.addEventListener("softugc:leads-updated", onPassiveLeadsRefresh);
    return () => {
      window.removeEventListener("softugc:analytics-updated", onForceRefresh);
      window.removeEventListener("softugc:leads-updated", onPassiveLeadsRefresh);
    };
  }, [loadData, period]);

  const funnel = summary?.funnel || {};
  const outreach = summary?.outreach || {};
  const accSummary = summary?.accounts || {};
  const charts = summary?.charts;

  const periodOption = PERIOD_OPTIONS.find((p) => p.key === period) || PERIOD_OPTIONS[1];

  const pipelineVal = Number(funnel.pipeline_value ?? 0);
  const wonVal = Number(funnel.won_value ?? 0);
  const monthlyVal = Number(funnel.monthly_value ?? summary?.monthly_value ?? 0);
  const activeLeadsCount = Number(
    funnel.active_leads ??
    leads.filter((l) => !isLeadStatusClosed(l.status, l.airtable_status)).length,
  );
  const wonLeadsCount = Number(
    funnel.won_leads ?? leads.filter((l) => l.status === "won").length,
  );
  const winRatePct = Math.round(Number(funnel.win_rate_pct ?? summary?.win_rate_pct ?? 0) * 10) / 10;

  const sentCount = Math.max(0, Number(outreach.sent ?? 0));
  const repliedCount = Math.max(0, Number(outreach.replied ?? 0));
  const replyRatePct = Math.round(Number(outreach.reply_rate_pct ?? 0) * 10) / 10;

  // Daily Leadgen Spend, Leads Found, and Unread Replies
  const spendToday = Number(liveBudget?.spent_usd ?? leadgenDaily?.spend_today_usd ?? 0);
  const spendPeriod = Number(leadgenDaily?.spend_period_usd ?? spendToday);
  const dailyCap = Math.max(
    0,
    Number(liveBudget?.daily_cap_usd ?? leadgenDaily?.daily_cap_usd ?? 5),
  );
  const capPct = dailyCap > 0 ? Math.min(100, Math.round((spendToday / dailyCap) * 100)) : 0;
  const tregBal = liveBudget?.treg_balance_usd ?? leadgenDaily?.balances?.treg_usd ?? null;
  const monidBal = liveBudget?.monid_balance_usd ?? leadgenDaily?.balances?.monid_usd ?? null;
  const paidAllowed =
    liveBudget?.paid_allowed ?? leadgenDaily?.balances?.paid_allowed ?? true;
  const stopReason =
    String(liveBudget?.stop_reason || leadgenDaily?.balances?.stop_reason || "").trim();
  const cplPeriod = leadgenDaily?.cpl_period_usd ?? null;
  const byProviderPeriod = leadgenDaily?.by_provider_period ?? [];
  const byEndpointPeriod = leadgenDaily?.by_endpoint_period ?? [];
  const tregSpendPeriod = Number(
    byProviderPeriod.find((p) => p.provider === "treg")?.cost_usd ?? 0,
  );
  const monidSpendPeriod = Number(
    byProviderPeriod.find((p) => p.provider === "monid")?.cost_usd ?? 0,
  );
  const searchCallsPeriod = Number(leadgenDaily?.search_calls_period ?? 0);
  const searchHitsPeriod = Number(leadgenDaily?.search_hits_period ?? 0);
  const avgSpendPerActiveDay = Number(leadgenDaily?.avg_spend_per_active_day_usd ?? 0);
  const activeSpendDays = Number(leadgenDaily?.active_spend_days_period ?? 0);
  const avgLeadsPerActiveDay = Number(leadgenDaily?.avg_leads_per_active_day ?? 0);
  const lastActiveDay = leadgenDaily?.last_active_day ?? null;
  const leadsToday = Number(leadgenDaily?.leads_today ?? 0);
  const leadsTodayTg = Number(leadgenDaily?.leads_today_tg_ready ?? 0);
  const leadsPeriod = Number(leadgenDaily?.leads_period ?? 0);
  const leadsPeriodTg = Number(leadgenDaily?.leads_period_tg_ready ?? 0);
  const totalLeadsCrm = Number(
    leadgenDaily?.total_leads_crm ?? funnel.total_leads ?? leads.length,
  );
  const repliesToday = Number(leadgenDaily?.replies_today ?? 0);
  const repliesPeriod = Number(leadgenDaily?.replies_period ?? repliedCount);
  const unreadWaitingCount = Number(leadgenDaily?.unread_waiting_count ?? 0);

  const openUnreadWaitingInbox = useCallback(() => {
    window.__CRM_BRIDGE__?.switchSheet?.("inbox");
    window.requestAnimationFrame(() => {
      const waitingTab = document.querySelector<HTMLButtonElement>(
        '#s04 [data-filter="awaiting_reply"]',
      );
      if (waitingTab && waitingTab.getAttribute("aria-selected") !== "true") {
        waitingTab.click();
      }
    });
  }, []);

  const totalAccountsCount = Number(accSummary.total_accounts ?? accounts.length);
  const healthyAccountsCount = Number(
    accSummary.healthy_accounts ?? accounts.filter((a) => !isAccountDead(a)).length,
  );
  const droppedAccountsCount = Number(
    accSummary.dropped_accounts_count ?? Math.max(0, totalAccountsCount - healthyAccountsCount),
  );
  const poolSentToday = Number(
    accSummary.sent_today ?? accounts.reduce((s, a) => s + Number(a.sent_today || 0), 0),
  );
  const poolDailyLimit = Number(
    accSummary.daily_limit ?? accounts.reduce((s, a) => s + Number(a.daily_limit || 20), 0),
  );
  const poolUtilPct =
    accSummary.pool_utilization_pct != null
      ? Math.round(Number(accSummary.pool_utilization_pct) * 10) / 10
      : poolDailyLimit > 0
        ? Math.min(100, Math.round((poolSentToday / poolDailyLimit) * 1000) / 10)
        : 0;

  const periodDealsCount = totalLeadsCrm;

  // Monotonic 5-step conversion funnel grounded in real backend counts
  const funnelRows: FunnelStepBar[] = useMemo(() => {
    const step1Sent = sentCount;
    const rawReplied = repliedCount;
    const replied = step1Sent > 0 ? Math.min(step1Sent, rawReplied) : rawReplied;

    const videosLeads = leads.filter(
      (l) =>
        !isLeadStatusClosed(l.status, l.airtable_status) &&
        (l.video_status === "videos_sent" ||
          l.video_status === "videos_silent_24h" ||
          Boolean(l.videos_sent_at)),
    ).length;
    const rawVideos = Math.max(videosLeads, Number(outreach.converted_to_talking ?? 0));
    const videosSent = replied > 0 ? Math.min(replied, rawVideos) : Math.min(step1Sent || rawVideos, rawVideos);

    const callStageCount = leads.filter(
      (l) =>
        l.status === "won" ||
        (!isLeadStatusClosed(l.status, l.airtable_status) &&
          (l.status === "call_scheduled" || Boolean(l.call_at))),
    ).length;
    const callsScheduled =
      videosSent > 0 ? Math.min(videosSent, callStageCount) : Math.min(replied || callStageCount, callStageCount);

    const wonCount =
      callsScheduled > 0
        ? Math.min(callsScheduled, wonLeadsCount)
        : Math.min(replied || wonLeadsCount, wonLeadsCount);

    const base = Math.max(1, step1Sent, replied, videosSent, callsScheduled, wonCount);

    const barWidth = (val: number, prevWidth: number): number => {
      if (val <= 0) return 0;
      const proportional = Math.round((val / base) * 100);
      return Math.min(prevWidth, Math.max(4, proportional));
    };

    const w1 = step1Sent > 0 ? 100 : 0;
    const w2 = barWidth(replied, w1 || 100);
    const w3 = barWidth(videosSent, w2 || 100);
    const w4 = barWidth(callsScheduled, w3 || 100);
    const w5 = barWidth(wonCount, w4 || 100);

    return [
      {
        label: "Step 1 отправлено",
        val: step1Sent,
        sub: "База первого касания",
        stepPctLabel: step1Sent > 0 ? "100%" : "0%",
        barPct: w1,
        color: "#1E7CF5",
      },
      {
        label: "Ответ лида",
        val: replied,
        sub: `${pctLabel(replied, step1Sent)} от Step 1`,
        stepPctLabel: pctLabel(replied, step1Sent),
        barPct: w2,
        color: "#38BDF8",
      },
      {
        label: "Тестовые видосы",
        val: videosSent,
        sub: `${pctLabel(videosSent, step1Sent)} от Step 1`,
        stepPctLabel: pctLabel(videosSent, replied),
        barPct: w3,
        color: "#818CF8",
      },
      {
        label: "Созвон",
        val: callsScheduled,
        sub: `${pctLabel(callsScheduled, step1Sent)} от Step 1`,
        stepPctLabel: pctLabel(callsScheduled, videosSent),
        barPct: w4,
        color: "#E5B842",
      },
      {
        label: "Выигран",
        val: wonCount,
        sub: `${pctLabel(wonCount, step1Sent)} от Step 1`,
        stepPctLabel: pctLabel(wonCount, callsScheduled),
        barPct: w5,
        color: "#30D158",
      },
    ];
  }, [sentCount, repliedCount, outreach.converted_to_talking, leads, wonLeadsCount]);

  const accountRows = useMemo(() => {
    const items = accSummary.items;
    if (Array.isArray(items) && items.length) {
      return items.map((acc) => {
        const step1 = Number(acc.campaign_sent_count ?? acc.sent_today ?? 0);
        const replies = Number(acc.campaign_replied_count ?? acc.replies_count ?? 0);
        const rate = step1 <= 0 ? 0 : Math.round(Number(acc.reply_rate_pct ?? 0) * 10) / 10;
        const sentToday = Number(acc.sent_today ?? 0);
        const dailyLimit = Math.max(1, Number(acc.daily_limit ?? 20));
        const quotaPct = Math.min(100, Math.round((sentToday / dailyLimit) * 100));
        const dropped = Boolean(acc.is_dropped) || acc.status !== "connected" || acc.health !== "active";
        return {
          id: acc.id,
          handle: acc.handle || accountDisplayHandle(acc as AccountItem),
          name: acc.name || acc.phone || "",
          sentToday,
          dailyLimit,
          quotaPct,
          step1,
          replies,
          rateLabel: step1 === 0 ? "0%" : `${rate}%`,
          dropped,
          healthLabel: dropped ? (acc.health === "unauthorized" ? "Нужен вход" : "Офлайн") : "Онлайн",
        };
      });
    }
    return accounts.map((acc) => {
      const dead = isAccountDead(acc);
      const sentToday = Number(acc.sent_today ?? 0);
      const dailyLimit = Math.max(1, Number(acc.daily_limit ?? 20));
      const quotaPct = Math.min(100, Math.round((sentToday / dailyLimit) * 100));
      return {
        id: acc.id,
        handle: accountDisplayHandle(acc),
        name: acc.telegram_name || acc.phone || "",
        sentToday,
        dailyLimit,
        quotaPct,
        step1: sentToday,
        replies: 0,
        rateLabel: "0%",
        dropped: dead,
        healthLabel: dead ? "Офлайн" : "Онлайн",
      };
    });
  }, [accSummary.items, accounts]);

  const campaignsList = Array.isArray(outreach.campaigns) ? outreach.campaigns : [];

  return (
    <div className="v7-subview-root">
      <AnalyticsChartsStyles />

      <header className="subview-header">
        <div className="subview-title-group">
          <h2 className="subview-title">Статистика и экономика SoftUGC</h2>
          <div className="subview-subtitle">
            Ежедневные траты на поиск лидов, приток в базу, отклики и воронка сделок ({periodOption.caption})
          </div>
        </div>
        <div className="subview-controls">
          <div className="v7-period-switch seg-control" role="tablist" aria-label="Период статистики">
            {PERIOD_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                role="tab"
                aria-selected={period === opt.key}
                className={`seg-btn ${period === opt.key ? "active" : ""}`}
                onClick={() => setPeriod(opt.key)}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="btn-subtle"
            disabled={refreshing}
            onClick={() => void loadData(period, true)}
            title="Обновить статистику"
          >
            <RefreshCw
              size={13}
              style={{
                animation: refreshing ? "v7-spin 0.9s linear infinite" : undefined,
              }}
              aria-hidden="true"
            />
            <span>Обновить</span>
          </button>
          <button
            type="button"
            className="btn-subtle"
            onClick={() => window.__CRM_BRIDGE__?.switchSheet?.("inbox")}
          >
            Во Входящие
          </button>
        </div>
      </header>

      <div className="subview-scroll">
        {/* Row 1: Founder Daily Pulse — Spend, Leads Today, Unread Replies, Pipeline & Money */}
        <div className="kpi-grid-4">
          <div className="kpi-card">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
              <span className="kpi-label">Расход на поиск лидов</span>
              {!paidAllowed || tregBal === 0 ? (
                <span className="status-chip-sm danger" title={stopReason || "Пополните баланс Treg/Monid"}>
                  Пауза по балансу
                </span>
              ) : avgSpendPerActiveDay > 0 ? (
                <span
                  className="status-chip-sm"
                  style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}
                  title={`Средний расход в активный день (${activeSpendDays} дн. за период)`}
                >
                  Ср. {formatUsd(avgSpendPerActiveDay)}/д
                </span>
              ) : null}
            </div>
            <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
              <span className="kpi-val">{formatUsd(spendToday)}</span>
              <span style={{ fontSize: 12, color: "var(--text-secondary)", fontWeight: 500 }}>
                сегодня
              </span>
            </div>
            <div className="v7-kpi-micro-track" title={`Суточный лимит: $${dailyCap.toFixed(0)}`}>
              <div
                className="v7-kpi-micro-fill"
                style={{
                  width: `${capPct}%`,
                  background: capPct >= 100 ? "var(--red)" : capPct >= 80 ? "var(--amber)" : "var(--accent)",
                }}
              />
            </div>
            <span className="kpi-sub">
              {periodOption.label}: {formatUsd(spendPeriod)} (Treg {formatUsd(tregSpendPeriod)} · Monid {formatUsd(monidSpendPeriod)})
            </span>
            <span className="kpi-sub">
              Лимит ${dailyCap.toFixed(0)}/д{cplPeriod != null ? ` · CPL ${formatUsd(cplPeriod)}` : ""}
              {spendToday === 0 && lastActiveDay
                ? ` · Посл. ${lastActiveDay.label}: ${formatUsd(lastActiveDay.spend_usd)}`
                : ""}
            </span>
            <span className="kpi-sub" style={{ fontFamily: "var(--font-mono)" }}>
              Остаток на балансах: Treg {formatUsd(tregBal)} · Monid {formatUsd(monidBal)}
            </span>
          </div>

          <div className="kpi-card">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
              <span className="kpi-label">Поиск и приток лидов</span>
              {avgLeadsPerActiveDay > 0 ? (
                <span
                  className="status-chip-sm"
                  style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}
                  title="Среднее число найденных лидов в активный день"
                >
                  Ср. {avgLeadsPerActiveDay}/д
                </span>
              ) : null}
            </div>
            <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
              <span className="kpi-val">+{leadsToday}</span>
              <span style={{ fontSize: 12, color: "var(--text-secondary)", fontWeight: 500 }}>
                сегодня · TG-готовых: {leadsTodayTg}
              </span>
            </div>
            <span className="kpi-sub">
              {periodOption.label}: {leadsPeriod} лидов (TG: {leadsPeriodTg} · {pctLabel(leadsPeriodTg, leadsPeriod)})
            </span>
            <span className="kpi-sub">
              Запросов поиска: {searchCallsPeriod.toLocaleString("ru-RU")} (хитов:{" "}
              {searchHitsPeriod.toLocaleString("ru-RU")}) · База: {totalLeadsCrm}
            </span>
          </div>

          <div className="kpi-card">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
              <span className="kpi-label">Отписали тебе</span>
              <span
                id="v7-analytics-kpi-reply-rate"
                data-testid="v7-analytics-kpi-reply-rate"
                className="status-chip-sm ok"
                style={{ fontFamily: "var(--font-mono)" }}
                title="Общий Reply Rate по отправленным рассылкам"
              >
                Reply {replyRatePct}%
              </span>
            </div>
            <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
              <span className="kpi-val" style={{ color: "var(--green)" }}>
                +{repliesToday}
              </span>
              <span style={{ fontSize: 12, color: "var(--text-secondary)", fontWeight: 500 }}>
                сегодня
              </span>
            </div>
            <span className="kpi-sub">
              {periodOption.label}: {repliesPeriod} уник. диалогов · Всего в рассылках: {repliedCount} из {sentCount}
            </span>
            <div>
              <button
                type="button"
                className={`status-chip-sm ${unreadWaitingCount > 0 ? "ok" : ""}`}
                style={{ cursor: "pointer", border: "1px solid var(--hairline-strong)" }}
                onClick={openUnreadWaitingInbox}
                title="Открыть непрочитанные диалоги во Входящих"
              >
                Непрочитано: {unreadWaitingCount} →
              </button>
            </div>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Воронка и деньги (CRM)</span>
            <div style={{ display: "flex", alignItems: "baseline", gap: 8, flexWrap: "wrap" }}>
              <span className="kpi-val" style={{ whiteSpace: "nowrap" }}>
                {formatMoney(pipelineVal)}
              </span>
              <span style={{ fontSize: 12, color: "var(--text-secondary)", fontWeight: 500 }}>
                в работе
              </span>
              {wonVal > 0 ? (
                <span className="status-chip-sm ok" style={{ whiteSpace: "nowrap" }}>
                  Won {formatMoney(wonVal)}
                </span>
              ) : null}
            </div>
            <span className="kpi-sub">
              MRR: {formatMoney(monthlyVal)}/мес · Активных: {activeLeadsCount} · Win {winRatePct}%
            </span>
            <span
              id="v7-analytics-kpi-pool"
              data-testid="v7-analytics-kpi-pool"
              className="kpi-sub"
            >
              TG-пул: {healthyAccountsCount} / {totalAccountsCount} · квота {poolSentToday}/{poolDailyLimit} ({poolUtilPct}%)
              {droppedAccountsCount > 0 ? ` · отключено: ${droppedAccountsCount}` : ""}
            </span>
          </div>
        </div>

        {/* Row 2: Interactive SVG Dynamics Chart + Monotonic 5-Step Funnel */}
        <div className="v7-analytics-grid-2">
          <DynamicsFlowCard
            dailyFlow={charts?.daily_flow ?? []}
            revenueTimeline={charts?.revenue_timeline ?? []}
            leadgenSeries={leadgenDaily?.daily_series ?? []}
            repliesPeriodUnique={repliesPeriod}
            periodLabel={periodOption.caption}
            loading={loading}
          />
          <FunnelConversionCard
            funnelRows={funnelRows}
            periodLabel="Вся история кампаний"
            loading={loading}
            periodDealsCount={periodDealsCount}
            winRatePct={winRatePct}
          />
        </div>

        {/* Row 2.5: Daily Spend/Search Ledger & Endpoint Breakdown */}
        <LeadgenDailyBreakdownSection
          dailySeries={leadgenDaily?.daily_series ?? []}
          byProviderPeriod={byProviderPeriod}
          byEndpointPeriod={byEndpointPeriod}
          spendPeriodUsd={spendPeriod}
          leadsPeriod={leadsPeriod}
          leadsPeriodTg={leadsPeriodTg}
          searchCallsPeriod={searchCallsPeriod}
          searchHitsPeriod={searchHitsPeriod}
          repliesPeriod={repliesPeriod}
          cplPeriodUsd={cplPeriod}
          dailyCapUsd={dailyCap}
          avgSpendPerActiveDayUsd={avgSpendPerActiveDay}
          avgLeadsPerActiveDay={avgLeadsPerActiveDay}
          tregBalanceUsd={tregBal}
          monidBalanceUsd={monidBal}
          periodLabel={periodOption.caption}
          loading={loading}
        />

        {/* Row 3: Channels & Sources + Reply Heatmap */}
        <div className="v7-analytics-grid-2">
          <ChannelsSourcesCard
            data={charts?.channels_and_sources}
            periodLabel={periodOption.caption}
            loading={loading}
          />
          <ReplyHeatmapCard
            heatmap={charts?.reply_heatmap}
            periodLabel={periodOption.caption}
            loading={loading}
          />
        </div>

        {loading && !summary ? (
          <div className="crm-table-wrap" style={{ padding: "18px", color: "var(--text-muted)", fontSize: 13 }}>
            Загрузка аналитики…
          </div>
        ) : (
          <>
        {/* Row 4A: Accounts Health Table */}
        <div className="crm-table-wrap" id="stats-accounts-health">
          <div
            style={{
              padding: "14px 18px",
              borderBottom: "1px solid var(--hairline)",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              flexWrap: "wrap",
            }}
          >
            <strong style={{ fontSize: 14 }}>Эффективность и квоты TG-аккаунтов</strong>
            <span className={`status-chip-sm ${droppedAccountsCount > 0 ? "warn" : "ok"}`}>
              Онлайн: {healthyAccountsCount} из {totalAccountsCount}
            </span>
          </div>
          <div style={{ overflowX: "auto" }}>
            <table className="crm-table">
              <thead>
                <tr>
                  <th>Аккаунт</th>
                  <th>Дневная квота</th>
                  <th>Step 1</th>
                  <th>Ответы</th>
                  <th>Reply %</th>
                  <th>Сессия</th>
                </tr>
              </thead>
              <tbody>
                {accountRows.length ? (
                  accountRows.map((acc) => (
                    <tr key={acc.id}>
                      <td>
                        <div style={{ fontFamily: "var(--font-mono)", fontWeight: 600 }}>{acc.handle}</div>
                        {acc.name && acc.name !== acc.handle ? (
                          <div style={{ fontSize: 11, color: "var(--text-muted)" }}>{acc.name}</div>
                        ) : null}
                      </td>
                      <td style={{ minWidth: 145 }}>
                        <div
                          style={{
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "space-between",
                            gap: 8,
                            fontSize: 11.5,
                            fontFamily: "var(--font-mono)",
                            fontVariantNumeric: "tabular-nums",
                            marginBottom: 4,
                          }}
                        >
                          <span>
                            {acc.sentToday} / {acc.dailyLimit}
                          </span>
                          <span style={{ color: "var(--text-muted)" }}>{acc.quotaPct}%</span>
                        </div>
                        <div className="prog-track" style={{ height: 4 }}>
                          <div
                            className="prog-fill"
                            style={{
                              width: `${acc.quotaPct}%`,
                              background: acc.quotaPct >= 90 ? "var(--amber)" : "var(--accent)",
                            }}
                          />
                        </div>
                      </td>
                      <td style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}>
                        {acc.step1}
                      </td>
                      <td style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}>
                        {acc.replies}
                      </td>
                      <td
                        style={{
                          fontFamily: "var(--font-mono)",
                          fontVariantNumeric: "tabular-nums",
                          color: acc.step1 > 0 ? "var(--accent)" : "var(--text-muted)",
                        }}
                      >
                        {acc.rateLabel}
                      </td>
                      <td>
                        {!acc.dropped ? (
                          <span className="status-chip-sm ok">Онлайн</span>
                        ) : (
                          <button
                            type="button"
                            className="status-chip-sm danger v7-reauth-chip"
                            data-stats-reauth-id={acc.id}
                            onClick={() =>
                              window.__CRM_BRIDGE__?.openAccountsModal?.({
                                openAuth: true,
                                accountId: acc.id,
                                reauth: true,
                              })
                            }
                          >
                            {acc.healthLabel} · Переподключить
                          </button>
                        )}
                      </td>
                    </tr>
                  ))
                ) : (
                  <tr>
                    <td colSpan={6} style={{ color: "var(--text-muted)", fontSize: 12.5 }}>
                      Нет подключённых TG-аккаунтов
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Row 4B: Campaigns Performance Grid */}
        <div id="stats-campaigns-grid" className="v7-stats-campaigns-panel">
          <div className="v7-stats-campaigns-head">
            <strong>Кампании рассылок SoftUGC</strong>
            <span className="status-chip-sm">
              Активных: {campaignsList.filter((c) => c.status === "running").length} из {campaignsList.length}
            </span>
          </div>
          {campaignsList.length ? (
            <div className="v7-campaigns-grid-3">
              {campaignsList.map((c) => {
                const st = campaignStatusMeta(c.status);
                const sent = Number(c.sent ?? 0);
                const read = Number(c.read ?? 0);
                const replied = Number(c.replied ?? 0);
                const totalRec = Math.max(sent, Number(c.total_recipients ?? 0));
                const deliveryPct = totalRec > 0 ? Math.min(100, Math.round((sent / totalRec) * 100)) : 0;
                const openPct = Math.round(Number(c.open_rate_pct ?? 0) * 10) / 10;
                const repPct = Math.round(Number(c.reply_rate_pct ?? 0) * 10) / 10;

                return (
                  <button
                    key={c.id}
                    type="button"
                    className="v7-campaign-card"
                    onClick={() => window.__CRM_BRIDGE__?.switchSheet?.("outreach")}
                  >
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 10,
                        width: "100%",
                      }}
                    >
                      <span
                        style={{
                          fontWeight: 600,
                          fontSize: 13.5,
                          color: "var(--text-primary)",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                        title={c.name}
                      >
                        {c.name}
                      </span>
                      <span className={`status-chip-sm ${st.cls}`} style={{ whiteSpace: "nowrap" }}>
                        {st.label}
                      </span>
                    </div>

                    <div style={{ width: "100%", display: "flex", flexDirection: "column", gap: 4 }}>
                      <div className="prog-track" style={{ height: 5 }}>
                        <div
                          className="prog-fill"
                          style={{
                            width: `${deliveryPct}%`,
                            background: c.status === "running" ? "var(--green)" : "var(--accent)",
                          }}
                        />
                      </div>
                      <div
                        style={{
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "space-between",
                          fontSize: 11,
                          color: "var(--text-muted)",
                          fontFamily: "var(--font-mono)",
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        <span>
                          Доставлено: {sent} / {totalRec}
                        </span>
                        <span>{deliveryPct}%</span>
                      </div>
                    </div>

                    <div
                      style={{
                        fontSize: 11.5,
                        color: "var(--text-secondary)",
                        fontFamily: "var(--font-mono)",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      Отпр: {sent} · Прочит: {read} ({openPct}%) · Ответы: {replied} ({repPct}%)
                    </div>
                  </button>
                );
              })}
            </div>
          ) : (
            <div style={{ fontSize: 12.5, color: "var(--text-muted)" }}>Рассылок пока нет</div>
          )}
        </div>
          </>
        )}
      </div>
    </div>
  );
}
