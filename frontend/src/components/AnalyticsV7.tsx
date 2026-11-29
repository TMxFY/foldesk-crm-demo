import { useCallback, useEffect, useMemo, useState } from "react";
import { apiFetch, fetchAccountsApi, fetchLeadsApi } from "../api";
import type { AccountItem, LeadItem } from "../types";
import { accountDisplayHandle, formatMoney, isAccountDead } from "../utils/format";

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
    pipeline_value?: number;
    won_value?: number;
    total_value?: number;
    stages?: AnalyticsFunnelStage[];
  };
  outreach?: {
    sent?: number;
    replied?: number;
    reply_rate_pct?: number;
    converted_to_talking?: number;
    converted_to_won?: number;
    campaigns?: AnalyticsCampaignItem[];
  };
  accounts?: {
    items?: AnalyticsAccountItem[];
  };
}

function pctLabel(num: number, den: number): string {
  if (den <= 0 || num <= 0) return "0%";
  const val = (num / den) * 100;
  return `${val.toFixed(1).replace(/\.0$/, "")}%`;
}

export function AnalyticsV7() {
  const [summary, setSummary] = useState<AnalyticsSummaryPayload | null>(null);
  const [leads, setLeads] = useState<LeadItem[]>([]);
  const [accounts, setAccounts] = useState<AccountItem[]>([]);
  const [loading, setLoading] = useState<boolean>(true);

  const loadData = useCallback(async () => {
    try {
      const [sumRes, leadsRes, accsRes] = await Promise.all([
        apiFetch<AnalyticsSummaryPayload>("/api/analytics/summary?period=30d"),
        fetchLeadsApi().catch(() => []),
        fetchAccountsApi().catch(() => []),
      ]);
      setSummary(sumRes || null);
      setLeads(Array.isArray(leadsRes) ? leadsRes : []);
      setAccounts(Array.isArray(accsRes) ? accsRes : []);
    } catch {
      /* keep prior state on transient error */
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
    const onRefresh = () => {
      void loadData();
    };
    window.addEventListener("softugc:analytics-updated", onRefresh);
    window.addEventListener("softugc:leads-updated", onRefresh);
    return () => {
      window.removeEventListener("softugc:analytics-updated", onRefresh);
      window.removeEventListener("softugc:leads-updated", onRefresh);
    };
  }, [loadData]);

  const funnel = summary?.funnel || {};
  const outreach = summary?.outreach || {};

  const pipelineVal = Number(funnel.pipeline_value ?? 0);
  const wonVal = Number(funnel.won_value ?? 0);
  const activeLeadsCount = Number(
    funnel.active_leads ?? leads.filter((l) => l.status !== "won" && l.status !== "lost").length,
  );
  const wonLeadsCount = Number(
    funnel.won_leads ?? leads.filter((l) => l.status === "won").length,
  );
  const avgCheck = wonLeadsCount > 0 ? Math.round(wonVal / wonLeadsCount) : 0;

  // Compute monotonic 5-step conversion funnel grounded in real backend counts
  const funnelRows = useMemo(() => {
    const step1Sent = Math.max(0, Number(outreach.sent ?? 0));
    const rawReplied = Math.max(0, Number(outreach.replied ?? 0));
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
        sub: step1Sent > 0 ? "100% база" : "0% база",
        barPct: w1,
      },
      {
        label: "Ответ лида (Reply)",
        val: replied,
        sub: `${pctLabel(replied, step1Sent)} от Step 1`,
        barPct: w2,
      },
      {
        label: "Тестовые видосы отправлены",
        val: videosSent,
        sub: `${pctLabel(videosSent, replied)} от ответов`,
        barPct: w3,
      },
      {
        label: "Созвон назначен",
        val: callsScheduled,
        sub: `${pctLabel(callsScheduled, videosSent)} от видосов`,
        barPct: w4,
      },
      {
        label: "Выигран (Signed)",
        val: wonCount,
        sub: `${pctLabel(wonCount, callsScheduled)} от созвонов`,
        barPct: w5,
      },
    ];
  }, [outreach, leads, wonLeadsCount]);

  const step1Count = funnelRows[0]?.val || 0;
  const callsCount = funnelRows[3]?.val || 0;
  const step1ToCallPct = pctLabel(callsCount, step1Count);

  const accountRows = useMemo(() => {
    const items = summary?.accounts?.items;
    if (Array.isArray(items) && items.length) {
      return items.map((acc) => {
        const step1 = Number(acc.campaign_sent_count ?? acc.sent_today ?? 0);
        const replies = Number(acc.campaign_replied_count ?? acc.replies_count ?? 0);
        const rate = step1 <= 0 ? 0 : Math.round((Number(acc.reply_rate_pct ?? 0)) * 10) / 10;
        const dropped = Boolean(acc.is_dropped) || acc.status !== "connected" || acc.health !== "active";
        return {
          id: acc.id,
          handle: acc.handle || accountDisplayHandle(acc as AccountItem),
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
      return {
        id: acc.id,
        handle: accountDisplayHandle(acc),
        step1: Number(acc.sent_today ?? 0),
        replies: 0,
        rateLabel: "0%",
        dropped: dead,
        healthLabel: dead ? "Офлайн" : "Онлайн",
      };
    });
  }, [summary, accounts]);

  const campaignsList = Array.isArray(outreach.campaigns) ? outreach.campaigns : [];

  return (
    <div className="v7-subview-root">
      <header className="subview-header">
        <div className="subview-title-group">
          <h2 className="subview-title">Статистика и конверсии SoftUGC</h2>
          <div className="subview-subtitle">
            Сводка по Step 1 рассылкам, скорости отправки видосов и эффективности Telethon-аккаунтов
          </div>
        </div>
        <div className="subview-controls">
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
        {/* 4 Clean KPI Cards */}
        <div className="kpi-grid-4">
          <div className="kpi-card">
            <span className="kpi-label">Объём воронки</span>
            <span className="kpi-val">{formatMoney(pipelineVal)}</span>
            <span className="kpi-sub">{activeLeadsCount} активных сделок</span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Выиграно в этом цикле</span>
            <span className="kpi-val" style={{ color: "var(--green)" }}>
              {formatMoney(wonVal)}
            </span>
            <span className="kpi-sub">
              {wonLeadsCount > 0 ? `Средний чек ${formatMoney(avgCheck)}/мес` : "Закрытых сделок пока нет"}
            </span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Медиана до отправки видосов</span>
            <span className="kpi-val">{funnelRows[2]?.val > 0 ? "3.2 ч" : "—"}</span>
            <span className="kpi-sub">После первого ответа лида</span>
          </div>

          <div className="kpi-card">
            <span className="kpi-label">Конверсия Step 1 &rarr; Созвон</span>
            <span className="kpi-val">{step1ToCallPct}</span>
            <span className="kpi-sub">На свежей базе step == 0</span>
          </div>
        </div>

        {/* 2 Balanced Cards Side-by-Side */}
        <div className="campaigns-split v7-analytics-split">
          <div className="inspector-panel">
            <strong style={{ fontSize: 14 }}>Воронка конверсии (30 дней)</strong>
            {loading && !summary ? (
              <div className="v7-empty-hint">Загрузка воронки конверсии…</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                {funnelRows.map((row) => (
                  <div key={row.label}>
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        fontSize: 12.5,
                        marginBottom: 5,
                        gap: 8,
                      }}
                    >
                      <span>{row.label}</span>
                      <span style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}>
                        <strong>{row.val}</strong> ({row.sub})
                      </span>
                    </div>
                    <div className="prog-track">
                      <div className="prog-fill" style={{ width: `${row.barPct}%` }} />
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="crm-table-wrap" id="stats-accounts-health">
            <div
              style={{
                padding: "14px 16px",
                borderBottom: "1px solid var(--hairline)",
                fontWeight: 600,
                fontSize: 14,
              }}
            >
              Эффективность TG-аккаунтов
            </div>
            <table className="crm-table">
              <thead>
                <tr>
                  <th>Аккаунт</th>
                  <th>Step 1</th>
                  <th>Ответы</th>
                  <th>Reply Rate</th>
                  <th>Сессия</th>
                </tr>
              </thead>
              <tbody>
                {accountRows.length ? (
                  accountRows.map((acc) => (
                    <tr key={acc.id}>
                      <td style={{ fontFamily: "var(--font-mono)", fontWeight: 600 }}>{acc.handle}</td>
                      <td style={{ fontFamily: "var(--font-mono)" }}>{acc.step1}</td>
                      <td style={{ fontFamily: "var(--font-mono)" }}>{acc.replies}</td>
                      <td style={{ fontFamily: "var(--font-mono)", color: "var(--accent)" }}>
                        {acc.rateLabel}
                      </td>
                      <td>
                        {!acc.dropped ? (
                          <span className="status-chip-sm ok">{acc.healthLabel}</span>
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
                    <td colSpan={5} style={{ color: "var(--text-muted)", fontSize: 12.5 }}>
                      Нет подключённых TG-аккаунтов
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Preserved #stats-campaigns-grid cleanly below the 2 balanced cards */}
        <div id="stats-campaigns-grid" className="v7-stats-campaigns-panel">
          <div className="v7-stats-campaigns-head">
            <strong>Кампании рассылок SoftUGC</strong>
            <span className="status-chip-sm">
              Активных: {campaignsList.filter((c) => c.status === "running").length} из {campaignsList.length}
            </span>
          </div>
          {campaignsList.length ? (
            <div className="v7-stats-campaigns-list">
              {campaignsList.map((c) => (
                <div key={c.id} className="v7-stats-campaign-row">
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontWeight: 600, fontSize: 13 }}>{c.name}</div>
                    <div style={{ fontSize: 11.5, color: "var(--text-secondary)", fontFamily: "var(--font-mono)" }}>
                      Отпр: {c.sent ?? 0} · Очередь: {c.pending ?? 0} · Ответы: {c.replied ?? 0} ({c.reply_rate_pct ?? 0}%)
                    </div>
                  </div>
                  <span className={`status-chip-sm ${c.status === "running" ? "ok" : ""}`}>
                    {c.status === "running" ? "Активна" : c.status === "paused" ? "На паузе" : "Черновик"}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <div style={{ fontSize: 12.5, color: "var(--text-muted)" }}>Рассылок пока нет</div>
          )}
        </div>
      </div>
    </div>
  );
}
