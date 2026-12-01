import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CalendarClock,
  Check,
  Clock,
  FileSpreadsheet,
  Plus,
  Search,
  Sparkles,
  Trash2,
  Upload,
  Users,
  X,
} from "lucide-react";
import { apiFetch, fetchLeadsApi } from "../api";
import type { AccountItem, LeadItem } from "../types";
import { accountDisplayHandle, isAccountDead } from "../utils/format";

export interface CampaignStepRaw {
  step_order?: number;
  delay_hours?: number;
  template_text?: string;
  text?: string;
  image_url?: string | null;
}

export interface CampaignRecipientRaw {
  id?: number;
  campaign_id?: number;
  lead_id?: number | null;
  telegram_user_id?: number | null;
  username?: string | null;
  name?: string | null;
  phone?: string | null;
  company?: string | null;
  note?: string | null;
  website?: string | null;
  category?: string | null;
  hook?: string | null;
  current_step?: number | null;
  status?: string | null;
  last_sent_at?: string | null;
  last_sent_text?: string | null;
  next_followup_at?: string | null;
  assigned_account_name?: string | null;
  assigned_account_username?: string | null;
  sent_account_id?: number | null;
  sent_account_username?: string | null;
  sent_account_name?: string | null;
  assigned_account_id?: number | null;
  error?: string | null;
  error_text?: string | null;
}

export interface CampaignRaw {
  id: number;
  name: string;
  status: string;
  daily_limit?: number | null;
  sent_today?: number | null;
  pending_count?: number | null;
  in_progress_count?: number | null;
  replied_count?: number | null;
  completed_count?: number | null;
  failed_count?: number | null;
  total_recipients?: number | null;
  account_id?: number | null;
  account_ids?: number[];
  accounts?: Array<{
    id: number;
    telegram_username?: string | null;
    telegram_name?: string | null;
    phone?: string | null;
    sent_today?: number | null;
    daily_limit?: number | null;
  }>;
  steps?: CampaignStepRaw[];
  custom_step_templates?: Record<string, unknown> | null;
  leadgen_enabled?: boolean | number | null;
  leadgen_daily_quota?: number | null;
  leadgen_sources?: string[];
  recipients?: CampaignRecipientRaw[];
  reply_rate_pct?: number | null;
  segment?: string | null;
  language?: string | null;
}

export interface ScheduleDayConfig {
  enabled: boolean;
  start: string;
  end: string;
}

export interface OutreachScheduleData {
  timezone: string;
  days: Record<string, ScheduleDayConfig>;
  autopilot_enabled?: boolean;
  within_window?: boolean;
  next_run_at?: string | null;
  next_run_label?: string | null;
  last_tick_at?: string | null;
}

interface CsvPreviewResult {
  headers: string[];
  sample_rows: Array<Record<string, string>>;
  detected_mapping: Record<string, string>;
  total_rows: number;
}

interface StudioStepDraft {
  id: string;
  delay_hours: number;
  template_text: string;
  image_url?: string | null;
}

export const LEADGEN_SOURCES: Array<{ key: string; label: string }> = [
  { key: "tg_ad_spy", label: "TG Ad Spy" },
  { key: "tg_channel_graph", label: "TG Channel Graph" },
  { key: "meta_ad_leads", label: "Meta Ad Leads" },
  { key: "yc_ph_leads", label: "YC / Product Hunt" },
  { key: "job_monitor", label: "Job Monitor" },
];

const DAILY_LIMIT_PRESETS = [10, 20, 30, 50];

const VARIABLE_CHIPS: Array<{ token: string; hint: string }> = [
  { token: "{name}", hint: "Имя лида" },
  { token: "{company}", hint: "Компания" },
  { token: "{username}", hint: "@username" },
  { token: "{audience}", hint: "Аудитория" },
  { token: "{hook}", hint: "Персональный хук" },
  { token: "{Привет|Добрый день|Здравствуйте}", hint: "Спинтакс приветствия" },
];

const TARGET_CSV_FIELD_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "", label: "— Не импортировать —" },
  { value: "username", label: "Telegram @username" },
  { value: "phone", label: "Телефон" },
  { value: "name", label: "Имя контакта" },
  { value: "company", label: "Компания / бренд" },
  { value: "hook", label: "Хук ({hook})" },
  { value: "audience", label: "Аудитория ({audience})" },
  { value: "category", label: "Ниша / категория" },
  { value: "website", label: "Сайт" },
  { value: "note", label: "Заметка / контекст" },
  { value: "step1_text", label: "Текст Step 1 (перс.)" },
  { value: "step2_text", label: "Текст Follow-up 1" },
  { value: "step3_text", label: "Текст Follow-up 2" },
  { value: "their_angle", label: "Their Angle" },
  { value: "our_angle", label: "Our Angle" },
  { value: "telegram_user_id", label: "Telegram User ID" },
];

const SCHEDULE_DAY_ORDER: Array<{ key: string; short: string; label: string }> = [
  { key: "mon", short: "Пн", label: "Понедельник" },
  { key: "tue", short: "Вт", label: "Вторник" },
  { key: "wed", short: "Ср", label: "Среда" },
  { key: "thu", short: "Чт", label: "Четверг" },
  { key: "fri", short: "Пт", label: "Пятница" },
  { key: "sat", short: "Сб", label: "Суббота" },
  { key: "sun", short: "Вс", label: "Воскресенье" },
];

const TIMEZONE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "UTC", label: "UTC" },
  { value: "Europe/Moscow", label: "Europe/Moscow (MSK, UTC+3)" },
  { value: "Europe/Berlin", label: "Europe/Berlin (CET/CEST)" },
  { value: "Europe/London", label: "Europe/London (GMT/BST)" },
  { value: "Asia/Dubai", label: "Asia/Dubai (GST, UTC+4)" },
  { value: "America/New_York", label: "America/New_York (EST/EDT)" },
];

const STAGE_FILTER_OPTIONS: Array<{ key: string; label: string }> = [
  { key: "", label: "Все стадии" },
  { key: "new", label: "Лид" },
  { key: "talking", label: "Разговор" },
  { key: "waiting", label: "Ждём" },
  { key: "won", label: "Выигран" },
];

const STAGE_LABELS: Record<string, string> = {
  new: "Лид",
  talking: "Разговор",
  call_scheduled: "Созвон",
  waiting: "Ждём",
  on_hold: "На паузе",
  won: "Выигран",
  lost: "Проигран",
};

const LEGACY_BRAND_RX = /\bCreator\s*OS\b|creatoros/i;

export function hasLegacyBrand(text: string): boolean {
  return LEGACY_BRAND_RX.test(String(text || ""));
}

export function stepLabel(order: number, delayHours: number): string {
  if (order <= 1) return "Step 1 (сразу, step == 0)";
  const days =
    delayHours >= 24 && delayHours % 24 === 0 ? `${delayHours / 24} дн.` : `${delayHours}ч`;
  return `Follow-up ${order - 1} (+${days} при тишине)`;
}

export function resolveCampaignSteps(
  camp: CampaignRaw | null,
): Array<{ stepOrder: number; delayHours: number; label: string; text: string; imageUrl?: string | null }> {
  if (!camp) return [];
  const rawSteps = Array.isArray(camp.steps) ? [...camp.steps] : [];
  rawSteps.sort((a, b) => Number(a.step_order || 1) - Number(b.step_order || 1));
  const custom = (camp.custom_step_templates || {}) as Record<string, unknown>;
  if (!rawSteps.length) {
    return [
      {
        stepOrder: 1,
        delayHours: 0,
        label: "Step 1 (сразу, step == 0)",
        text: String(custom.step1 || custom.step1_text || ""),
      },
    ];
  }
  return rawSteps.map((s, idx) => {
    const order = Number(s.step_order || idx + 1);
    const delay = order === 1 ? 0 : Math.max(0, Number(s.delay_hours ?? 48));
    const customKey = `step${order}`;
    const customVal = custom[customKey] ?? custom[`${customKey}_text`];
    const overrideText =
      typeof customVal === "string"
        ? customVal
        : customVal && typeof customVal === "object" && "template_text" in customVal
          ? String((customVal as { template_text?: unknown }).template_text || "")
          : "";
    return {
      stepOrder: order,
      delayHours: delay,
      label: stepLabel(order, delay),
      text: overrideText || String(s.template_text || s.text || ""),
      imageUrl: s.image_url ?? null,
    };
  });
}

const STUDIO_BACKDROP_STYLE: React.CSSProperties = {
  position: "fixed",
  inset: 0,
  zIndex: 280,
  display: "flex",
  alignItems: "center",
  justifyContent: "center",
  padding: 16,
};

const STUDIO_MODAL_STYLE: React.CSSProperties = {
  maxWidth: 780,
  width: "calc(100vw - 32px)",
  maxHeight: "88vh",
  display: "flex",
  flexDirection: "column",
  overflow: "hidden",
  borderRadius: 16,
  background: "var(--bg-list)",
  border: "1px solid var(--hairline-strong)",
  boxShadow: "var(--shadow-popover)",
};

