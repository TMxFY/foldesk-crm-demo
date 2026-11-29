import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw } from "lucide-react";
import { apiFetch, fetchAccountsApi, fetchLeadsApi } from "../api";
import type { AccountItem, LeadItem } from "../types";
import { accountDisplayHandle, formatMoney, isAccountDead } from "../utils/format";
import {
  AnalyticsChartsStyles,
  ChannelsSourcesCard,
  DynamicsFlowCard,
  FunnelConversionCard,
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

export function AnalyticsV7() {
  const [period, setPeriod] = useState<AnalyticsPeriod>("30d");
  const [summary, setSummary] = useState<AnalyticsSummaryPayload | null>(null);
  const [leads, setLeads] = useState<LeadItem[]>([]);
  const [accounts, setAccounts] = useState<AccountItem[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const reqSeqRef = useRef<number>(0);

  const loadData = useCallback(async (targetPeriod: AnalyticsPeriod, isManual = false) => {
    const seq = ++reqSeqRef.current;
    if (isManual) setRefreshing(true);
    else setLoading(true);
    try {
      const [sumRes, leadsRes, accsRes] = await Promise.all([
        apiFetch<AnalyticsSummaryPayload>(`/api/analytics/summary?period=${targetPeriod}`),
        fetchLeadsApi().catch(() => []),
        fetchAccountsApi().catch(() => []),
      ]);
      if (seq !== reqSeqRef.current) return;
      setSummary(sumRes || null);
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
  }, []);

  useEffect(() => {
    void loadData(period);
  }, [loadData, period]);

  useEffect(() => {
    const onRefresh = () => {
      void loadData(period, true);
    };
    window.addEventListener("softugc:analytics-updated", onRefresh);
    window.addEventListener("softugc:leads-updated", onRefresh);
    return () => {
      window.removeEventListener("softugc:analytics-updated", onRefresh);
      window.removeEventListener("softugc:leads-updated", onRefresh);
    };
  }, [loadData, period]);

  const funnel = summary?.funnel || {};
  const outreach = summary?.outreach || {};
  const accSummary = summary?.accounts || {};
  const charts = summary?.charts;

  const periodOption = PERIOD_OPTIONS.find((p) => p.key === period) || PERIOD_OPTIONS[1];

  const pipelineVal = Number(funnel.pipeline_value ?? 0);
  const wonVal = Number(funnel.won_value ?? 0);
  const totalVal = Math.max(1, Number(funnel.total_value ?? pipelineVal + wonVal));
  const monthlyVal = Number(funnel.monthly_value ?? summary?.monthly_value ?? 0);
  const activeLeadsCount = Number(
    funnel.active_leads ?? leads.filter((l) => l.status !== "won" && l.status !== "lost").length,
  );
  const wonLeadsCount = Number(
    funnel.won_leads ?? leads.filter((l) => l.status === "won").length,
  );
  const winRatePct = Math.round(Number(funnel.win_rate_pct ?? summary?.win_rate_pct ?? 0) * 10) / 10;
  const avgCheck = wonLeadsCount > 0 ? Math.round(wonVal / wonLeadsCount) : 0;

  const sentCount = Math.max(0, Number(outreach.sent ?? 0));
  const repliedCount = Math.max(0, Number(outreach.replied ?? 0));
  const replyRatePct = Math.round(Number(outreach.reply_rate_pct ?? 0) * 10) / 10;
  const openRatePct = Math.round(Number(outreach.open_rate_pct ?? 0) * 10) / 10;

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

  const periodDealsCount = useMemo(() => {
    const dropoff = charts?.funnel_dropoff;
    if (Array.isArray(dropoff) && dropoff.length > 0) {
      return Number(dropoff[0]?.reached_count ?? 0) + Number(dropoff.find((d) => d.key === "lost")?.count ?? 0);
    }
    return Number(funnel.total_leads ?? leads.length);
  }, [charts?.funnel_dropoff, funnel.total_leads, leads.length]);

  // Monotonic 5-step conversion funnel grounded in real backend counts
  const funnelRows: FunnelStepBar[] = useMemo(() => {
    const step1Sent = sentCount;
    const rawReplied = repliedCount;
    const replied = step1Sent > 0 ? Math.min(step1Sent, rawReplied) : rawReplied;

    const videosLeads = leads.filter(
      (l) =>
        l.video_status === "videos_sent" ||
        l.video_status === "videos_silent_24h" ||
        Boolean(l.videos_sent_at),
    ).length;
    const rawVideos = Math.max(videosLeads, Number(outreach.converted_to_talking ?? 0));
    const videosSent = replied > 0 ? Math.min(replied, rawVideos) : Math.min(step1Sent || rawVideos, rawVideos);

    const callStageCount = leads.filter(
      (l) => l.status === "call_scheduled" || Boolean(l.call_at) || l.status === "won",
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
          <h2 className="subview-title">Статистика и конверсии SoftUGC</h2>
          <div className="subview-subtitle">
            Воронка выручки, динамика Step 1 рассылок, источники лидов и активность TG-пула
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
            className="btn-primary v7-btn-primary"
            onClick={() => window.__CRM_BRIDGE__?.switchSheet?.("inbox")}
          >
            Во Входящие
          </button>
        </div>
      </header>

      <div className="subview-scroll">
        {/* Row 1: 4 Rich KPI Cards */}
        <div className="kpi-grid-4">
          <div className="kpi-card">
            <span className="kpi-label">Объём воронки</span>
            <span className="kpi-val">{formatMoney(pipelineVal)}</span>
            <div className="v7-kpi-micro-track">
              <div
                className="v7-kpi-micro-fill"
                style={{
                  width: `${Math.min(100, Math.max(pipelineVal > 0 ? 8 : 0, Math.round((pipelineVal / totalVal) * 100)))}%`,
                  background: "var(--accent)",
                }}
              />
            </div>
            <span className="kpi-sub">
              {activeLeadsCount} активных сделок · Win Rate {winRatePct}%
            </span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Выиграно (Revenue)</span>
            <span className="kpi-val" style={{ color: "var(--green)" }}>
              {formatMoney(wonVal)}
            </span>
            <div className="v7-kpi-micro-track">
              <div
                className="v7-kpi-micro-fill"
                style={{
                  width: `${Math.min(100, Math.max(wonVal > 0 ? 8 : 0, Math.round((wonVal / totalVal) * 100)))}%`,
                  background: "var(--green)",
                }}
              />
            </div>
            <span className="kpi-sub">
              {wonLeadsCount > 0
                ? `Средний чек ${formatMoney(avgCheck)} · MRR ${formatMoney(monthlyVal)}/мес`
                : `Закрытых сделок нет · MRR ${formatMoney(monthlyVal)}/мес`}
            </span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Reply Rate (Step 1)</span>
            <span
              id="v7-analytics-kpi-reply-rate"
              data-testid="v7-analytics-kpi-reply-rate"
              className="kpi-val"
              style={{ color: "var(--accent)" }}
            >
              {replyRatePct}%
            </span>
            <div className="v7-kpi-micro-track">
              <div
                className="v7-kpi-micro-fill"
                style={{
                  width: `${Math.min(100, Math.max(replyRatePct > 0 ? 6 : 0, replyRatePct))}%`,
                  background: "var(--accent)",
                }}
              />
            </div>
            <span className="kpi-sub">
              Open Rate {openRatePct}% · {repliedCount} из {sentCount} отпр.
            </span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Пул TG-аккаунтов</span>
            <span
              id="v7-analytics-kpi-pool"
              data-testid="v7-analytics-kpi-pool"
              className="kpi-val"
            >
              {healthyAccountsCount} / {totalAccountsCount}
            </span>
            <div className="v7-kpi-micro-track">
              <div
                className="v7-kpi-micro-fill"
                style={{
                  width: `${Math.min(100, Math.max(poolSentToday > 0 ? 5 : 0, poolUtilPct))}%`,
                  background: poolUtilPct >= 90 ? "var(--amber)" : "var(--green)",
                }}
              />
            </div>
            <span className="kpi-sub">
              Квота: {poolSentToday} / {poolDailyLimit} ({poolUtilPct}%)
              {droppedAccountsCount > 0 ? ` · отвалов: ${droppedAccountsCount}` : ""}
            </span>
          </div>
        </div>

        {/* Row 2: Interactive SVG Dynamics Chart + Monotonic 5-Step Funnel */}
        <div className="v7-analytics-grid-2">
          <DynamicsFlowCard
            dailyFlow={charts?.daily_flow ?? []}
            revenueTimeline={charts?.revenue_timeline ?? []}
            periodLabel={periodOption.caption}
            loading={loading}
          />
          <FunnelConversionCard
            funnelRows={funnelRows}
            periodLabel={periodOption.caption}
            loading={loading}
            periodDealsCount={periodDealsCount}
            winRatePct={winRatePct}
          />
        </div>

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
      </div>
    </div>
  );
}
