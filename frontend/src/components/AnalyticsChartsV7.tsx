import React, { useEffect, useMemo, useRef, useState } from "react";
import type {
  LeadgenDailyEndpointSpend,
  LeadgenDailyProviderSpend,
} from "../api";
import { formatMoney } from "../utils/format";

export interface DailyFlowPoint {
  date: string;
  label: string;
  new_leads: number;
  campaign_sent: number;
  messages_sent: number;
  replies_received: number;
  lead_replies_unique: number;
}

export interface LeadgenDailyPoint {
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

export interface RevenueTimelinePoint {
  date: string;
  label: string;
  won_amount: number;
  pipeline_amount: number;
  monthly_value: number;
  cumulative_won: number;
}

export interface FunnelDropoffStep {
  key: string;
  label: string;
  airtable_label?: string;
  count: number;
  amount: number;
  monthly_value?: number;
  reached_count: number;
  reached_amount: number;
  conversion_from_prev_pct: number;
  dropoff_count: number;
  dropoff_amount: number;
  color?: string;
}

export interface ChannelStatItem {
  provider: string;
  channel: string;
  label: string;
  leads_count: number;
  won_count: number;
  pipeline_value: number;
  won_value: number;
  monthly_value: number;
  dialogs_count: number;
  replies_count: number;
  reply_rate_pct: number;
}

export interface SourceStatItem {
  source: string;
  label: string;
  count: number;
  won_count: number;
  amount: number;
  monthly_value: number;
  win_rate_pct: number;
}

export interface ChannelsAndSourcesData {
  by_channel?: ChannelStatItem[];
  by_source?: SourceStatItem[];
}

export interface ReplyHeatmapData {
  days: string[];
  slots: string[];
  matrix: number[][];
  hourly_matrix?: number[][];
  by_hour?: number[];
  max_value: number;
  peak_day: string;
  peak_slot: string;
  total_inbound: number;
}

export interface FunnelStepBar {
  label: string;
  val: number;
  sub: string;
  stepPctLabel: string;
  barPct: number;
  color: string;
}

interface Point2D {
  x: number;
  y: number;
}

function niceMax(rawMax: number): number {
  if (rawMax <= 0) return 4;
  if (rawMax <= 4) return 4;
  const mag = Math.pow(10, Math.floor(Math.log10(rawMax)));
  const norm = rawMax / mag;
  let step = 10;
  if (norm <= 1.2) step = 1.2;
  else if (norm <= 1.5) step = 1.5;
  else if (norm <= 2) step = 2;
  else if (norm <= 2.5) step = 2.5;
  else if (norm <= 3) step = 3;
  else if (norm <= 4) step = 4;
  else if (norm <= 5) step = 5;
  else if (norm <= 6) step = 6;
  else if (norm <= 8) step = 8;
  return Math.ceil(step * mag);
}

function formatCompactMoney(val: number): string {
  if (val >= 1_000_000) return `$${(val / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
  if (val >= 10_000) return `$${Math.round(val / 1000)}k`;
  if (val >= 1_000) return `$${(val / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return `$${Math.round(val)}`;
}

function formatCompactInt(val: number): string {
  if (val >= 10_000) return `${Math.round(val / 1000)}k`;
  if (val >= 1_000) return `${(val / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return String(Math.round(val));
}

/**
 * Generates a smooth cubic Bezier SVG path through points while clamping
 * control-point Y values inside [yMin, yMax] so curves never dip below zero.
 */
function buildSmoothSplinePath(pts: Point2D[], yMin: number, yMax: number): string {
  if (pts.length === 0) return "";
  if (pts.length === 1) return `M ${pts[0].x.toFixed(2)} ${pts[0].y.toFixed(2)}`;
  if (pts.length === 2) {
    const midX = (pts[0].x + pts[1].x) / 2;
    return `M ${pts[0].x.toFixed(2)} ${pts[0].y.toFixed(2)} C ${midX.toFixed(2)} ${pts[0].y.toFixed(2)}, ${midX.toFixed(2)} ${pts[1].y.toFixed(2)}, ${pts[1].x.toFixed(2)} ${pts[1].y.toFixed(2)}`;
  }

  const clampY = (y: number) => Math.max(yMin, Math.min(yMax, y));
  let d = `M ${pts[0].x.toFixed(2)} ${pts[0].y.toFixed(2)}`;
  const tension = 0.22;

  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)];
    const p1 = pts[i];
    const p2 = pts[i + 1];
    const p3 = pts[Math.min(pts.length - 1, i + 2)];

    const cp1x = p1.x + (p2.x - p0.x) * tension;
    const cp1y = clampY(p1.y + (p2.y - p0.y) * tension);
    const cp2x = p2.x - (p3.x - p1.x) * tension;
    const cp2y = clampY(p2.y - (p3.y - p1.y) * tension);

    d += ` C ${cp1x.toFixed(2)} ${cp1y.toFixed(2)}, ${cp2x.toFixed(2)} ${cp2y.toFixed(2)}, ${p2.x.toFixed(2)} ${p2.y.toFixed(2)}`;
  }
  return d;
}

function buildAreaPath(linePath: string, pts: Point2D[], baselineY: number): string {
  if (!linePath || pts.length === 0) return "";
  const first = pts[0];
  const last = pts[pts.length - 1];
  return `${linePath} L ${last.x.toFixed(2)} ${baselineY.toFixed(2)} L ${first.x.toFixed(2)} ${baselineY.toFixed(2)} Z`;
}

function pickTickIndices(total: number, maxTicks = 7): number[] {
  if (total <= 0) return [];
  if (total <= maxTicks) return Array.from({ length: total }, (_, i) => i);
  const out: number[] = [];
  const step = (total - 1) / (maxTicks - 1);
  for (let i = 0; i < maxTicks; i++) {
    out.push(Math.round(i * step));
  }
  return Array.from(new Set(out));
}

export function AnalyticsChartsStyles() {
  return (
    <style>{`
      .v7-analytics-grid-2 {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 14px;
        margin-bottom: 16px;
      }
      @media (max-width: 1080px) {
        .v7-analytics-grid-2 {
          grid-template-columns: minmax(0, 1fr);
        }
      }
      .v7-chart-card {
        position: relative;
        padding: 18px 20px;
        border-radius: 14px;
        background: var(--bg-list);
        border: 1px solid var(--hairline);
        display: flex;
        flex-direction: column;
        gap: 14px;
        min-width: 0;
      }
      .v7-chart-card-head {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 12px;
        flex-wrap: wrap;
      }
      .v7-chart-title {
        font-size: 14px;
        font-weight: 600;
        color: var(--text-primary);
        letter-spacing: -0.01em;
      }
      .v7-chart-sub {
        font-size: 12px;
        color: var(--text-secondary);
        margin-top: 2px;
      }
      .v7-period-switch {
        display: inline-flex;
        align-items: center;
        padding: 2px;
        border-radius: 9px;
        background: var(--bg-surface);
        border: 1px solid var(--hairline);
        gap: 2px;
      }
      .v7-series-pills {
        display: flex;
        align-items: center;
        gap: 6px;
        flex-wrap: wrap;
      }
      .v7-series-pill {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        height: 26px;
        padding: 0 10px;
        border-radius: 99px;
        border: 1px solid var(--hairline);
        background: var(--bg-surface);
        color: var(--text-secondary);
        font-family: inherit;
        font-size: 11.5px;
        font-weight: 500;
        cursor: pointer;
        transition: background 140ms ease, border-color 140ms ease, color 140ms ease, opacity 140ms ease;
      }
      .v7-series-pill:hover {
        background: var(--bg-surface-hover);
        color: var(--text-primary);
      }
      .v7-series-pill.is-active {
        background: var(--bg-surface-active);
        border-color: var(--hairline-strong);
        color: var(--text-primary);
        font-weight: 600;
      }
      .v7-series-pill.is-off {
        opacity: 0.5;
      }
      .v7-chart-stage {
        position: relative;
        width: 100%;
        min-height: 224px;
        user-select: none;
      }
      .v7-chart-svg {
        display: block;
        width: 100%;
        height: 224px;
        overflow: visible;
      }
      .v7-chart-tooltip {
        position: absolute;
        z-index: 20;
        pointer-events: none;
        min-width: 158px;
        max-width: 230px;
        padding: 9px 11px;
        border-radius: 10px;
        background: var(--bg-popover);
        border: 1px solid var(--hairline-strong);
        box-shadow: var(--shadow-popover);
        backdrop-filter: blur(18px);
        -webkit-backdrop-filter: blur(18px);
        color: var(--text-primary);
        font-size: 11.5px;
        line-height: 1.4;
      }
      .v7-heatmap-grid {
        display: grid;
        grid-template-columns: 30px repeat(6, minmax(0, 1fr));
        gap: 5px;
        align-items: center;
      }
      .v7-heatmap-cell {
        height: 30px;
        border-radius: 7px;
        display: flex;
        align-items: center;
        justify-content: center;
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
        font-size: 11px;
        font-weight: 600;
        cursor: default;
        transition: transform 110ms ease, box-shadow 110ms ease;
      }
      .v7-heatmap-cell:hover {
        transform: scale(1.06);
        box-shadow: 0 0 0 1.5px var(--accent);
        z-index: 2;
      }
      .v7-campaigns-grid-3 {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
        gap: 10px;
      }
      .v7-campaign-card {
        padding: 13px 15px;
        border-radius: 11px;
        background: var(--bg-surface);
        border: 1px solid var(--hairline);
        display: flex;
        flex-direction: column;
        gap: 9px;
        text-align: left;
        cursor: pointer;
        width: 100%;
        font-family: inherit;
        color: var(--text-primary);
        transition: background 130ms ease, border-color 130ms ease, transform 130ms ease;
      }
      .v7-campaign-card:hover {
        background: var(--bg-surface-hover);
        border-color: var(--hairline-strong);
        transform: translateY(-1px);
      }
      .v7-kpi-micro-track {
        height: 4px;
        border-radius: 99px;
        background: var(--bg-surface-active);
        overflow: hidden;
        margin-top: 2px;
      }
      .v7-kpi-micro-fill {
        height: 100%;
        border-radius: 99px;
        transition: width 240ms ease;
      }
      .v7-analytics-ledger-grid {
        display: grid;
        grid-template-columns: minmax(0, 1.65fr) minmax(300px, 1fr);
        gap: 14px;
        margin-bottom: 16px;
      }
      @media (max-width: 1120px) {
        .v7-analytics-ledger-grid {
          grid-template-columns: minmax(0, 1fr);
        }
      }
      .v7-ledger-scroll {
        overflow: auto;
        max-height: 360px;
        border: 1px solid var(--hairline);
        border-radius: 10px;
        background: var(--bg-surface);
      }
      .v7-ledger-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 12px;
      }
      .v7-ledger-table th,
      .v7-ledger-table td {
        padding: 8px 10px;
        border-bottom: 1px solid var(--hairline);
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
        text-align: right;
        white-space: nowrap;
      }
      .v7-ledger-table th:first-child,
      .v7-ledger-table td:first-child {
        text-align: left;
      }
      .v7-ledger-table thead th {
        position: sticky;
        top: 0;
        z-index: 2;
        background: var(--bg-surface);
        font-family: inherit;
        font-size: 11px;
        font-weight: 600;
        color: var(--text-muted);
      }
      .v7-ledger-table tbody tr:hover td {
        background: var(--bg-surface-hover);
      }
      .v7-ledger-table tfoot td {
        position: sticky;
        bottom: 0;
        z-index: 2;
        background: var(--bg-list);
        border-top: 1px solid var(--hairline-strong);
        border-bottom: none;
        font-weight: 600;
      }
      .v7-provider-split-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px;
      }
      .v7-provider-stat-box {
        padding: 10px 12px;
        border-radius: 10px;
        background: var(--bg-surface);
        border: 1px solid var(--hairline);
        display: flex;
        flex-direction: column;
        gap: 3px;
      }
      @keyframes v7-spin {
        from { transform: rotate(0deg); }
        to { transform: rotate(360deg); }
      }
    `}</style>
  );
}

function formatUsdCompact2(val: number): string {
  if (!Number.isFinite(val) || val <= 0) return "$0";
  if (val < 10) return `$${val.toFixed(2)}`;
  if (val < 100) return `$${val.toFixed(1).replace(/\.0$/, "")}`;
  return formatCompactMoney(val);
}

/* ==================== 1. INTERACTIVE DYNAMICS / REVENUE SVG CHART ==================== */

type DynamicsTab = "flow" | "leadgen" | "revenue";

interface DynamicsSeriesDef {
  key: string;
  label: string;
  color: string;
  gradId: string;
}

const FLOW_SERIES: DynamicsSeriesDef[] = [
  { key: "new_leads", label: "Лиды", color: "#38BDF8", gradId: "v7-grad-leads" },
  { key: "messages_sent", label: "Отправлено", color: "#1E7CF5", gradId: "v7-grad-sent" },
  { key: "replies_received", label: "Ответы", color: "#30D158", gradId: "v7-grad-replies" },
];

const LEADGEN_SERIES: DynamicsSeriesDef[] = [
  { key: "leads_found", label: "Найдено лидов", color: "#38BDF8", gradId: "v7-grad-lg-leads" },
  { key: "replies_received", label: "Отписали", color: "#30D158", gradId: "v7-grad-lg-replies" },
  { key: "spend_usd", label: "Расход", color: "#E5B842", gradId: "v7-grad-lg-spend" },
];

const REVENUE_SERIES: DynamicsSeriesDef[] = [
  { key: "pipeline_amount", label: "Pipeline $", color: "#1E7CF5", gradId: "v7-grad-pipeline" },
  { key: "cumulative_won", label: "Won $", color: "#30D158", gradId: "v7-grad-won" },
  { key: "monthly_value", label: "MRR $", color: "#E5B842", gradId: "v7-grad-mrr" },
];

function formatUsdAxisTick(val: number): string {
  if (!Number.isFinite(val) || val <= 0) return "$0";
  if (Math.abs(val - Math.round(val)) < 0.05) return `$${Math.round(val)}`;
  if (val < 10) return `$${val.toFixed(1)}`;
  return formatCompactMoney(val);
}

export function DynamicsFlowCard({
  dailyFlow,
  revenueTimeline,
  leadgenSeries = [],
  repliesPeriodUnique,
  periodLabel,
  loading,
}: {
  dailyFlow: DailyFlowPoint[];
  revenueTimeline: RevenueTimelinePoint[];
  leadgenSeries?: LeadgenDailyPoint[];
  repliesPeriodUnique?: number;
  periodLabel: string;
  loading: boolean;
}) {
  const [tab, setTab] = useState<DynamicsTab>("leadgen");
  const [enabledFlow, setEnabledFlow] = useState<Record<string, boolean>>({
    new_leads: true,
    messages_sent: true,
    replies_received: true,
  });
  const [enabledLeadgen, setEnabledLeadgen] = useState<Record<string, boolean>>({
    leads_found: true,
    replies_received: true,
    spend_usd: true,
  });
  const [enabledRev, setEnabledRev] = useState<Record<string, boolean>>({
    pipeline_amount: true,
    cumulative_won: true,
    monthly_value: true,
  });
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [stageWidth, setStageWidth] = useState<number>(820);
  const stageRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = stageRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const measure = () => {
      const rect = el.getBoundingClientRect();
      if (rect.width > 120) {
        setStageWidth(Math.max(460, Math.round(rect.width)));
      }
    };
    measure();
    const obs = new ResizeObserver(measure);
    obs.observe(el);
    return () => obs.disconnect();
  }, []);

  const seriesDefs =
    tab === "flow" ? FLOW_SERIES : tab === "leadgen" ? LEADGEN_SERIES : REVENUE_SERIES;
  const enabledMap =
    tab === "flow" ? enabledFlow : tab === "leadgen" ? enabledLeadgen : enabledRev;

  const toggleSeries = (key: string) => {
    const updater = (prev: Record<string, boolean>) => {
      const activeCount = Object.values(prev).filter(Boolean).length;
      if (prev[key] && activeCount <= 1) return prev; // Keep at least 1 series visible
      return { ...prev, [key]: !prev[key] };
    };
    if (tab === "flow") setEnabledFlow(updater);
    else if (tab === "leadgen") setEnabledLeadgen(updater);
    else setEnabledRev(updater);
  };

  const rowsData =
    tab === "flow" ? dailyFlow : tab === "leadgen" ? leadgenSeries : revenueTimeline;
  const pointsCount = rowsData.length;

  const totals = useMemo<Record<string, number>>(() => {
    if (tab === "flow") {
      const out: Record<string, number> = {
        new_leads: dailyFlow.reduce((s, d) => s + Number(d.new_leads || 0), 0),
        messages_sent: dailyFlow.reduce((s, d) => s + Number(d.messages_sent || 0), 0),
        replies_received: dailyFlow.reduce((s, d) => s + Number(d.replies_received || 0), 0),
      };
      return out;
    }
    if (tab === "leadgen") {
      const sumReplies = leadgenSeries.reduce((s, d) => s + Number(d.replies_received || 0), 0);
      const out: Record<string, number> = {
        leads_found: leadgenSeries.reduce((s, d) => s + Number(d.leads_found || 0), 0),
        replies_received: repliesPeriodUnique ?? sumReplies,
        spend_usd:
          Math.round(
            leadgenSeries.reduce((s, d) => s + Number(d.spend_usd || 0), 0) * 100,
          ) / 100,
      };
      return out;
    }
    const lastRev = revenueTimeline[revenueTimeline.length - 1];
    const out: Record<string, number> = {
      pipeline_amount: Number(lastRev?.pipeline_amount ?? 0),
      cumulative_won: Number(lastRev?.cumulative_won ?? 0),
      monthly_value: Number(lastRev?.monthly_value ?? 0),
    };
    return out;
  }, [tab, dailyFlow, leadgenSeries, repliesPeriodUnique, revenueTimeline]);

  // Responsive SVG Geometry matching container width cleanly without aspect letterboxing
  const W = stageWidth;
  const H = 224;
  const padL = 44;
  const padR = tab === "leadgen" ? 48 : 16;
  const padT = 18;
  const padB = 26;
  const plotW = Math.max(200, W - padL - padR);
  const plotH = H - padT - padB;
  const baselineY = padT + plotH;

  const chartModel = useMemo(() => {
    const activeSeries = seriesDefs.filter((s) =>
      tab === "leadgen" ? enabledMap[s.key] && s.key !== "spend_usd" : enabledMap[s.key],
    );
    if (!rowsData.length) {
      return {
        maxY: 4,
        maxSpend: 4,
        yTicks: [0, 1, 2, 3, 4],
        spendTicks: [0, 1, 2, 3, 4],
        xCoords: [] as number[],
        paths: [],
        xTicks: [] as number[],
      };
    }

    let rawMax = 0;
    let rawMaxSpend = 0;
    for (const row of rowsData) {
      const rec = row as unknown as Record<string, number>;
      for (const s of activeSeries) {
        const v = Number(rec[s.key] || 0);
        if (v > rawMax) rawMax = v;
      }
      if (tab === "revenue" && enabledMap.cumulative_won) {
        const wonDay = Number((row as RevenueTimelinePoint).won_amount || 0);
        if (wonDay > rawMax) rawMax = wonDay;
      }
      if (tab === "leadgen") {
        const sp = Number((row as LeadgenDailyPoint).spend_usd || 0);
        if (sp > rawMaxSpend) rawMaxSpend = sp;
      }
    }

    const maxY = tab === "revenue" ? Math.max(100, niceMax(rawMax)) : niceMax(rawMax);
    let maxSpend = 4;
    if (rawMaxSpend > 0 && rawMaxSpend <= 2) {
      maxSpend = Math.max(0.5, Math.ceil(rawMaxSpend * 4) / 4);
    } else if (rawMaxSpend > 2) {
      maxSpend = niceMax(rawMaxSpend);
    }
    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(maxY * f));
    const spendTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => maxSpend * f);
    const n = rowsData.length;
    const xCoords = rowsData.map((_, i) =>
      n === 1 ? padL + plotW / 2 : padL + (i / (n - 1)) * plotW,
    );

    const paths = activeSeries.map((s) => {
      const pts: Point2D[] = rowsData.map((row, i) => {
        const rec = row as unknown as Record<string, number>;
        const val = Math.max(0, Number(rec[s.key] || 0));
        const y = baselineY - (val / maxY) * plotH;
        return { x: xCoords[i], y };
      });
      const linePath = buildSmoothSplinePath(pts, padT, baselineY);
      const areaPath = buildAreaPath(linePath, pts, baselineY);
      return { ...s, pts, linePath, areaPath };
    });

    return {
      maxY,
      maxSpend,
      yTicks,
      spendTicks,
      xCoords,
      paths,
      xTicks: pickTickIndices(n, Math.min(8, Math.max(5, Math.floor(plotW / 76)))),
    };
  }, [tab, rowsData, seriesDefs, enabledMap, plotW, plotH, baselineY]);

  const leadgenBarLabelIndices = useMemo(() => {
    if (tab !== "leadgen" || !enabledMap.spend_usd || !leadgenSeries.length) {
      return new Set<number>();
    }
    const eligible = leadgenSeries
      .map((pt, i) => ({ i, spend: Number(pt.spend_usd || 0) }))
      .filter((x) => x.spend > 0 && (pointsCount <= 14 || x.spend >= chartModel.maxSpend * 0.14))
      .sort((a, b) => b.spend - a.spend);
    const chosen = new Set<number>();
    const keptX: number[] = [];
    for (const cand of eligible) {
      const cx = chartModel.xCoords[cand.i];
      if (cx == null) continue;
      if (keptX.every((kx) => Math.abs(kx - cx) >= 28)) {
        chosen.add(cand.i);
        keptX.push(cx);
      }
    }
    return chosen;
  }, [tab, enabledMap.spend_usd, leadgenSeries, pointsCount, chartModel.maxSpend, chartModel.xCoords]);

  const safeHoverIdx =
    hoverIdx != null && hoverIdx >= 0 && hoverIdx < pointsCount ? hoverIdx : null;

  const handlePointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    if (pointsCount <= 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((e.clientX - rect.left) / rect.width) * W;
    let bestIdx = 0;
    let bestDist = Infinity;
    for (let i = 0; i < chartModel.xCoords.length; i++) {
      const d = Math.abs(chartModel.xCoords[i] - svgX);
      if (d < bestDist) {
        bestDist = d;
        bestIdx = i;
      }
    }
    setHoverIdx(bestIdx);
  };

  const hoveredFlow = safeHoverIdx != null && tab === "flow" ? dailyFlow[safeHoverIdx] : null;
  const hoveredLeadgen =
    safeHoverIdx != null && tab === "leadgen" ? leadgenSeries[safeHoverIdx] : null;
  const hoveredRev =
    safeHoverIdx != null && tab === "revenue" ? revenueTimeline[safeHoverIdx] : null;
  const hoverXFrac =
    safeHoverIdx != null && chartModel.xCoords[safeHoverIdx] != null
      ? chartModel.xCoords[safeHoverIdx] / W
      : 0.5;
  const tooltipOnLeft = hoverXFrac > 0.62;

  return (
    <div className="v7-chart-card">
      <div className="v7-chart-card-head">
        <div style={{ minWidth: 0 }}>
          <div className="v7-chart-title">
            {tab === "flow"
              ? "Динамика потока по дням"
              : tab === "leadgen"
                ? "Поиск лидов и расход по дням"
                : "Деньги и MRR по дням"}
          </div>
          <div className="v7-chart-sub">
            {periodLabel} ·{" "}
            {tab === "flow"
              ? "Новые лиды, отправки и входящие ответы"
              : tab === "leadgen"
                ? "Найденные лиды, ответы и суточный расход обогащения ($)"
                : "Объём воронки, закрытый Won и MRR"}
          </div>
        </div>
        <div className="v7-period-switch seg-control" role="tablist" aria-label="Режим графика">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "leadgen"}
            className={`seg-btn ${tab === "leadgen" ? "active" : ""}`}
            onClick={() => {
              setTab("leadgen");
              setHoverIdx(null);
            }}
          >
            Поиск и расход
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "flow"}
            className={`seg-btn ${tab === "flow" ? "active" : ""}`}
            onClick={() => {
              setTab("flow");
              setHoverIdx(null);
            }}
          >
            Поток
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "revenue"}
            className={`seg-btn ${tab === "revenue" ? "active" : ""}`}
            onClick={() => {
              setTab("revenue");
              setHoverIdx(null);
            }}
          >
            Деньги
          </button>
        </div>
      </div>

      {/* Clickable Series Toggle Pills */}
      <div className="v7-series-pills">
        {seriesDefs.map((s) => {
          const active = Boolean(enabledMap[s.key]);
          const val = totals[s.key] ?? 0;
          return (
            <button
              key={s.key}
              type="button"
              className={`v7-series-pill ${active ? "is-active" : "is-off"}`}
              onClick={() => toggleSeries(s.key)}
              aria-pressed={active}
            >
              <span
                style={{
                  width: 8,
                  height: 8,
                  borderRadius: "50%",
                  background: s.color,
                  display: "inline-block",
                  flexShrink: 0,
                }}
              />
              <span>{s.label}</span>
              <span
                style={{
                  fontFamily: "var(--font-mono)",
                  fontVariantNumeric: "tabular-nums",
                  color: active ? "var(--text-primary)" : "var(--text-muted)",
                }}
              >
                {s.key === "spend_usd"
                  ? `$${val.toFixed(2)}`
                  : tab === "revenue"
                    ? formatCompactMoney(val)
                    : val}
              </span>
            </button>
          );
        })}
      </div>

      {/* Responsive Interactive SVG Canvas */}
      <div className="v7-chart-stage" ref={stageRef}>
        {loading && pointsCount === 0 ? (
          <div className="v7-empty-hint">Загрузка графика…</div>
        ) : pointsCount === 0 ? (
          <div className="v7-empty-hint">Нет данных за выбранный период</div>
        ) : (
          <>
            <svg
              viewBox={`0 0 ${W} ${H}`}
              className="v7-chart-svg"
              onPointerMove={handlePointerMove}
              onPointerLeave={() => setHoverIdx(null)}
              role="img"
              aria-label={
                tab === "flow"
                  ? "График потока лидов, отправок и ответов"
                  : tab === "leadgen"
                    ? "График найденных лидов и расходов на поиск"
                    : "График выручки и воронки"
              }
            >
              <defs>
                {seriesDefs.map((s) => (
                  <linearGradient key={s.gradId} id={s.gradId} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={s.color} stopOpacity={0.24} />
                    <stop offset="100%" stopColor={s.color} stopOpacity={0.01} />
                  </linearGradient>
                ))}
              </defs>

              {/* Horizontal Gridlines + Left Y-axis + Right USD Y-axis */}
              {chartModel.yTicks.map((tick, idx) => {
                const y = baselineY - (tick / chartModel.maxY) * plotH;
                const spendTick = chartModel.spendTicks[idx] ?? 0;
                return (
                  <g key={`yt-${idx}`}>
                    <line
                      x1={padL}
                      x2={W - padR}
                      y1={y}
                      y2={y}
                      stroke="var(--hairline)"
                      strokeDasharray={idx === 0 ? undefined : "3 4"}
                      strokeWidth={1}
                    />
                    <text
                      x={padL - 8}
                      y={y + 3.5}
                      textAnchor="end"
                      fill="var(--text-muted)"
                      fontSize={10}
                      fontFamily="var(--font-mono)"
                    >
                      {tab === "revenue" ? formatCompactMoney(tick) : formatCompactInt(tick)}
                    </text>
                    {tab === "leadgen" && enabledMap.spend_usd ? (
                      <text
                        x={W - padR + 8}
                        y={y + 3.5}
                        textAnchor="start"
                        fill="#E5B842"
                        fontSize={10}
                        fontFamily="var(--font-mono)"
                      >
                        {formatUsdAxisTick(spendTick)}
                      </text>
                    ) : null}
                  </g>
                );
              })}

              {/* Daily spend bars in leadgen mode (scaled cleanly to Right USD Axis) */}
              {tab === "leadgen" &&
                enabledMap.spend_usd &&
                leadgenSeries.map((pt, i) => {
                  const spend = Number(pt.spend_usd || 0);
                  if (spend <= 0) return null;
                  const barH = Math.max(4, (spend / chartModel.maxSpend) * (plotH * 0.88));
                  const barW = Math.max(6, Math.min(18, plotW / Math.max(8, pointsCount * 1.55)));
                  const cx = chartModel.xCoords[i];
                  const showBarLabel = leadgenBarLabelIndices.has(i);
                  const barLabelText = `$${spend >= 10 ? spend.toFixed(1).replace(/\.0$/, "") : spend.toFixed(2)}`;
                  return (
                    <g key={`sbar-${pt.date}`}>
                      <rect
                        x={cx - barW / 2}
                        y={baselineY - barH}
                        width={barW}
                        height={barH}
                        rx={3}
                        fill="#E5B842"
                        fillOpacity={0.48}
                        stroke="#E5B842"
                        strokeOpacity={0.75}
                        strokeWidth={0.8}
                      >
                        <title>{`${pt.label}: $${spend.toFixed(2)} · Запросов: ${pt.search_calls ?? 0} · Найдено: ${pt.leads_found}`}</title>
                      </rect>
                      {showBarLabel ? (
                        <text
                          x={cx}
                          y={Math.max(padT + 9, baselineY - barH - 4)}
                          textAnchor="middle"
                          fill="#E5B842"
                          fontSize={9.5}
                          fontWeight={600}
                          fontFamily="var(--font-mono)"
                        >
                          {barLabelText}
                        </text>
                      ) : null}
                    </g>
                  );
                })}

              {/* Daily won bars in revenue mode */}
              {tab === "revenue" &&
                enabledMap.cumulative_won &&
                revenueTimeline.map((pt, i) => {
                  const won = Number(pt.won_amount || 0);
                  if (won <= 0) return null;
                  const barH = Math.max(3, (won / chartModel.maxY) * plotH);
                  const barW = Math.max(4, Math.min(12, plotW / Math.max(8, pointsCount * 1.8)));
                  const cx = chartModel.xCoords[i];
                  return (
                    <rect
                      key={`wbar-${pt.date}`}
                      x={cx - barW / 2}
                      y={baselineY - barH}
                      width={barW}
                      height={barH}
                      rx={2.5}
                      fill="#30D158"
                      fillOpacity={0.28}
                    />
                  );
                })}

              {/* Area fills & smooth curves */}
              {chartModel.paths.map((s) => (
                <g key={`series-${s.key}`}>
                  {s.areaPath ? <path d={s.areaPath} fill={`url(#${s.gradId})`} /> : null}
                  {s.linePath ? (
                    <path
                      d={s.linePath}
                      fill="none"
                      stroke={s.color}
                      strokeWidth={2.2}
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  ) : null}
                  {s.pts.length === 1 ? (
                    <circle cx={s.pts[0].x} cy={s.pts[0].y} r={4} fill={s.color} />
                  ) : null}
                </g>
              ))}

              {/* X-axis labels */}
              {chartModel.xTicks.map((idx) => {
                const item = rowsData[idx] as { label?: string } | undefined;
                const cx = chartModel.xCoords[idx];
                if (!item || cx == null) return null;
                return (
                  <text
                    key={`xt-${idx}`}
                    x={cx}
                    y={H - 6}
                    textAnchor="middle"
                    fill="var(--text-muted)"
                    fontSize={10}
                    fontFamily="var(--font-mono)"
                  >
                    {item.label}
                  </text>
                );
              })}

              {/* Interactive Crosshair & Point Markers */}
              {safeHoverIdx != null && chartModel.xCoords[safeHoverIdx] != null ? (
                <g>
                  <line
                    x1={chartModel.xCoords[safeHoverIdx]}
                    x2={chartModel.xCoords[safeHoverIdx]}
                    y1={padT}
                    y2={baselineY}
                    stroke="var(--hairline-strong)"
                    strokeWidth={1.25}
                    strokeDasharray="3 3"
                  />
                  {chartModel.paths.map((s) => {
                    const pt = s.pts[safeHoverIdx];
                    if (!pt) return null;
                    return (
                      <g key={`dot-${s.key}`}>
                        <circle cx={pt.x} cy={pt.y} r={6} fill={s.color} fillOpacity={0.2} />
                        <circle
                          cx={pt.x}
                          cy={pt.y}
                          r={3.5}
                          fill={s.color}
                          stroke="var(--bg-list)"
                          strokeWidth={1.6}
                        />
                      </g>
                    );
                  })}
                </g>
              ) : null}
            </svg>

            {/* Floating Hover Tooltip */}
            {(hoveredFlow || hoveredLeadgen || hoveredRev) && (
              <div
                className="v7-chart-tooltip"
                style={{
                  top: 10,
                  left: tooltipOnLeft ? undefined : `calc(${(hoverXFrac * 100).toFixed(1)}% + 12px)`,
                  right: tooltipOnLeft ? `calc(${((1 - hoverXFrac) * 100).toFixed(1)}% + 12px)` : undefined,
                }}
              >
                <div
                  style={{
                    fontWeight: 600,
                    marginBottom: 5,
                    fontFamily: "var(--font-mono)",
                    color: "var(--text-primary)",
                  }}
                >
                  {hoveredFlow
                    ? `${hoveredFlow.label} (${hoveredFlow.date})`
                    : hoveredLeadgen
                      ? `${hoveredLeadgen.label} (${hoveredLeadgen.date})`
                      : `${hoveredRev!.label} (${hoveredRev!.date})`}
                </div>
                {hoveredFlow ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                    <TooltipRow color="#38BDF8" label="Новые лиды" value={String(hoveredFlow.new_leads)} />
                    <TooltipRow color="#1E7CF5" label="Отправлено" value={String(hoveredFlow.messages_sent)} />
                    <TooltipRow
                      color="#30D158"
                      label="Ответы"
                      value={`${hoveredFlow.replies_received} (${hoveredFlow.lead_replies_unique} уник.)`}
                    />
                  </div>
                ) : hoveredLeadgen ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                    <TooltipRow
                      color="#38BDF8"
                      label="Найдено"
                      value={`${hoveredLeadgen.leads_found} (TG: ${hoveredLeadgen.leads_tg_ready})`}
                    />
                    <TooltipRow
                      color="#818CF8"
                      label="Запросов поиска"
                      value={`${(hoveredLeadgen.search_calls ?? 0).toLocaleString("ru-RU")} (хит: ${(hoveredLeadgen.search_hits ?? 0).toLocaleString("ru-RU")})`}
                    />
                    <TooltipRow
                      color="#E5B842"
                      label="Расход"
                      value={
                        hoveredLeadgen.spend_usd > 0
                          ? `$${hoveredLeadgen.spend_usd.toFixed(2)}`
                          : formatUsdCompact2(hoveredLeadgen.spend_usd)
                      }
                    />
                    {(hoveredLeadgen.spend_treg_usd ?? 0) > 0 ||
                    (hoveredLeadgen.spend_monid_usd ?? 0) > 0 ? (
                      <div
                        style={{
                          fontSize: 10.5,
                          color: "var(--text-muted)",
                          fontFamily: "var(--font-mono)",
                          paddingLeft: 12,
                        }}
                      >
                        Treg ${(hoveredLeadgen.spend_treg_usd ?? 0).toFixed(2)} · Monid $
                        {(hoveredLeadgen.spend_monid_usd ?? 0).toFixed(2)}
                      </div>
                    ) : null}
                    <TooltipRow
                      color="#E5B842"
                      label="CPL"
                      value={
                        hoveredLeadgen.cpl_usd != null
                          ? `$${hoveredLeadgen.cpl_usd.toFixed(2)}`
                          : "—"
                      }
                    />
                    <TooltipRow
                      color="#30D158"
                      label="Отписали"
                      value={String(hoveredLeadgen.replies_received)}
                    />
                  </div>
                ) : hoveredRev ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                    <TooltipRow color="#1E7CF5" label="Pipeline" value={formatMoney(hoveredRev.pipeline_amount)} />
                    <TooltipRow color="#30D158" label="Won (накоп.)" value={formatMoney(hoveredRev.cumulative_won)} />
                    {hoveredRev.won_amount > 0 ? (
                      <TooltipRow color="#30D158" label="Won за день" value={`+${formatMoney(hoveredRev.won_amount)}`} />
                    ) : null}
                    <TooltipRow color="#E5B842" label="MRR" value={`${formatMoney(hoveredRev.monthly_value)}/мес`} />
                  </div>
                ) : null}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function TooltipRow({ color, label, value }: { color: string; label: string; value: string }) {
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
      <span style={{ display: "inline-flex", alignItems: "center", gap: 5, color: "var(--text-secondary)" }}>
        <span style={{ width: 7, height: 7, borderRadius: "50%", background: color, display: "inline-block" }} />
        {label}
      </span>
      <strong style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}>{value}</strong>
    </div>
  );
}