const STUDIO_HEADER_STYLE: React.CSSProperties = {
  flexShrink: 0,
  padding: "16px 22px",
  borderBottom: "1px solid var(--hairline)",
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  gap: 12,
};

const STUDIO_BODY_STYLE: React.CSSProperties = {
  flex: 1,
  minHeight: 0,
  overflowY: "auto",
  padding: "18px 22px",
  display: "flex",
  flexDirection: "column",
  gap: 20,
};

const STUDIO_FOOTER_STYLE: React.CSSProperties = {
  flexShrink: 0,
  padding: "14px 22px",
  borderTop: "1px solid var(--hairline)",
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  gap: 10,
  flexWrap: "wrap",
  background: "var(--bg-list)",
};

const SECTION_CARD_STYLE: React.CSSProperties = {
  padding: "14px 16px",
  borderRadius: 12,
  background: "var(--bg-surface)",
  border: "1px solid var(--hairline)",
  display: "flex",
  flexDirection: "column",
  gap: 12,
};

function FieldLabel({ children, hint }: { children: React.ReactNode; hint?: string }) {
  return (
    <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", gap: 8 }}>
      <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-secondary)" }}>{children}</span>
      {hint ? <span style={{ fontSize: 11, color: "var(--text-muted)" }}>{hint}</span> : null}
    </div>
  );
}

/* ==================== RECIPIENT IMPORTER (CRM + CSV) ==================== */

interface RecipientImporterProps {
  campaignId: number | null;
  existingRecipients?: CampaignRecipientRaw[];
  pendingLeadIds?: number[];
  onPendingLeadIdsChange?: (ids: number[]) => void;
  pendingCsvPayload?: { csv_text: string; column_mapping: Record<string, string>; total_rows: number } | null;
  onPendingCsvPayloadChange?: (
    payload: { csv_text: string; column_mapping: Record<string, string>; total_rows: number } | null,
  ) => void;
  onImported?: () => void;
  onToast: (msg: string, kind?: "ok" | "error") => void;
}

export function RecipientImporter({
  campaignId,
  existingRecipients = [],
  pendingLeadIds,
  onPendingLeadIdsChange,
  pendingCsvPayload,
  onPendingCsvPayloadChange,
  onImported,
  onToast,
}: RecipientImporterProps) {
  const [sourceTab, setSourceTab] = useState<"leads" | "csv">("leads");

  // CRM Leads state
  const [leads, setLeads] = useState<LeadItem[]>([]);
  const [leadsLoading, setLeadsLoading] = useState<boolean>(false);
  const [leadsLoaded, setLeadsLoaded] = useState<boolean>(false);
  const [stageFilter, setStageFilter] = useState<string>("");
  const [leadQuery, setLeadQuery] = useState<string>("");
  const [selectedLeadIds, setSelectedLeadIds] = useState<number[]>(pendingLeadIds || []);
  const [submittingLeads, setSubmittingLeads] = useState<boolean>(false);

  // CSV state
  const [csvText, setCsvText] = useState<string>(pendingCsvPayload?.csv_text || "");
  const [preview, setPreview] = useState<CsvPreviewResult | null>(null);
  const [previewLoading, setPreviewLoading] = useState<boolean>(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  // Maps csvHeaderName -> targetField (e.g. { "Telegram Handle": "username" })
  const [headerToTarget, setHeaderToTarget] = useState<Record<string, string>>({});
  const [importingCsv, setImportingCsv] = useState<boolean>(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (pendingLeadIds) setSelectedLeadIds(pendingLeadIds);
  }, [pendingLeadIds]);

  const loadLeads = useCallback(async () => {
    setLeadsLoading(true);
    try {
      const list = await fetchLeadsApi();
      setLeads(Array.isArray(list) ? list : []);
      setLeadsLoaded(true);
    } catch (err) {
      onToast(err instanceof Error ? err.message : "Не удалось загрузить лидов CRM", "error");
    } finally {
      setLeadsLoading(false);
    }
  }, [onToast]);

  useEffect(() => {
    if (sourceTab === "leads" && !leadsLoaded && !leadsLoading) {
      void loadLeads();
    }
  }, [sourceTab, leadsLoaded, leadsLoading, loadLeads]);

  const existingLeadSet = useMemo(() => {
    const ids = new Set<number>();
    const handles = new Set<string>();
    for (const r of existingRecipients) {
      if (r.lead_id != null) ids.add(Number(r.lead_id));
      if (r.username) handles.add(String(r.username).replace(/^@+/, "").toLowerCase());
    }
    return { ids, handles };
  }, [existingRecipients]);

  const filteredLeads = useMemo(() => {
    const q = leadQuery.trim().toLowerCase();
    return leads.filter((ld) => {
      if (stageFilter && String(ld.status || "").toLowerCase() !== stageFilter) {
        return false;
      }
      if (!q) return true;
      const hay = [ld.name, ld.company, ld.username, ld.phone, ld.niche]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [leads, stageFilter, leadQuery]);

  const updateLeadSelection = useCallback(
    (nextIds: number[]) => {
      setSelectedLeadIds(nextIds);
      onPendingLeadIdsChange?.(nextIds);
    },
    [onPendingLeadIdsChange],
  );

  const toggleLead = useCallback(
    (leadId: number) => {
      const exists = selectedLeadIds.includes(leadId);
      const next = exists ? selectedLeadIds.filter((id) => id !== leadId) : [...selectedLeadIds, leadId];
      updateLeadSelection(next);
    },
    [selectedLeadIds, updateLeadSelection],
  );

  const selectAllFiltered = useCallback(() => {
    const merged = new Set(selectedLeadIds);
    for (const ld of filteredLeads) {
      if (!existingLeadSet.ids.has(Number(ld.id))) {
        merged.add(Number(ld.id));
      }
    }
    updateLeadSelection(Array.from(merged));
  }, [filteredLeads, existingLeadSet.ids, selectedLeadIds, updateLeadSelection]);

  const buildTargetColumnMapping = useCallback((h2t: Record<string, string>): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const [header, target] of Object.entries(h2t)) {
      if (target && !out[target]) {
        out[target] = header;
      }
    }
    return out;
  }, []);

  const runCsvPreview = useCallback(
    async (rawText: string) => {
      const trimmed = rawText.trim();
      if (!trimmed) {
        setPreview(null);
        setPreviewError(null);
        setHeaderToTarget({});
        onPendingCsvPayloadChange?.(null);
        return;
      }
      setPreviewLoading(true);
      setPreviewError(null);
      try {
        const res = await apiFetch<CsvPreviewResult>("/api/campaigns/preview-csv", {
          method: "POST",
          body: { csv_text: trimmed },
        });
        setPreview(res);
        const initialMap: Record<string, string> = {};
        if (res?.detected_mapping) {
          for (const [targetField, colHeader] of Object.entries(res.detected_mapping)) {
            if (colHeader) initialMap[colHeader] = targetField;
          }
        }
        setHeaderToTarget(initialMap);
        onPendingCsvPayloadChange?.({
          csv_text: trimmed,
          column_mapping: buildTargetColumnMapping(initialMap),
          total_rows: Number(res?.total_rows || 0),
        });
      } catch (err) {
        setPreview(null);
        setPreviewError(err instanceof Error ? err.message : "Не удалось разобрать CSV");
      } finally {
        setPreviewLoading(false);
      }
    },
    [buildTargetColumnMapping, onPendingCsvPayloadChange],
  );

  useEffect(() => {
    if (sourceTab !== "csv") return;
    if (!csvText.trim()) {
      setPreview(null);
      setPreviewError(null);
      return;
    }
    const timer = window.setTimeout(() => {
      void runCsvPreview(csvText);
    }, 350);
    return () => window.clearTimeout(timer);
  }, [csvText, sourceTab, runCsvPreview]);

  const handleLoadSampleCsv = useCallback(async () => {
    setPreviewLoading(true);
    try {
      const res = await apiFetch<{ csv_text?: string }>("/api/campaigns/sample-csv");
      const text = String(res?.csv_text || "").trim();
      if (!text) {
        onToast("Пример CSV пустой", "error");
        return;
      }
      setCsvText(text);
      await runCsvPreview(text);
      onToast("Загружен пример CSV SoftUGC", "ok");
    } catch (err) {
      onToast(err instanceof Error ? err.message : "Не удалось загрузить пример CSV", "error");
    } finally {
      setPreviewLoading(false);
    }
  }, [onToast, runCsvPreview]);

  const handleFilePick = useCallback(
    (ev: React.ChangeEvent<HTMLInputElement>) => {
      const file = ev.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        const content = typeof reader.result === "string" ? reader.result : "";
        setCsvText(content);
        void runCsvPreview(content);
      };
      reader.onerror = () => {
        onToast("Ошибка чтения файла CSV", "error");
      };
      reader.readAsText(file, "utf-8");
      ev.target.value = "";
    },
    [onToast, runCsvPreview],
  );

  const handleChangeHeaderMapping = useCallback(
    (header: string, targetField: string) => {
      setHeaderToTarget((prev) => {
        const next: Record<string, string> = {};
        for (const [h, t] of Object.entries(prev)) {
          if (targetField && t === targetField && h !== header) continue;
          next[h] = t;
        }
        if (targetField) {
          next[header] = targetField;
        } else {
          delete next[header];
        }
        if (csvText.trim()) {
          onPendingCsvPayloadChange?.({
            csv_text: csvText.trim(),
            column_mapping: buildTargetColumnMapping(next),
            total_rows: Number(preview?.total_rows || 0),
          });
        }
        return next;
      });
    },
    [buildTargetColumnMapping, csvText, onPendingCsvPayloadChange, preview?.total_rows],
  );

  const handleSubmitFromLeads = useCallback(async () => {
    if (!campaignId) return;
    if (!selectedLeadIds.length) {
      onToast("Выберите хотя бы одного лида", "error");
      return;
    }
    setSubmittingLeads(true);
    try {
      const res = await apiFetch<{ imported?: number; skipped?: number }>(
        `/api/campaigns/${campaignId}/from-leads`,
        {
          method: "POST",
          body: { lead_ids: selectedLeadIds },
        },
      );
      const count = Number(res?.imported ?? selectedLeadIds.length);
      updateLeadSelection([]);
      onToast(`Добавлено в кампанию: ${count} лидов`, "ok");
      onImported?.();
    } catch (err) {
      onToast(err instanceof Error ? err.message : "Не удалось добавить лидов", "error");
    } finally {
      setSubmittingLeads(false);
    }
  }, [campaignId, onImported, onToast, selectedLeadIds, updateLeadSelection]);

  const handleSubmitCsv = useCallback(async () => {
    if (!campaignId) return;
    const trimmed = csvText.trim();
    if (!trimmed) {
      onToast("Вставьте CSV или выберите файл", "error");
      return;
    }
    setImportingCsv(true);
    try {
      const mapping = buildTargetColumnMapping(headerToTarget);
      const res = await apiFetch<{ imported?: number; total_recipients?: number }>(
        `/api/campaigns/${campaignId}/csv`,
        {
          method: "POST",
          body: {
            csv_text: trimmed,
            ...(Object.keys(mapping).length ? { column_mapping: mapping } : {}),
          },
        },
      );
      const count = Number(res?.imported ?? 0);
      setCsvText("");
      setPreview(null);
      setHeaderToTarget({});
      onPendingCsvPayloadChange?.(null);
      onToast(`Импортировано из CSV: ${count} получателей`, "ok");
      onImported?.();
    } catch (err) {
      onToast(err instanceof Error ? err.message : "Ошибка импорта CSV", "error");
    } finally {
      setImportingCsv(false);
    }
  }, [
    buildTargetColumnMapping,
    campaignId,
    csvText,
    headerToTarget,
    onImported,
    onPendingCsvPayloadChange,
    onToast,
  ]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
        <div className="seg-control" role="tablist" aria-label="Источник получателей">
          <button
            type="button"
            role="tab"
            aria-selected={sourceTab === "leads"}
            className={`seg-btn ${sourceTab === "leads" ? "active" : ""}`}
            onClick={() => setSourceTab("leads")}
          >
            <Users size={13} style={{ marginRight: 5, verticalAlign: "-2px" }} />
            Из лидов CRM
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={sourceTab === "csv"}
            className={`seg-btn ${sourceTab === "csv" ? "active" : ""}`}
            onClick={() => setSourceTab("csv")}
          >
            <FileSpreadsheet size={13} style={{ marginRight: 5, verticalAlign: "-2px" }} />
            Импорт CSV
          </button>
        </div>

        {campaignId != null ? (
          <span className="status-chip-sm">Сейчас в кампании: {existingRecipients.length}</span>
        ) : (
          <span className="status-chip-sm">
            {selectedLeadIds.length > 0 || (preview?.total_rows || 0) > 0
              ? `К добавлению после создания: ${selectedLeadIds.length} CRM · ${preview?.total_rows || 0} CSV`
              : "Опционально — можно добавить позже"}
          </span>
        )}
      </div>

      {sourceTab === "leads" ? (
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
            <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
              {STAGE_FILTER_OPTIONS.map((st) => (
                <button
                  key={st.key || "all"}
                  type="button"
                  className={`seg-btn ${stageFilter === st.key ? "active" : ""}`}
                  style={{ border: "1px solid var(--hairline)" }}
                  onClick={() => setStageFilter(st.key)}
                >
                  {st.label}
                </button>
              ))}
            </div>
            <div className="mini-search" style={{ width: 200 }}>
              <Search size={13} style={{ color: "var(--text-muted)", flexShrink: 0 }} />
              <input
                type="search"
                value={leadQuery}
                onChange={(e) => setLeadQuery(e.target.value)}
                placeholder="Имя, @ник, компания..."
                aria-label="Поиск лидов CRM"
              />
            </div>
          </div>

          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
              <button type="button" className="btn-subtle" onClick={selectAllFiltered}>
                Выбрать все ({filteredLeads.length})
              </button>
              {selectedLeadIds.length > 0 ? (
                <button type="button" className="btn-subtle" onClick={() => updateLeadSelection([])}>
                  Снять ({selectedLeadIds.length})
                </button>
              ) : null}
            </div>
            {campaignId != null ? (
              <button
                type="button"
                className="btn-primary v7-btn-primary"
                disabled={submittingLeads || selectedLeadIds.length === 0}
                onClick={() => void handleSubmitFromLeads()}
              >
                {submittingLeads ? "Добавление…" : `Добавить выбранных (${selectedLeadIds.length})`}
              </button>
            ) : null}
          </div>

          <div
            style={{
              maxHeight: 240,
              overflowY: "auto",
              border: "1px solid var(--hairline)",
              borderRadius: 10,
              background: "var(--bg-list)",
            }}
          >
            {leadsLoading ? (
              <div className="v7-empty-hint" style={{ padding: "14px 16px" }}>
                Загрузка лидов CRM…
              </div>
            ) : !filteredLeads.length ? (
              <div className="v7-empty-hint" style={{ padding: "14px 16px" }}>
                Подходящих лидов не найдено
              </div>
            ) : (
              filteredLeads.map((ld) => {
                const lid = Number(ld.id);
                const checked = selectedLeadIds.includes(lid);
                const cleanUname = String(ld.username || "").replace(/^@+/, "").toLowerCase();
                const alreadyIn =
                  existingLeadSet.ids.has(lid) || (Boolean(cleanUname) && existingLeadSet.handles.has(cleanUname));
                const stageText = STAGE_LABELS[String(ld.status || "new")] || String(ld.status || "Лид");
                const contactLabel = ld.username
                  ? `@${String(ld.username).replace(/^@+/, "")}`
                  : ld.phone || `ID ${ld.telegram_user_id || ld.id}`;

                return (
                  <label
                    key={lid}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 10,
                      padding: "8px 12px",
                      borderBottom: "1px solid var(--hairline)",
                      cursor: "pointer",
                      background: checked ? "var(--accent-soft)" : "transparent",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 9, minWidth: 0 }}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleLead(lid)}
                        style={{ accentColor: "var(--accent)", flexShrink: 0 }}
                      />
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 13, fontWeight: 500, color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {ld.name || contactLabel}
                          {ld.company ? ` · ${ld.company}` : ""}
                        </div>
                        <div style={{ fontSize: 11.5, color: "var(--text-secondary)", fontFamily: "var(--font-mono)" }}>
                          {contactLabel}
                        </div>
                      </div>
                    </div>
                    <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                      {alreadyIn ? <span className="status-chip-sm ok">Уже в базе</span> : null}
                      <span className="status-chip-sm">{stageText}</span>
                    </div>
                  </label>
                );
              })
            )}
          </div>
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <input
                ref={fileInputRef}
                type="file"
                accept=".csv,.txt,text/csv,text/plain"
                style={{ display: "none" }}
                onChange={handleFilePick}
              />
              <button
                type="button"
                className="btn-subtle"
                onClick={() => fileInputRef.current?.click()}
              >
                <Upload size={13} />
                Выбрать .csv / .txt
              </button>
              <button
                type="button"
                className="btn-subtle"
                onClick={() => void handleLoadSampleCsv()}
              >
                Пример CSV
              </button>
              {preview ? (
                <span className="status-chip-sm ok">Строк к импорту: {preview.total_rows}</span>
              ) : previewLoading ? (
                <span className="status-chip-sm">Разбор CSV…</span>
              ) : null}
            </div>

            {campaignId != null ? (
              <button
                type="button"
                className="btn-primary v7-btn-primary"
                disabled={importingCsv || !csvText.trim() || Boolean(previewError)}
                onClick={() => void handleSubmitCsv()}
              >
                {importingCsv ? "Импорт…" : "Импортировать CSV"}
              </button>
            ) : null}
          </div>

          <textarea
            className="who-is-editor"
            rows={4}
            value={csvText}
            onChange={(e) => setCsvText(e.target.value)}
            placeholder={"name,username,company,hook\nAnna,@anna_ugc,GlowSkin,Видел ваши недавние ролики..."}
            style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}
          />

          {previewError ? <div className="v7-dryrun-error">{previewError}</div> : null}

          {preview && preview.headers.length > 0 ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              <div style={{ fontSize: 11.5, fontWeight: 600, color: "var(--text-secondary)" }}>
                Маппинг колонок CSV ({preview.headers.length}):
              </div>
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fill, minmax(210px, 1fr))",
                  gap: 8,
                }}
              >
                {preview.headers.map((header) => (
                  <div
                    key={header}
                    style={{
                      padding: "7px 9px",
                      borderRadius: 8,
                      background: "var(--bg-list)",
                      border: "1px solid var(--hairline)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 4,
                    }}
                  >
                    <span
                      style={{
                        fontSize: 11.5,
                        fontWeight: 600,
                        color: "var(--text-primary)",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                      title={header}
                    >
                      {header}
                    </span>
                    <select
                      className="modal-input"
                      style={{ height: 28, fontSize: 12, padding: "0 6px" }}
                      value={headerToTarget[header] || ""}
                      onChange={(e) => handleChangeHeaderMapping(header, e.target.value)}
                    >
                      {TARGET_CSV_FIELD_OPTIONS.map((opt) => (
                        <option key={opt.value || "skip"} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              </div>

              {preview.sample_rows.length > 0 ? (
                <div
                  style={{
                    overflowX: "auto",
                    border: "1px solid var(--hairline)",
                    borderRadius: 10,
                    background: "var(--bg-list)",
                  }}
                >
                  <table className="crm-table" style={{ fontSize: 12 }}>
                    <thead>
                      <tr>
                        {preview.headers.map((h) => (
                          <th key={h} style={{ padding: "7px 10px" }}>
                            {h}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {preview.sample_rows.map((row, idx) => (
                        <tr key={idx} style={{ cursor: "default" }}>
                          {preview.headers.map((h) => (
                            <td
                              key={h}
                              style={{
                                padding: "6px 10px",
                                maxWidth: 180,
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {row[h] || "—"}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}

/* ==================== CAMPAIGN STUDIO MODAL (CREATE & EDIT) ==================== */

export interface CampaignStudioModalProps {
  open: boolean;
  mode: "create" | "edit";
  campaignId?: number | null;
  initialCampaign?: CampaignRaw | null;
  accounts: AccountItem[];
  onClose: () => void;
  onSaved: (saved: CampaignRaw | null, action: "created" | "updated" | "deleted") => void;
  onToast: (msg: string, kind?: "ok" | "error") => void;
}

export function CampaignStudioModal({
  open,
  mode,
  campaignId,
  initialCampaign,
  accounts,
  onClose,
  onSaved,
  onToast,
}: CampaignStudioModalProps) {
  const [loadingDetail, setLoadingDetail] = useState<boolean>(false);
  const [loadedCampaign, setLoadedCampaign] = useState<CampaignRaw | null>(null);

  // Section 1: Основное
  const [name, setName] = useState<string>("");
  const [status, setStatus] = useState<string>("draft");
  const [dailyLimit, setDailyLimit] = useState<number>(20);
  const [leadgenEnabled, setLeadgenEnabled] = useState<boolean>(false);
  const [leadgenDailyQuota, setLeadgenDailyQuota] = useState<number>(20);
  const [leadgenSources, setLeadgenSources] = useState<string[]>([]);

  // Section 2: Пул аккаунтов
  const [selectedAccountIds, setSelectedAccountIds] = useState<number[]>([]);

  // Section 3: Цепочка шагов
  const [steps, setSteps] = useState<StudioStepDraft[]>([
    { id: "step-1", delay_hours: 0, template_text: "" },
  ]);
  const [activeStepIdx, setActiveStepIdx] = useState<number>(0);
  const textareaRefs = useRef<Record<number, HTMLTextAreaElement | null>>({});

  // Custom template extras (if present / optional)
  const [showcaseUrl, setShowcaseUrl] = useState<string>("");
  const [systemPrompt, setSystemPrompt] = useState<string>("");
  const [showAdvancedTemplates, setShowAdvancedTemplates] = useState<boolean>(false);

  // Section 4: Pending recipients when creating
  const [pendingLeadIds, setPendingLeadIds] = useState<number[]>([]);
  const [pendingCsvPayload, setPendingCsvPayload] = useState<{
    csv_text: string;
    column_mapping: Record<string, string>;
    total_rows: number;
  } | null>(null);

  // Footer states
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [confirmDelete, setConfirmDelete] = useState<boolean>(false);
  const [deleting, setDeleting] = useState<boolean>(false);

  const hydrateFromCampaign = useCallback(
    (camp: CampaignRaw | null) => {
      if (!camp) return;
      setLoadedCampaign(camp);
      setName(camp.name || "");
      setStatus(camp.status || "draft");
      setDailyLimit(Math.max(1, Number(camp.daily_limit ?? 20)));
      setLeadgenEnabled(Boolean(camp.leadgen_enabled));
      setLeadgenDailyQuota(
        camp.leadgen_daily_quota != null ? Math.max(0, Number(camp.leadgen_daily_quota)) : 20,
      );
      setLeadgenSources(Array.isArray(camp.leadgen_sources) ? camp.leadgen_sources : []);

      const accIds =
        Array.isArray(camp.account_ids) && camp.account_ids.length
          ? camp.account_ids.map(Number)
          : camp.account_id != null
            ? [Number(camp.account_id)]
            : [];
      setSelectedAccountIds(accIds);

      const resolved = resolveCampaignSteps(camp);
      if (resolved.length) {
        setSteps(
          resolved.map((st, idx) => ({
            id: `step-${idx + 1}-${st.stepOrder}`,
            delay_hours: idx === 0 ? 0 : Math.max(1, Number(st.delayHours || 48)),
            template_text: st.text || "",
            image_url: st.imageUrl ?? null,
          })),
        );
      } else {
        setSteps([{ id: "step-1", delay_hours: 0, template_text: "" }]);
      }

      const custom = (camp.custom_step_templates || {}) as Record<string, unknown>;
      const scUrl = typeof custom.showcase_url === "string" ? custom.showcase_url : "";
      const sysPrompt =
        typeof custom.system_prompt === "string"
          ? custom.system_prompt
          : typeof custom.editable_prompt_override === "string"
            ? custom.editable_prompt_override
            : "";
      setShowcaseUrl(scUrl);
      setSystemPrompt(sysPrompt);
      setShowAdvancedTemplates(Boolean(scUrl || sysPrompt));
    },
    [],
  );

  useEffect(() => {
    if (!open) return;
    setConfirmDelete(false);
    setSubmitting(false);
    setDeleting(false);
    setActiveStepIdx(0);
    setPendingLeadIds([]);
    setPendingCsvPayload(null);

    if (mode === "create") {
      const activeIds = accounts.filter((a) => !isAccountDead(a)).map((a) => Number(a.id));
      setLoadedCampaign(null);
      setName("");
      setStatus("draft");
      setDailyLimit(20);
      setLeadgenEnabled(false);
      setLeadgenDailyQuota(20);
      setLeadgenSources([]);
      setSelectedAccountIds(activeIds);
      setSteps([
        {
          id: "step-1",
          delay_hours: 0,
          template_text:
            "Привет, {name}! Увидел {company} — хотим предложить короткий тест UGC-креативов под ключ через SoftUGC.",
        },
        {
          id: "step-2",
          delay_hours: 48,
          template_text:
            "{name}, возвращаюсь к сообщению выше по {company} — удобно глянуть 3 релевантных примера?",
        },
      ]);
      setShowcaseUrl("");
      setSystemPrompt("");
      setShowAdvancedTemplates(false);
      return;
    }

    if (initialCampaign) {
      hydrateFromCampaign(initialCampaign);
    }

    if (campaignId != null) {
      let cancelled = false;
      setLoadingDetail(true);
      apiFetch<CampaignRaw>(`/api/campaigns/${campaignId}`)
        .then((full) => {
          if (!cancelled && full) {
            hydrateFromCampaign(full);
          }
        })
        .catch((err) => {
          if (!cancelled) {
            onToast(err instanceof Error ? err.message : "Не удалось загрузить детали кампании", "error");
          }
        })
        .finally(() => {
          if (!cancelled) setLoadingDetail(false);
        });
      return () => {
        cancelled = true;
      };
    }
  }, [open, mode, campaignId, initialCampaign, accounts, hydrateFromCampaign, onToast]);

  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const activeAccounts = useMemo(() => accounts.filter((a) => !isAccountDead(a)), [accounts]);

  const poolCapacity = useMemo(() => {
    const selectedSet = new Set(selectedAccountIds.map(Number));
    return accounts
      .filter((a) => selectedSet.has(Number(a.id)))
      .reduce((sum, a) => sum + Math.max(1, Number(a.daily_limit ?? 20)), 0);
  }, [accounts, selectedAccountIds]);

  const brandViolations = useMemo(() => {
    const hits: string[] = [];
    if (hasLegacyBrand(name)) hits.push("названии кампании");
    steps.forEach((st, idx) => {
      if (hasLegacyBrand(st.template_text)) {
        hits.push(idx === 0 ? "Step 1" : `Follow-up ${idx}`);
      }
    });
    if (hasLegacyBrand(systemPrompt) || hasLegacyBrand(showcaseUrl)) {
      hits.push("доп. шаблонах");
    }
    return hits;
  }, [name, steps, systemPrompt, showcaseUrl]);

  const toggleAccount = useCallback((accId: number) => {
    setSelectedAccountIds((prev) =>
      prev.includes(accId) ? prev.filter((id) => id !== accId) : [...prev, accId],
    );
  }, []);

  const toggleLeadgenSource = useCallback((srcKey: string) => {
    setLeadgenSources((prev) =>
      prev.includes(srcKey) ? prev.filter((s) => s !== srcKey) : [...prev, srcKey],
    );
  }, []);

  const insertTokenAtCursor = useCallback(
    (token: string) => {
      const targetIdx = activeStepIdx >= 0 && activeStepIdx < steps.length ? activeStepIdx : 0;
      const el = textareaRefs.current[targetIdx];
      setSteps((prev) =>
        prev.map((st, idx) => {
          if (idx !== targetIdx) return st;
          const current = st.template_text || "";
          if (el && typeof el.selectionStart === "number" && typeof el.selectionEnd === "number") {
            const start = el.selectionStart;
            const end = el.selectionEnd;
            const updated = `${current.slice(0, start)}${token}${current.slice(end)}`;
            const nextPos = start + token.length;
            window.requestAnimationFrame(() => {
              el.focus();
              el.setSelectionRange(nextPos, nextPos);
            });
            return { ...st, template_text: updated };
          }
          const sep = current && !current.endsWith(" ") && !current.endsWith("\n") ? " " : "";
          return { ...st, template_text: `${current}${sep}${token}` };
        }),
      );
    },
    [activeStepIdx, steps.length],
  );

  const handleAddFollowUp = useCallback(() => {
    setSteps((prev) => {
      const nextIdx = prev.length;
      const nextDelay = nextIdx === 1 ? 48 : 72;
      return [
        ...prev,
        {
          id: `step-${Date.now()}-${nextIdx}`,
          delay_hours: nextDelay,
          template_text: "",
        },
      ];
    });
    setActiveStepIdx(steps.length);
  }, [steps.length]);

  const handleRemoveFollowUp = useCallback((idx: number) => {
    if (idx === 0) return; // Step 1 locked
    setSteps((prev) => prev.filter((_, i) => i !== idx));
    setActiveStepIdx((prevIdx) => Math.max(0, prevIdx >= idx ? prevIdx - 1 : prevIdx));
  }, []);

  const refreshDetailAfterImport = useCallback(async () => {
    if (campaignId == null) return;
    try {
      const fresh = await apiFetch<CampaignRaw>(`/api/campaigns/${campaignId}`);
      if (fresh) setLoadedCampaign(fresh);
      onSaved(fresh || null, "updated");
    } catch {
      /* ignore */
    }
  }, [campaignId, onSaved]);

  const handleSubmit = useCallback(
    async (ev: React.FormEvent) => {
      ev.preventDefault();
      const cleanName = name.trim();
      if (!cleanName) {
        onToast("Укажите название кампании", "error");
        return;
      }
      if (!steps[0]?.template_text.trim()) {
        onToast("Заполните текст Step 1 (первого сообщения)", "error");
        return;
      }
      if (brandViolations.length > 0) {
        onToast("Sacred Rule 1: уберите устаревшее упоминание CreatorOS", "error");
        return;
      }

      const normalizedSteps = steps
        .map((st, idx) => ({
          step_order: idx + 1,
          delay_hours: idx === 0 ? 0 : Math.max(1, Number(st.delay_hours) || 48),
          template_text: st.template_text.trim(),
          ...(st.image_url ? { image_url: st.image_url } : {}),
        }))
        .filter((st, idx) => idx === 0 || Boolean(st.template_text));

      const cleanLimit = Math.min(500, Math.max(1, Math.round(Number(dailyLimit) || 20)));
      const cleanQuota = Math.min(500, Math.max(0, Math.round(Number(leadgenDailyQuota) || 0)));

      setSubmitting(true);
      try {
        const payload = {
          name: cleanName,
          status,
          daily_limit: cleanLimit,
          account_id: selectedAccountIds[0] ?? null,
          account_ids: selectedAccountIds,
          leadgen_enabled: leadgenEnabled,
          leadgen_daily_quota: cleanQuota,
          leadgen_sources: leadgenSources,
          steps: normalizedSteps,
        };

        let result: CampaignRaw;
        if (mode === "create") {
          result = await apiFetch<CampaignRaw>("/api/campaigns", {
            method: "POST",
            body: payload,
          });
          if (result?.id && pendingLeadIds.length > 0) {
            await apiFetch(`/api/campaigns/${result.id}/from-leads`, {
              method: "POST",
              body: { lead_ids: pendingLeadIds },
            });
          }
          if (result?.id && pendingCsvPayload?.csv_text) {
            await apiFetch(`/api/campaigns/${result.id}/csv`, {
              method: "POST",
              body: {
                csv_text: pendingCsvPayload.csv_text,
                ...(Object.keys(pendingCsvPayload.column_mapping).length
                  ? { column_mapping: pendingCsvPayload.column_mapping }
                  : {}),
              },
            });
          }
          if (result?.id && (showcaseUrl.trim() || systemPrompt.trim())) {
            await apiFetch(`/api/campaigns/${result.id}/templates`, {
              method: "PUT",
              body: {
                ...(showcaseUrl.trim() ? { showcase_url: showcaseUrl.trim() } : {}),
                ...(systemPrompt.trim() ? { system_prompt: systemPrompt.trim() } : {}),
              },
            });
          }
          onToast("Кампания создана", "ok");
          onSaved(result, "created");
          onClose();
        } else {
          if (campaignId == null) return;
          result = await apiFetch<CampaignRaw>(`/api/campaigns/${campaignId}`, {
            method: "PUT",
            body: payload,
          });

          // Keep custom_step_templates in sync if overrides existed or advanced fields were edited
          const existingCustom = (loadedCampaign?.custom_step_templates || {}) as Record<string, unknown>;
          const hasExistingStepOverrides = Boolean(
            existingCustom.step1 ||
              existingCustom.step1_text ||
              existingCustom.step2 ||
              existingCustom.step2_text ||
              existingCustom.step3 ||
              existingCustom.step3_text,
          );
          if (hasExistingStepOverrides || showcaseUrl.trim() || systemPrompt.trim()) {
            const tmplBody: Record<string, string> = {};
            if (hasExistingStepOverrides) {
              if (normalizedSteps[0]?.template_text) tmplBody.step1 = normalizedSteps[0].template_text;
              if (normalizedSteps[1]?.template_text) tmplBody.step2 = normalizedSteps[1].template_text;
              if (normalizedSteps[2]?.template_text) tmplBody.step3 = normalizedSteps[2].template_text;
            }
            if (showcaseUrl.trim()) tmplBody.showcase_url = showcaseUrl.trim();
            if (systemPrompt.trim()) tmplBody.system_prompt = systemPrompt.trim();
            if (Object.keys(tmplBody).length > 0) {
              await apiFetch(`/api/campaigns/${campaignId}/templates`, {
                method: "PUT",
                body: tmplBody,
              });
            }
          }

          const refreshed = await apiFetch<CampaignRaw>(`/api/campaigns/${campaignId}`).catch(() => result);
          onToast("Изменения кампании сохранены", "ok");
          onSaved(refreshed, "updated");
          onClose();
        }
      } catch (err) {
        onToast(err instanceof Error ? err.message : "Не удалось сохранить кампанию", "error");
      } finally {
        setSubmitting(false);
      }
    },
    [
      brandViolations.length,
      campaignId,
      dailyLimit,
      leadgenDailyQuota,
      leadgenEnabled,
      leadgenSources,
      loadedCampaign?.custom_step_templates,
      mode,
      name,
      onClose,
      onSaved,
      onToast,
      pendingCsvPayload,
      pendingLeadIds,
      selectedAccountIds,
      showcaseUrl,
      status,
      steps,
      systemPrompt,
    ],
  );

  const handleDelete = useCallback(async () => {
    if (campaignId == null) return;
    setDeleting(true);
    try {
      await apiFetch(`/api/campaigns/${campaignId}`, { method: "DELETE" });
      onToast("Кампания удалена", "ok");
      onSaved(null, "deleted");
      onClose();
    } catch (err) {
      onToast(err instanceof Error ? err.message : "Не удалось удалить кампанию", "error");
      setConfirmDelete(false);
    } finally {
      setDeleting(false);
    }
  }, [campaignId, onClose, onSaved, onToast]);

  if (!open) return null;

  return (
    <div
      className="modal-backdrop open"
      style={STUDIO_BACKDROP_STYLE}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <form
        className="cmd-palette v7-studio-modal"
        style={STUDIO_MODAL_STYLE}
        onSubmit={(ev) => void handleSubmit(ev)}
      >
        {/* Pinned Header */}
        <div style={STUDIO_HEADER_STYLE}>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 16, fontWeight: 600, color: "var(--text-primary)", display: "flex", alignItems: "center", gap: 8 }}>
              <span>{mode === "create" ? "Новая кампания SoftUGC" : `Редактор · ${name || "Кампания"}`}</span>
              {loadingDetail ? <span className="status-chip-sm">Обновление…</span> : null}
            </div>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>
              Step 1 строго до Follow-up · Только свежие лиды (step == 0) · Бренд SoftUGC
            </div>
          </div>
          <button
            type="button"
            className="btn-subtle"
            onClick={onClose}
            aria-label="Закрыть"
          >
            <span>Закрыть</span>
            <X size={14} />
          </button>
        </div>

        {/* Scrollable Body */}
        <div className="v7-modal-body" style={STUDIO_BODY_STYLE}>
          {brandViolations.length > 0 ? (
            <div className="v7-dryrun-error" role="alert">
              <strong>Sacred Rule 1:</strong> обнаружен запрещённый устаревший бренд в{" "}
              {brandViolations.join(", ")}. Используйте только <strong>SoftUGC</strong>.
            </div>
          ) : null}

          {/* SECTION 1 — Основное */}
          <section style={SECTION_CARD_STYLE}>
            <div className="dossier-sec-title">1. Основное и лимиты</div>

            <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1.4fr) minmax(0, 0.8fr)", gap: 12 }}>
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <FieldLabel>Название кампании</FieldLabel>
                <input
                  className="modal-input"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Например: UK Beauty Brands · SoftUGC"
                  required
                  autoFocus={mode === "create"}
                />
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <FieldLabel>Статус</FieldLabel>
                <div className="seg-control" style={{ width: "100%", display: "flex" }}>
                  {[
                    { key: "draft", label: "Черновик" },
                    { key: "running", label: "Активна" },
                    { key: "paused", label: "Пауза" },
                  ].map((opt) => (
                    <button
                      key={opt.key}
                      type="button"
                      className={`seg-btn ${status === opt.key ? "active" : ""}`}
                      style={{ flex: 1 }}
                      onClick={() => setStatus(opt.key)}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)", gap: 12, alignItems: "end" }}>
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <FieldLabel hint="1–500 / сутки">Дневной лимит сообщений</FieldLabel>
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <input
                    className="modal-input"
                    type="number"
                    min={1}
                    max={500}
                    style={{ width: 92 }}
                    value={dailyLimit}
                    onChange={(e) => setDailyLimit(Math.max(1, Number(e.target.value) || 1))}
                  />
                  {DAILY_LIMIT_PRESETS.map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      className={`seg-btn ${dailyLimit === preset ? "active" : ""}`}
                      style={{ border: "1px solid var(--hairline)" }}
                      onClick={() => setDailyLimit(preset)}
                    >
                      {preset} / сут
                    </button>
                  ))}
                </div>
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <FieldLabel hint="Авто-лидген в очередь">Автопополнение лидгеном</FieldLabel>
                <div style={{ display: "flex", alignItems: "center", gap: 10, minHeight: 36 }}>
                  <label style={{ display: "inline-flex", alignItems: "center", gap: 7, cursor: "pointer", fontSize: 13 }}>
                    <input
                      type="checkbox"
                      checked={leadgenEnabled}
                      onChange={(e) => setLeadgenEnabled(e.target.checked)}
                      style={{ accentColor: "var(--accent)" }}
                    />
                    <span>{leadgenEnabled ? "Включено" : "Выключено"}</span>
                  </label>
                  {leadgenEnabled ? (
                    <div style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>Квота/сут:</span>
                      <input
                        className="modal-input"
                        type="number"
                        min={0}
                        max={500}
                        style={{ width: 76, height: 30 }}
                        value={leadgenDailyQuota}
                        onChange={(e) => setLeadgenDailyQuota(Math.max(0, Number(e.target.value) || 0))}
                      />
                    </div>
                  ) : null}
                </div>
              </div>
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <FieldLabel hint="leadgen_sources">Источники лидгена</FieldLabel>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {LEADGEN_SOURCES.map((src) => {
                  const selected = leadgenSources.includes(src.key);
                  return (
                    <button
                      key={src.key}
                      type="button"
                      onClick={() => toggleLeadgenSource(src.key)}
                      style={{
                        height: 28,
                        padding: "0 10px",
                        borderRadius: 99,
                        border: `1px solid ${selected ? "var(--accent)" : "var(--hairline-strong)"}`,
                        background: selected ? "var(--accent-soft)" : "var(--bg-list)",
                        color: selected ? "var(--accent)" : "var(--text-secondary)",
                        fontSize: 12,
                        fontWeight: 500,
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 5,
                        cursor: "pointer",
                      }}
                    >
                      {selected ? <Check size={12} /> : null}
                      <span>{src.label}</span>
                      <span style={{ opacity: 0.65, fontSize: 10.5, fontFamily: "var(--font-mono)" }}>
                        {src.key}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          </section>

          {/* SECTION 2 — Пул аккаунтов (ротация) */}
          <section style={SECTION_CARD_STYLE}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
              <div className="dossier-sec-title">2. Пул аккаунтов (ротация)</div>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <span className="tag-pill">
                  Пул: {selectedAccountIds.length} аккаунтов · до {poolCapacity} сообщ./сутки
                </span>
                <button
                  type="button"
                  className="btn-subtle"
                  onClick={() => setSelectedAccountIds(activeAccounts.map((a) => Number(a.id)))}
                >
                  Выбрать все активные
                </button>
              </div>
            </div>

            {!accounts.length ? (
              <div style={{ fontSize: 12.5, color: "var(--text-muted)" }}>
                Подключённых аккаунтов пока нет.
              </div>
            ) : (
              <div style={{ display: "flex", flexWrap: "wrap", gap: 7 }}>
                {accounts.map((acc) => {
                  const id = Number(acc.id);
                  const dead = isAccountDead(acc);
                  const selected = selectedAccountIds.includes(id);
                  const handle = accountDisplayHandle(acc);
                  const sent = Number(acc.sent_today ?? 0);
                  const lim = Number(acc.daily_limit ?? 20);

                  return (
                    <button
                      key={id}
                      type="button"
                      disabled={dead && !selected}
                      onClick={() => toggleAccount(id)}
                      style={{
                        height: 30,
                        padding: "0 11px",
                        borderRadius: 99,
                        border: `1px solid ${
                          selected
                            ? "var(--accent)"
                            : dead
                              ? "var(--hairline)"
                              : "var(--hairline-strong)"
                        }`,
                        background: selected ? "var(--accent-soft)" : "var(--bg-list)",
                        color: selected
                          ? "var(--accent)"
                          : dead
                            ? "var(--text-muted)"
                            : "var(--text-primary)",
                        opacity: dead && !selected ? 0.55 : 1,
                        fontSize: 12,
                        fontWeight: 500,
                        fontFamily: "var(--font-mono)",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 6,
                        cursor: dead && !selected ? "not-allowed" : "pointer",
                      }}
                    >
                      {selected ? <Check size={12} /> : null}
                      <span>
                        {handle} · {sent}/{lim}
                      </span>
                      {dead ? <span style={{ fontSize: 10 }}>({acc.health || acc.status || "offline"})</span> : null}
                    </button>
                  );
                })}
              </div>
            )}
          </section>

          {/* SECTION 3 — Цепочка шагов */}
          <section style={SECTION_CARD_STYLE}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div className="dossier-sec-title">3. Цепочка шагов (Step 1 строго до Follow-up)</div>
              <button
                type="button"
                className="btn-subtle"
                onClick={handleAddFollowUp}
              >
                <Plus size={13} />
                Добавить Follow-up
              </button>
            </div>

            {/* Variable & Spintax Chips */}
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                flexWrap: "wrap",
                padding: "8px 10px",
                borderRadius: 9,
                background: "var(--bg-list)",
                border: "1px solid var(--hairline)",
              }}
            >
              <span style={{ fontSize: 11.5, color: "var(--text-muted)", display: "inline-flex", alignItems: "center", gap: 4 }}>
                <Sparkles size={12} />
                Переменные (в {activeStepIdx === 0 ? "Step 1" : `Follow-up ${activeStepIdx}`}):
              </span>
              {VARIABLE_CHIPS.map((chip) => (
                <button
                  key={chip.token}
                  type="button"
                  title={chip.hint}
                  onClick={() => insertTokenAtCursor(chip.token)}
                  style={{
                    height: 24,
                    padding: "0 8px",
                    borderRadius: 6,
                    border: "1px solid var(--hairline-strong)",
                    background: "var(--bg-surface)",
                    color: "var(--accent)",
                    fontSize: 11.5,
                    fontFamily: "var(--font-mono)",
                    cursor: "pointer",
                  }}
                >
                  {chip.token}
                </button>
              ))}
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {steps.map((st, idx) => {
                const isFirst = idx === 0;
                const isActive = activeStepIdx === idx;
                return (
                  <div
                    key={st.id}
                    style={{
                      padding: "11px 13px",
                      borderRadius: 10,
                      background: "var(--bg-list)",
                      border: `1px solid ${isActive ? "var(--accent)" : "var(--hairline)"}`,
                      display: "flex",
                      flexDirection: "column",
                      gap: 8,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                        <strong style={{ fontSize: 12.5, color: isFirst ? "var(--accent)" : "var(--text-primary)" }}>
                          {isFirst ? "Step 1 · Первое касание" : `Follow-up ${idx}`}
                        </strong>
                        {isFirst ? (
                          <span className="status-chip-sm ok">Задержка: 0ч (строго первым)</span>
                        ) : (
                          <div style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                            <Clock size={12} style={{ color: "var(--text-muted)" }} />
                            <span style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>Через</span>
                            <input
                              className="modal-input"
                              type="number"
                              min={1}
                              max={720}
                              style={{ width: 64, height: 26, fontSize: 12, padding: "0 6px" }}
                              value={st.delay_hours}
                              onChange={(e) => {
                                const val = Math.max(1, Number(e.target.value) || 24);
                                setSteps((prev) =>
                                  prev.map((item, i) => (i === idx ? { ...item, delay_hours: val } : item)),
                                );
                              }}
                            />
                            <span style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>ч</span>
                            {[24, 48, 72].map((hrs) => (
                              <button
                                key={hrs}
                                type="button"
                                className={`seg-btn ${st.delay_hours === hrs ? "active" : ""}`}
                                style={{ height: 22, padding: "0 7px", fontSize: 11, border: "1px solid var(--hairline)" }}
                                onClick={() =>
                                  setSteps((prev) =>
                                    prev.map((item, i) => (i === idx ? { ...item, delay_hours: hrs } : item)),
                                  )
                                }
                              >
                                +{hrs}ч
                              </button>
                            ))}
                          </div>
                        )}
                      </div>

                      {!isFirst ? (
                        <button
                          type="button"
                          className="btn-subtle"
                          style={{ height: 26, padding: "0 8px", fontSize: 11.5, color: "var(--red)" }}
                          onClick={() => handleRemoveFollowUp(idx)}
                        >
                          <Trash2 size={12} />
                          Удалить
                        </button>
                      ) : null}
                    </div>

                    <textarea
                      ref={(el) => {
                        textareaRefs.current[idx] = el;
                      }}
                      className="who-is-editor"
                      rows={isFirst ? 3 : 2}
                      required={isFirst}
                      value={st.template_text}
                      onFocus={() => setActiveStepIdx(idx)}
                      onChange={(e) => {
                        const val = e.target.value;
                        setSteps((prev) =>
                          prev.map((item, i) => (i === idx ? { ...item, template_text: val } : item)),
                        );
                      }}
                      placeholder={
                        isFirst
                          ? "Первое сообщение Step 1 (бренд SoftUGC, без follow-up формулировок)..."
                          : `Текст Follow-up ${idx} при отсутствии ответа...`
                      }
                    />
                  </div>
                );
              })}
            </div>

            <div>
              <button
                type="button"
                className="v7-link-btn"
                style={{ fontSize: 12, padding: 0 }}
                onClick={() => setShowAdvancedTemplates((v) => !v)}
              >
                {showAdvancedTemplates
                  ? "▾ Скрыть доп. шаблоны (Showcase URL / Prompt)"
                  : "▸ Доп. шаблоны (Showcase URL / Prompt)"}
              </button>
              {showAdvancedTemplates ? (
                <div style={{ display: "grid", gridTemplateColumns: "1fr", gap: 8, marginTop: 8 }}>
                  <input
                    className="modal-input"
                    value={showcaseUrl}
                    onChange={(e) => setShowcaseUrl(e.target.value)}
                    placeholder="Showcase URL (https://...)"
                  />
                  <textarea
                    className="who-is-editor"
                    rows={2}
                    value={systemPrompt}
                    onChange={(e) => setSystemPrompt(e.target.value)}
                    placeholder="Системный промпт персонализации (необязательно)..."
                  />
                </div>
              ) : null}
            </div>
          </section>

          {/* SECTION 4 — База получателей */}
          <section style={SECTION_CARD_STYLE}>
            <div className="dossier-sec-title">4. База получателей (CRM / CSV)</div>
            <RecipientImporter
              campaignId={mode === "edit" && campaignId != null ? campaignId : null}
              existingRecipients={loadedCampaign?.recipients || initialCampaign?.recipients || []}
              pendingLeadIds={pendingLeadIds}
              onPendingLeadIdsChange={setPendingLeadIds}
              pendingCsvPayload={pendingCsvPayload}
              onPendingCsvPayloadChange={setPendingCsvPayload}
              onImported={() => void refreshDetailAfterImport()}
              onToast={onToast}
            />
          </section>
        </div>

        {/* Sticky Footer */}
        <div className="v7-modal-footer" style={STUDIO_FOOTER_STYLE}>
          <div>
            {mode === "edit" && campaignId != null ? (
              confirmDelete ? (
                <div style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                  <span style={{ fontSize: 12.5, color: "var(--red)", fontWeight: 600 }}>
                    Удалить кампанию?
                  </span>
                  <button
                    type="button"
                    className="btn-subtle"
                    style={{
                      background: "var(--red-soft)",
                      color: "var(--red)",
                      borderColor: "var(--red)",
                    }}
                    disabled={deleting}
                    onClick={() => void handleDelete()}
                  >
                    {deleting ? "Удаление…" : "Да, удалить"}
                  </button>
                  <button
                    type="button"
                    className="btn-subtle"
                    disabled={deleting}
                    onClick={() => setConfirmDelete(false)}
                  >
                    Отмена
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  className="btn-subtle"
                  style={{ color: "var(--red)" }}
                  onClick={() => {
                    if ((loadedCampaign?.status || initialCampaign?.status) === "running") {
                      onToast("Сначала поставьте кампанию на паузу перед удалением", "error");
                      return;
                    }
                    setConfirmDelete(true);
                  }}
                >
                  <Trash2 size={13} />
                  Удалить кампанию
                </button>
              )
            ) : null}
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <button type="button" className="btn-subtle" onClick={onClose}>
              Отмена
            </button>
            <button
              type="submit"
              className="btn-primary v7-btn-primary"
              disabled={submitting || brandViolations.length > 0}
            >
              {submitting
                ? "Сохранение…"
                : mode === "create"
                  ? "Создать кампанию"
                  : "Сохранить изменения"}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}

/* ==================== DEDICATED RECIPIENT IMPORT MODAL ==================== */

export interface RecipientImportModalProps {
  open: boolean;
  campaign: CampaignRaw | null;
  onClose: () => void;
  onImported: () => void;
  onToast: (msg: string, kind?: "ok" | "error") => void;
}

export function RecipientImportModal({
  open,
  campaign,
  onClose,
  onImported,
  onToast,
}: RecipientImportModalProps) {
  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open || !campaign) return null;

  return (
    <div
      className="modal-backdrop open"
      style={STUDIO_BACKDROP_STYLE}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="cmd-palette v7-studio-modal" style={{ ...STUDIO_MODAL_STYLE, maxWidth: 740 }}>
        <div style={STUDIO_HEADER_STYLE}>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 16, fontWeight: 600, color: "var(--text-primary)" }}>
              + Получатели · {campaign.name}
            </div>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>
              Добавление свежих лидов (current_step == 0) из CRM или CSV-таблицы
            </div>
          </div>
          <button type="button" className="btn-subtle" onClick={onClose} aria-label="Закрыть">
            <span>Закрыть</span>
            <X size={14} />
          </button>
        </div>

        <div className="v7-modal-body" style={STUDIO_BODY_STYLE}>
          <RecipientImporter
            campaignId={campaign.id}
            existingRecipients={campaign.recipients || []}
            onImported={onImported}
            onToast={onToast}
          />
        </div>

        <div className="v7-modal-footer" style={{ ...STUDIO_FOOTER_STYLE, justifyContent: "flex-end" }}>
          <button type="button" className="btn-subtle" onClick={onClose}>
            Закрыть
          </button>
        </div>
      </div>
    </div>
  );
}

/* ==================== SENDING SCHEDULE MODAL ==================== */

export interface SendingScheduleModalProps {
  open: boolean;
  onClose: () => void;
  onSaved?: (schedule: OutreachScheduleData) => void;
  onToast: (msg: string, kind?: "ok" | "error") => void;
}

const DEFAULT_DAYS: Record<string, ScheduleDayConfig> = {
  mon: { enabled: true, start: "09:00", end: "18:00" },
  tue: { enabled: true, start: "09:00", end: "18:00" },
  wed: { enabled: true, start: "09:00", end: "18:00" },
  thu: { enabled: true, start: "09:00", end: "18:00" },
  fri: { enabled: true, start: "09:00", end: "18:00" },
  sat: { enabled: false, start: "10:00", end: "16:00" },
  sun: { enabled: false, start: "10:00", end: "16:00" },
};

export function SendingScheduleModal({
  open,
  onClose,
  onSaved,
  onToast,
}: SendingScheduleModalProps) {
  const [loading, setLoading] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [timezone, setTimezone] = useState<string>("UTC");
  const [autopilotEnabled, setAutopilotEnabled] = useState<boolean>(true);
  const [days, setDays] = useState<Record<string, ScheduleDayConfig>>(DEFAULT_DAYS);
  const [windowLabel, setWindowLabel] = useState<string>("");
  const [withinWindow, setWithinWindow] = useState<boolean | null>(null);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    apiFetch<OutreachScheduleData>("/api/outreach/schedule")
      .then((res) => {
        if (cancelled || !res) return;
        setTimezone(res.timezone || "UTC");
        setAutopilotEnabled(res.autopilot_enabled !== false);
        setWithinWindow(typeof res.within_window === "boolean" ? res.within_window : null);
        setWindowLabel(res.next_run_label || "");
        const nextDays: Record<string, ScheduleDayConfig> = {};
        for (const d of SCHEDULE_DAY_ORDER) {
          const incoming = res.days?.[d.key];
          nextDays[d.key] = {
            enabled: Boolean(incoming?.enabled ?? DEFAULT_DAYS[d.key].enabled),
            start: incoming?.start || DEFAULT_DAYS[d.key].start,
            end: incoming?.end || DEFAULT_DAYS[d.key].end,
          };
        }
        setDays(nextDays);
      })
      .catch((err) => {
        if (!cancelled) {
          onToast(err instanceof Error ? err.message : "Не удалось загрузить расписание", "error");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      cancelled = true;
      window.removeEventListener("keydown", onKey);
    };
  }, [open, onClose, onToast]);

  const applyPreset = useCallback((mode: "weekdays" | "daily") => {
    setDays(() => {
      const next: Record<string, ScheduleDayConfig> = {};
      for (const d of SCHEDULE_DAY_ORDER) {
        const isWeekend = d.key === "sat" || d.key === "sun";
        next[d.key] = {
          enabled: mode === "daily" ? true : !isWeekend,
          start: mode === "daily" ? "09:00" : "09:00",
          end: mode === "daily" ? "20:00" : "18:00",
        };
      }
      return next;
    });
  }, []);

  const handleSave = useCallback(
    async (ev: React.FormEvent) => {
      ev.preventDefault();
      setSaving(true);
      try {
        const saved = await apiFetch<OutreachScheduleData>("/api/outreach/schedule", {
          method: "PUT",
          body: {
            timezone,
            days,
            autopilot_enabled: autopilotEnabled,
          },
        });
        onToast("Расписание отправки сохранено", "ok");
        onSaved?.(saved);
        onClose();
      } catch (err) {
        onToast(err instanceof Error ? err.message : "Ошибка сохранения расписания", "error");
      } finally {
        setSaving(false);
      }
    },
    [autopilotEnabled, days, onClose, onSaved, onToast, timezone],
  );

  if (!open) return null;

  const hasCustomTz = !TIMEZONE_OPTIONS.some((t) => t.value === timezone);

  return (
    <div
      className="modal-backdrop open"
      style={STUDIO_BACKDROP_STYLE}
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <form
        className="cmd-palette v7-studio-modal"
        style={{ ...STUDIO_MODAL_STYLE, maxWidth: 600 }}
        onSubmit={(ev) => void handleSave(ev)}
      >
        <div style={STUDIO_HEADER_STYLE}>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 16, fontWeight: 600, color: "var(--text-primary)", display: "flex", alignItems: "center", gap: 8 }}>
              <CalendarClock size={17} style={{ color: "var(--accent)" }} />
              <span>Расписание отправки</span>
            </div>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginTop: 2 }}>
              Окна рабочих часов, в которые разрешена отправка Step 1 и Follow-up
            </div>
          </div>
          <button type="button" className="btn-subtle" onClick={onClose} aria-label="Закрыть">
            <span>Закрыть</span>
            <X size={14} />
          </button>
        </div>

        <div className="v7-modal-body" style={STUDIO_BODY_STYLE}>
          {loading ? (
            <div className="v7-empty-hint">Загрузка расписания…</div>
          ) : (
            <>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
                <label style={{ display: "inline-flex", alignItems: "center", gap: 8, cursor: "pointer", fontSize: 13, fontWeight: 500 }}>
                  <input
                    type="checkbox"
                    checked={autopilotEnabled}
                    onChange={(e) => setAutopilotEnabled(e.target.checked)}
                    style={{ accentColor: "var(--accent)" }}
                  />
                  <span>Автопилот по расписанию</span>
                </label>

                <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  {withinWindow !== null ? (
                    <span className={`status-chip-sm ${withinWindow ? "ok" : "warn"}`}>
                      {withinWindow ? "Сейчас в окне" : "Вне окна"}
                    </span>
                  ) : null}
                  {windowLabel ? <span className="status-chip-sm">{windowLabel}</span> : null}
                </div>
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                <FieldLabel>Часовой пояс</FieldLabel>
                <select
                  className="modal-input"
                  value={timezone}
                  onChange={(e) => setTimezone(e.target.value)}
                >
                  {hasCustomTz ? <option value={timezone}>{timezone}</option> : null}
                  {TIMEZONE_OPTIONS.map((tz) => (
                    <option key={tz.value} value={tz.value}>
                      {tz.label}
                    </option>
                  ))}
                </select>
              </div>

              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                <FieldLabel>Дни недели и часы отправки</FieldLabel>
                <div style={{ display: "flex", gap: 6 }}>
                  <button type="button" className="btn-subtle" onClick={() => applyPreset("weekdays")}>
                    Будни 09–18
                  </button>
                  <button type="button" className="btn-subtle" onClick={() => applyPreset("daily")}>
                    Ежедневно 09–20
                  </button>
                </div>
              </div>

              <div
                style={{
                  border: "1px solid var(--hairline)",
                  borderRadius: 12,
                  overflow: "hidden",
                  background: "var(--bg-surface)",
                }}
              >
                {SCHEDULE_DAY_ORDER.map((dayMeta) => {
                  const cfg = days[dayMeta.key] || DEFAULT_DAYS[dayMeta.key];
                  return (
                    <div
                      key={dayMeta.key}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 12,
                        padding: "9px 14px",
                        borderBottom: "1px solid var(--hairline)",
                        opacity: cfg.enabled ? 1 : 0.6,
                      }}
                    >
                      <label style={{ display: "inline-flex", alignItems: "center", gap: 9, cursor: "pointer", minWidth: 140 }}>
                        <input
                          type="checkbox"
                          checked={cfg.enabled}
                          onChange={(e) => {
                            const checked = e.target.checked;
                            setDays((prev) => ({
                              ...prev,
                              [dayMeta.key]: { ...cfg, enabled: checked },
                            }));
                          }}
                          style={{ accentColor: "var(--accent)" }}
                        />
                        <span style={{ fontSize: 13, fontWeight: 500, color: "var(--text-primary)" }}>
                          {dayMeta.label}
                        </span>
                      </label>

                      <div style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                        <input
                          type="time"
                          className="modal-input"
                          style={{ width: 108, height: 30, fontSize: 12.5, fontFamily: "var(--font-mono)" }}
                          disabled={!cfg.enabled}
                          value={cfg.start}
                          onChange={(e) => {
                            const val = e.target.value;
                            setDays((prev) => ({
                              ...prev,
                              [dayMeta.key]: { ...cfg, start: val },
                            }));
                          }}
                        />
                        <span style={{ color: "var(--text-muted)" }}>—</span>
                        <input
                          type="time"
                          className="modal-input"
                          style={{ width: 108, height: 30, fontSize: 12.5, fontFamily: "var(--font-mono)" }}
                          disabled={!cfg.enabled}
                          value={cfg.end}
                          onChange={(e) => {
                            const val = e.target.value;
                            setDays((prev) => ({
                              ...prev,
                              [dayMeta.key]: { ...cfg, end: val },
                            }));
                          }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}
        </div>

        <div className="v7-modal-footer" style={{ ...STUDIO_FOOTER_STYLE, justifyContent: "flex-end" }}>
          <button type="button" className="btn-subtle" onClick={onClose}>
            Отмена
          </button>
          <button type="submit" className="btn-primary v7-btn-primary" disabled={saving || loading}>
            {saving ? "Сохранение…" : "Сохранить расписание"}
          </button>
        </div>
      </form>
    </div>
  );
}