/* ==================== 2. MONOTONIC 5-STEP FUNNEL CARD ==================== */

export function FunnelConversionCard({
  funnelRows,
  periodLabel,
  loading,
  periodDealsCount,
  winRatePct,
}: {
  funnelRows: FunnelStepBar[];
  periodLabel: string;
  loading: boolean;
  periodDealsCount: number;
  winRatePct: number;
}) {
  return (
    <div className="v7-chart-card">
      <div className="v7-chart-card-head">
        <div>
          <div className="v7-chart-title">Воронка конверсии</div>
          <div className="v7-chart-sub">
            {periodLabel} · Монотонный путь от Step 1 до закрытой сделки
          </div>
        </div>
        <span className="status-chip-sm">
          Сделок: {periodDealsCount} · Win {winRatePct}%
        </span>
      </div>

      {loading && funnelRows.every((r) => r.val === 0) ? (
        <div className="v7-empty-hint">Загрузка воронки конверсии…</div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 13 }}>
          {funnelRows.map((row, idx) => (
            <div key={row.label} style={{ display: "flex", flexDirection: "column", gap: 5 }}>
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 8,
                  fontSize: 12.5,
                }}
              >
                <div style={{ display: "inline-flex", alignItems: "center", gap: 7, minWidth: 0 }}>
                  <span
                    style={{
                      width: 18,
                      height: 18,
                      borderRadius: 6,
                      background: "var(--bg-surface)",
                      border: "1px solid var(--hairline)",
                      fontSize: 10.5,
                      fontFamily: "var(--font-mono)",
                      fontWeight: 600,
                      color: "var(--text-secondary)",
                      display: "inline-flex",
                      alignItems: "center",
                      justifyContent: "center",
                      flexShrink: 0,
                    }}
                  >
                    {idx + 1}
                  </span>
                  <span style={{ fontWeight: 500, color: "var(--text-primary)" }}>
                    {row.label}
                  </span>
                </div>
                <div style={{ display: "inline-flex", alignItems: "center", gap: 7, flexShrink: 0 }}>
                  <span
                    className={`status-chip-sm ${idx === 4 && row.val > 0 ? "ok" : ""}`}
                    style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}
                  >
                    {row.stepPctLabel}
                  </span>
                  <strong
                    style={{
                      minWidth: 34,
                      textAlign: "right",
                      fontFamily: "var(--font-mono)",
                      fontVariantNumeric: "tabular-nums",
                      fontSize: 13,
                    }}
                  >
                    {row.val}
                  </strong>
                </div>
              </div>
              <div className="prog-track" style={{ height: 7 }}>
                <div
                  className="prog-fill"
                  style={{
                    width: `${row.barPct}%`,
                    background: row.color,
                    transition: "width 260ms ease",
                  }}
                />
              </div>
              <div style={{ fontSize: 11, color: "var(--text-muted)", paddingLeft: 25 }}>{row.sub}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/* ==================== 3. CHANNELS & SOURCES CARD ==================== */

export function ChannelsSourcesCard({
  data,
  periodLabel,
  loading,
}: {
  data?: ChannelsAndSourcesData | null;
  periodLabel: string;
  loading: boolean;
}) {
  const [showAllSources, setShowAllSources] = useState(false);

  const channels = Array.isArray(data?.by_channel) ? data!.by_channel : [];
  const sources = Array.isArray(data?.by_source) ? data!.by_source : [];
  const maxSourceCount = Math.max(1, ...sources.map((s) => Number(s.count || 0)));
  const visibleSources = showAllSources ? sources : sources.slice(0, 7);

  return (
    <div className="v7-chart-card">
      <div className="v7-chart-card-head">
        <div>
          <div className="v7-chart-title">Источники и каналы лидов</div>
          <div className="v7-chart-sub">{periodLabel} · Каналы ответов и рейтинг источников</div>
        </div>
        {sources.length > 7 ? (
          <button
            type="button"
            className="btn-subtle"
            style={{ height: 24, fontSize: 11.5, padding: "0 9px" }}
            onClick={() => setShowAllSources((v) => !v)}
          >
            {showAllSources ? "Свернуть" : `Все (${sources.length})`}
          </button>
        ) : null}
      </div>

      {/* Channel comparison strip: Telegram & WhatsApp */}
      {channels.length > 0 ? (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))",
            gap: 8,
          }}
        >
          {channels.map((ch) => {
            const isTg = ch.channel === "telegram";
            const accent = isTg ? "var(--accent)" : "var(--green)";
            return (
              <div
                key={ch.channel}
                style={{
                  padding: "10px 12px",
                  borderRadius: 10,
                  background: "var(--bg-surface)",
                  border: "1px solid var(--hairline)",
                  display: "flex",
                  flexDirection: "column",
                  gap: 6,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                  <span style={{ fontWeight: 600, fontSize: 12.5, color: "var(--text-primary)" }}>{ch.label}</span>
                  <span
                    className={`status-chip-sm ${ch.reply_rate_pct > 0 ? "ok" : ""}`}
                    style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}
                  >
                    Reply {ch.reply_rate_pct}%
                  </span>
                </div>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    fontSize: 11.5,
                    color: "var(--text-secondary)",
                    fontFamily: "var(--font-mono)",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  <span>Лиды: {ch.leads_count}</span>
                  <span>Ответы: {ch.replies_count}</span>
                </div>
                <div className="prog-track" style={{ height: 4 }}>
                  <div
                    className="prog-fill"
                    style={{
                      width: `${Math.min(100, Math.max(ch.reply_rate_pct > 0 ? 4 : 0, ch.reply_rate_pct))}%`,
                      background: accent,
                    }}
                  />
                </div>
              </div>
            );
          })}
        </div>
      ) : null}

      {/* Ranked Horizontal Bar Rows for Sources */}
      {loading && sources.length === 0 ? (
        <div className="v7-empty-hint">Загрузка источников…</div>
      ) : sources.length === 0 ? (
        <div className="v7-empty-hint">За выбранный период лиды по источникам пока не найдены</div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          {visibleSources.map((src, idx) => {
            const pctWidth = Math.max(4, Math.round((Number(src.count || 0) / maxSourceCount) * 100));
            return (
              <div key={src.source} style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    fontSize: 12.5,
                  }}
                >
                  <div
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 7,
                      minWidth: 0,
                      overflow: "hidden",
                    }}
                  >
                    <span
                      style={{
                        fontFamily: "var(--font-mono)",
                        fontSize: 11,
                        color: "var(--text-muted)",
                        minWidth: 16,
                      }}
                    >
                      {idx + 1}.
                    </span>
                    <span
                      style={{
                        fontWeight: 500,
                        color: "var(--text-primary)",
                        whiteSpace: "nowrap",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                      }}
                      title={src.label || src.source}
                    >
                      {src.label || src.source}
                    </span>
                  </div>
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "62px 54px 66px",
                      alignItems: "center",
                      justifyItems: "end",
                      gap: 6,
                      flexShrink: 0,
                      fontFamily: "var(--font-mono)",
                      fontVariantNumeric: "tabular-nums",
                      fontSize: 11.5,
                    }}
                  >
                    <span style={{ color: "var(--text-secondary)", whiteSpace: "nowrap" }}>{src.count} лид.</span>
                    <span style={{ color: "var(--text-muted)", whiteSpace: "nowrap" }}>
                      {src.amount > 0 ? formatCompactMoney(src.amount) : "$0"}
                    </span>
                    <span className={`status-chip-sm ${src.win_rate_pct > 0 ? "ok" : ""}`}>
                      Win {src.win_rate_pct}%
                    </span>
                  </div>
                </div>
                <div className="prog-track" style={{ height: 5 }}>
                  <div
                    className="prog-fill"
                    style={{
                      width: `${pctWidth}%`,
                      background: idx === 0 ? "var(--accent)" : idx === 1 ? "#38BDF8" : "var(--green)",
                    }}
                  />
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

/* ==================== 4. REPLY HEATMAP MATRIX CARD ==================== */

export function ReplyHeatmapCard({
  heatmap,
  periodLabel,
  loading,
}: {
  heatmap?: ReplyHeatmapData | null;
  periodLabel: string;
  loading: boolean;
}) {
  const [hovered, setHovered] = useState<{ dayIdx: number; slotIdx: number; count: number } | null>(null);

  const days = heatmap?.days?.length ? heatmap.days : ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
  const slots = heatmap?.slots?.length
    ? heatmap.slots
    : ["00–04", "04–08", "08–12", "12–16", "16–20", "20–24"];
  const matrix = Array.isArray(heatmap?.matrix) ? heatmap!.matrix : [];
  const maxVal = Math.max(0, Number(heatmap?.max_value ?? 0));
  const totalInbound = Math.max(0, Number(heatmap?.total_inbound ?? 0));
  const peakDay = heatmap?.peak_day || "—";
  const peakSlot = heatmap?.peak_slot || "—";

  const cellStyleFor = (val: number): React.CSSProperties => {
    if (val <= 0 || maxVal <= 0) {
      return {
        background: "var(--bg-surface)",
        border: "1px solid var(--hairline)",
        color: "var(--text-muted)",
      };
    }
    const ratio = val / maxVal;
    if (ratio >= 0.85) {
      return {
        background: "#1668D6",
        border: "1px solid #1668D6",
        color: "#FFFFFF",
      };
    }
    if (ratio >= 0.55) {
      return {
        background: "#1D70DF",
        border: "1px solid rgba(29, 112, 223, 0.85)",
        color: "#FFFFFF",
      };
    }
    if (ratio >= 0.25) {
      return {
        background: "rgba(30, 124, 245, 0.28)",
        border: "1px solid rgba(30, 124, 245, 0.42)",
        color: "var(--text-primary)",
      };
    }
    return {
      background: "rgba(30, 124, 245, 0.14)",
      border: "1px solid rgba(30, 124, 245, 0.24)",
      color: "var(--text-primary)",
    };
  };

  return (
    <div className="v7-chart-card">
      <div className="v7-chart-card-head">
        <div>
          <div className="v7-chart-title">Тепловая карта ответов</div>
          <div className="v7-chart-sub">
            {totalInbound > 0
              ? `Лучшее окно: ${peakDay}, ${peakSlot} · Всего ответов: ${totalInbound}`
              : `${periodLabel} · Активность входящих ответов по дням и часам (UTC)`}
          </div>
        </div>
        {totalInbound > 0 ? (
          <span className="status-chip-sm ok">
            Пик: {peakDay} {peakSlot}
          </span>
        ) : null}
      </div>

      {loading && matrix.length === 0 ? (
        <div className="v7-empty-hint">Загрузка тепловой карты…</div>
      ) : (
        <div style={{ position: "relative", display: "flex", flexDirection: "column", gap: 10 }}>
          <div className="v7-heatmap-grid">
            <div />
            {slots.map((slot) => (
              <div
                key={slot}
                style={{
                  textAlign: "center",
                  fontSize: 10.5,
                  fontFamily: "var(--font-mono)",
                  color: "var(--text-muted)",
                  paddingBottom: 2,
                }}
              >
                {slot}
              </div>
            ))}

            {days.map((day, dIdx) => {
              const row = Array.isArray(matrix[dIdx]) ? matrix[dIdx] : [];
              return (
                <React.Fragment key={day}>
                  <div
                    style={{
                      fontSize: 11.5,
                      fontWeight: 600,
                      color: day === peakDay && totalInbound > 0 ? "var(--accent)" : "var(--text-secondary)",
                    }}
                  >
                    {day}
                  </div>
                  {slots.map((slot, sIdx) => {
                    const count = Number(row[sIdx] || 0);
                    const isPeak = maxVal > 0 && count === maxVal;
                    return (
                      <div
                        key={`${dIdx}-${sIdx}`}
                        className="v7-heatmap-cell"
                        style={cellStyleFor(count)}
                        tabIndex={0}
                        aria-label={`${day} ${slot}: ${count} ответов`}
                        onMouseEnter={() => setHovered({ dayIdx: dIdx, slotIdx: sIdx, count })}
                        onFocus={() => setHovered({ dayIdx: dIdx, slotIdx: sIdx, count })}
                        onMouseLeave={() => setHovered(null)}
                        onBlur={() => setHovered(null)}
                      >
                        {count > 0 ? count : isPeak ? "0" : "·"}
                      </div>
                    );
                  })}
                </React.Fragment>
              );
            })}
          </div>

          {/* Interactive Hover Readout / Legend Footer */}
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 10,
              flexWrap: "wrap",
              paddingTop: 4,
              borderTop: "1px solid var(--hairline)",
              fontSize: 11.5,
              color: "var(--text-secondary)",
            }}
          >
            <div style={{ minHeight: 18 }}>
              {hovered ? (
                <span>
                  <strong style={{ color: "var(--text-primary)" }}>
                    {days[hovered.dayIdx]} · {slots[hovered.slotIdx]}
                  </strong>{" "}
                  —{" "}
                  <span style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums" }}>
                    {hovered.count} ответов
                  </span>
                  {totalInbound > 0
                    ? ` (${Math.round((hovered.count / totalInbound) * 100)}%)`
                    : ""}
                  {maxVal > 0 && hovered.count === maxVal ? " · Лучшее окно" : ""}
                </span>
              ) : totalInbound > 0 ? (
                <span>Наведите на ячейку, чтобы увидеть точное число ответов</span>
              ) : (
                <span>Ответов за выбранный период пока нет — окна появятся автоматически</span>
              )}
            </div>
            <div style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 10.5, color: "var(--text-muted)" }}>
              <span>Тихо</span>
              {[0, 0.2, 0.45, 0.7, 1].map((lv, i) => (
                <span
                  key={i}
                  style={{
                    width: 11,
                    height: 11,
                    borderRadius: 3,
                    display: "inline-block",
                    background:
                      lv === 0
                        ? "var(--bg-surface)"
                        : lv >= 1
                          ? "var(--accent)"
                          : `rgba(30, 124, 245, ${lv})`,
                    border: "1px solid var(--hairline)",
                  }}
                />
              ))}
              <span>Пик</span>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

/* ==================== 5. DAILY SPEND/SEARCH LEDGER & SPEND BREAKDOWN ==================== */

const ENDPOINT_LABELS: Record<string, string> = {
  "apollo.people.bulk_enrich": "Apollo · обогащение контактов",
  "contactout.people.contact.phone": "ContactOut · телефоны",
  "apollo.companies.search": "Apollo · поиск компаний",
  "leadmagic.x.employee-finder": "LeadMagic · сотрудники",
  "crawl4ai.web.search": "Crawl4AI · веб-поиск",
  "treg.instagram.user.profile": "Instagram · профили",
  "tikhub.x.instagram-v2-fetch-user-followers": "TikHub · подписчики IG",
  "tikhub.x.twitter-web-fetch-user-followers": "TikHub · подписчики X",
  "findymail.search.name": "Findymail · поиск email",
  "findymail.search.business-profile": "Findymail · бизнес-профили",
  "treg.x.user.profile": "X/Twitter · профили",
  "treg.x.user.posts": "X/Twitter · посты",
  "scrapecreators.x.user.profile": "ScrapeCreators · X профили",
  "treg.people.phone.find": "Treg · поиск телефонов",
  "twitterdata.io:/users": "Monid X · профили",
};

function friendlyEndpointName(rawEndpoint: string): string {
  const key = String(rawEndpoint || "").trim();
  return ENDPOINT_LABELS[key] || key || "unknown";
}

function formatUsdOrDash(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return "—";
  return `$${Number(val).toFixed(2)}`;
}

export function LeadgenDailyBreakdownSection({
  dailySeries,
  byProviderPeriod,
  byEndpointPeriod,
  spendPeriodUsd,
  leadsPeriod,
  leadsPeriodTg,
  searchCallsPeriod,
  searchHitsPeriod,
  repliesPeriod,
  cplPeriodUsd,
  dailyCapUsd,
  avgSpendPerActiveDayUsd,
  avgLeadsPerActiveDay,
  tregBalanceUsd,
  monidBalanceUsd,
  periodLabel,
  loading,
}: {
  dailySeries: LeadgenDailyPoint[];
  byProviderPeriod: LeadgenDailyProviderSpend[];
  byEndpointPeriod: LeadgenDailyEndpointSpend[];
  spendPeriodUsd: number;
  leadsPeriod: number;
  leadsPeriodTg: number;
  searchCallsPeriod: number;
  searchHitsPeriod: number;
  repliesPeriod: number;
  cplPeriodUsd: number | null;
  dailyCapUsd: number;
  avgSpendPerActiveDayUsd: number;
  avgLeadsPerActiveDay: number;
  tregBalanceUsd: number | null;
  monidBalanceUsd: number | null;
  periodLabel: string;
  loading: boolean;
}) {
  const [showEmptyDays, setShowEmptyDays] = useState(false);

  const rowsDesc = useMemo(() => [...dailySeries].reverse(), [dailySeries]);
  const activeRows = useMemo(
    () =>
      rowsDesc.filter(
        (pt) =>
          Number(pt.spend_usd || 0) > 0 ||
          Number(pt.leads_found || 0) > 0 ||
          Number(pt.search_calls || 0) > 0 ||
          Number(pt.replies_received || 0) > 0,
      ),
    [rowsDesc],
  );
  const visibleRows = showEmptyDays || activeRows.length === 0 ? rowsDesc : activeRows;

  const tregProv = byProviderPeriod.find((p) => p.provider === "treg");
  const monidProv = byProviderPeriod.find((p) => p.provider === "monid");
  const tregSpendTotal = Number(tregProv?.cost_usd ?? 0);
  const monidSpendTotal = Number(monidProv?.cost_usd ?? 0);
  const topEndpoints = byEndpointPeriod.slice(0, 8);
  const maxEndpointSpend = Math.max(0.01, ...topEndpoints.map((e) => Number(e.cost_usd || 0)));

  return (
    <div className="v7-analytics-ledger-grid">
      {/* Left Card: Daily Spend & Lead Search Table */}
      <div className="v7-chart-card" id="stats-daily-spend-table">
        <div className="v7-chart-card-head">
          <div style={{ minWidth: 0 }}>
            <div className="v7-chart-title">Расход и поиск лидов по дням</div>
            <div className="v7-chart-sub">
              {periodLabel} · Ср. ${avgSpendPerActiveDayUsd.toFixed(2)}/акт. день ·{" "}
              {avgLeadsPerActiveDay} лидов/акт. день
            </div>
          </div>
          {rowsDesc.length > activeRows.length && activeRows.length > 0 ? (
            <button
              type="button"
              className="btn-subtle"
              style={{ height: 24, fontSize: 11.5, padding: "0 9px" }}
              onClick={() => setShowEmptyDays((v) => !v)}
            >
              {showEmptyDays
                ? `Активные дни (${activeRows.length})`
                : `Все дни (${rowsDesc.length})`}
            </button>
          ) : null}
        </div>

        {loading && dailySeries.length === 0 ? (
          <div className="v7-empty-hint">Загрузка разбивки по дням…</div>
        ) : visibleRows.length === 0 ? (
          <div className="v7-empty-hint">Нет событий поиска и расходов за период</div>
        ) : (
          <div className="v7-ledger-scroll">
            <table className="v7-ledger-table">
              <thead>
                <tr>
                  <th>Дата</th>
                  <th>Расход</th>
                  <th>Treg / Monid</th>
                  <th>Запросов</th>
                  <th>Найдено (TG)</th>
                  <th>CPL</th>
                  <th>Отписали</th>
                </tr>
              </thead>
              <tbody>
                {visibleRows.map((pt) => {
                  const spend = Number(pt.spend_usd || 0);
                  const treg = Number(pt.spend_treg_usd ?? 0);
                  const monid = Number(pt.spend_monid_usd ?? 0);
                  const calls = Number(pt.search_calls ?? 0);
                  const hits = Number(pt.search_hits ?? 0);
                  const found = Number(pt.leads_found || 0);
                  const tg = Number(pt.leads_tg_ready || 0);
                  const replies = Number(pt.replies_received || 0);
                  const capPct =
                    dailyCapUsd > 0 ? Math.min(100, Math.round((spend / dailyCapUsd) * 100)) : 0;

                  return (
                    <tr key={pt.date}>
                      <td title={pt.date} style={{ fontWeight: 600, color: "var(--text-primary)" }}>
                        {pt.label}
                      </td>
                      <td>
                        <div style={{ color: spend > 0 ? "#E5B842" : "var(--text-muted)", fontWeight: spend > 0 ? 600 : 400 }}>
                          ${spend.toFixed(2)}
                        </div>
                        {dailyCapUsd > 0 && spend > 0 ? (
                          <div className="v7-kpi-micro-track" style={{ width: 64, marginLeft: "auto" }}>
                            <div
                              className="v7-kpi-micro-fill"
                              style={{
                                width: `${capPct}%`,
                                background:
                                  capPct >= 100
                                    ? "var(--red)"
                                    : capPct >= 80
                                      ? "var(--amber)"
                                      : "#E5B842",
                              }}
                            />
                          </div>
                        ) : null}
                      </td>
                      <td style={{ color: "var(--text-secondary)", fontSize: 11 }}>
                        ${treg.toFixed(2)} / ${monid.toFixed(2)}
                      </td>
                      <td>
                        <span style={{ color: "var(--text-primary)" }}>
                          {calls.toLocaleString("ru-RU")}
                        </span>
                        {calls > 0 ? (
                          <span style={{ color: "var(--text-muted)", fontSize: 10.5, marginLeft: 4 }}>
                            (хит: {hits.toLocaleString("ru-RU")})
                          </span>
                        ) : null}
                      </td>
                      <td>
                        <strong style={{ color: found > 0 ? "var(--text-primary)" : "var(--text-muted)" }}>
                          {found}
                        </strong>
                        {found > 0 ? (
                          <span style={{ color: "var(--text-muted)", fontSize: 10.5, marginLeft: 4 }}>
                            (+{tg} TG)
                          </span>
                        ) : null}
                      </td>
                      <td style={{ color: "var(--text-secondary)" }}>
                        {pt.cpl_usd != null ? `$${Number(pt.cpl_usd).toFixed(2)}` : "—"}
                      </td>
                      <td style={{ color: replies > 0 ? "var(--green)" : "var(--text-muted)", fontWeight: replies > 0 ? 600 : 400 }}>
                        {replies}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              <tfoot>
                <tr>
                  <td>Итого</td>
                  <td style={{ color: "#E5B842" }}>${spendPeriodUsd.toFixed(2)}</td>
                  <td style={{ color: "var(--text-secondary)", fontSize: 11 }}>
                    ${tregSpendTotal.toFixed(2)} / ${monidSpendTotal.toFixed(2)}
                  </td>
                  <td>
                    {searchCallsPeriod.toLocaleString("ru-RU")}
                    <span style={{ color: "var(--text-muted)", fontSize: 10.5, marginLeft: 4, fontWeight: 400 }}>
                      (хит: {searchHitsPeriod.toLocaleString("ru-RU")})
                    </span>
                  </td>
                  <td>
                    {leadsPeriod}
                    <span style={{ color: "var(--text-muted)", fontSize: 10.5, marginLeft: 4, fontWeight: 400 }}>
                      (+{leadsPeriodTg} TG)
                    </span>
                  </td>
                  <td>{cplPeriodUsd != null ? `$${Number(cplPeriodUsd).toFixed(2)}` : "—"}</td>
                  <td style={{ color: "var(--green)" }}>{repliesPeriod} уник.</td>
                </tr>
              </tfoot>
            </table>
          </div>
        )}
      </div>

      {/* Right Card: Spend Breakdown by Provider & Endpoint */}
      <div className="v7-chart-card" id="stats-spend-breakdown">
        <div className="v7-chart-card-head">
          <div style={{ minWidth: 0 }}>
            <div className="v7-chart-title">Куда уходят деньги</div>
            <div className="v7-chart-sub">{periodLabel} · Списания по провайдерам и API</div>
          </div>
          <span
            className="status-chip-sm"
            style={{ fontFamily: "var(--font-mono)", fontVariantNumeric: "tabular-nums", color: "#E5B842" }}
          >
            ${spendPeriodUsd.toFixed(2)}
          </span>
        </div>

        <div className="v7-provider-split-grid">
          <div className="v7-provider-stat-box">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", fontSize: 11.5 }}>
              <span style={{ color: "var(--text-secondary)", fontWeight: 600 }}>Treg (траты)</span>
              <strong style={{ fontFamily: "var(--font-mono)", color: "#E5B842" }}>
                ${tregSpendTotal.toFixed(2)}
              </strong>
            </div>
            <div style={{ fontSize: 11, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
              {(tregProv?.calls ?? 0).toLocaleString("ru-RU")} вызовов ·{" "}
              {(tregProv?.hits ?? 0).toLocaleString("ru-RU")} хитов
            </div>
          </div>
          <div className="v7-provider-stat-box">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", fontSize: 11.5 }}>
              <span style={{ color: "var(--text-secondary)", fontWeight: 600 }}>Monid (траты)</span>
              <strong style={{ fontFamily: "var(--font-mono)", color: "#E5B842" }}>
                ${monidSpendTotal.toFixed(2)}
              </strong>
            </div>
            <div style={{ fontSize: 11, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
              {(monidProv?.calls ?? 0).toLocaleString("ru-RU")} вызовов ·{" "}
              {(monidProv?.hits ?? 0).toLocaleString("ru-RU")} хитов
            </div>
          </div>
        </div>

        <div
          style={{
            fontSize: 11.5,
            color: "var(--text-secondary)",
            padding: "6px 10px",
            borderRadius: 8,
            background: "var(--bg-surface)",
            border: "1px solid var(--hairline)",
            fontFamily: "var(--font-mono)",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          Остаток на балансах: Treg {formatUsdOrDash(tregBalanceUsd)} · Monid{" "}
          {formatUsdOrDash(monidBalanceUsd)}
        </div>

        {topEndpoints.length === 0 || spendPeriodUsd <= 0 ? (
          <div className="v7-empty-hint" style={{ padding: "24px 12px" }}>
            Платных запросов за период не было
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 9 }}>
            {topEndpoints.map((ep) => {
              const barPct = Math.max(
                4,
                Math.min(100, Math.round((Number(ep.cost_usd || 0) / maxEndpointSpend) * 100)),
              );
              return (
                <div
                  key={`${ep.provider}:${ep.endpoint}`}
                  style={{ display: "flex", flexDirection: "column", gap: 3 }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      fontSize: 12,
                    }}
                  >
                    <span
                      title={ep.endpoint}
                      style={{
                        fontWeight: 500,
                        color: "var(--text-primary)",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {friendlyEndpointName(ep.endpoint)}
                    </span>
                    <span
                      style={{
                        flexShrink: 0,
                        fontFamily: "var(--font-mono)",
                        fontVariantNumeric: "tabular-nums",
                        fontSize: 11.5,
                      }}
                    >
                      <strong style={{ color: "#E5B842" }}>${ep.cost_usd.toFixed(2)}</strong>
                      <span style={{ color: "var(--text-muted)", marginLeft: 5 }}>
                        {ep.share_pct}%
                      </span>
                    </span>
                  </div>
                  <div className="prog-track" style={{ height: 5 }}>
                    <div
                      className="prog-fill"
                      style={{
                        width: `${barPct}%`,
                        background: "#E5B842",
                      }}
                    />
                  </div>
                  <div
                    style={{
                      fontSize: 10.5,
                      color: "var(--text-muted)",
                      fontFamily: "var(--font-mono)",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {ep.calls.toLocaleString("ru-RU")} вызовов · ${ep.cost_per_call_usd.toFixed(4)}/вызов
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
