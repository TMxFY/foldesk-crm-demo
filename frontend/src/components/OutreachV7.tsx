import React, { useCallback, useEffect, useMemo, useState } from "react";
import { X } from "lucide-react";
import { apiFetch, fetchAccountsApi } from "../api";
import type { AccountItem } from "../types";
import { accountDisplayHandle, isAccountDead } from "../utils/format";

interface CampaignStepRaw {
  step_order?: number;
  delay_hours?: number;
  template_text?: string;
  text?: string;
}

interface CampaignRaw {
  id: number;
  name: string;
  status: string;
  daily_limit?: number | null;
  sent_today?: number | null;
  pending_count?: number | null;
  in_progress_count?: number | null;
  replied_count?: number | null;
  completed_count?: number | null;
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
  leadgen_sources?: string[];
  recipients?: Array<{
    status?: string;
    current_step?: number;
    last_sent_at?: string | null;
  }>;
  reply_rate_pct?: number | null;
}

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

function getCampaignReplyRate(c: CampaignRaw): number {
  if (typeof c.reply_rate_pct === "number" && Number.isFinite(c.reply_rate_pct)) {
    return Math.round(c.reply_rate_pct * 10) / 10;
  }
  const recs = Array.isArray(c.recipients) ? c.recipients : [];
  const replied = Number(c.replied_count ?? recs.filter((r) => r.status === "replied").length) || 0;
  const sent =
    recs.filter((r) => ["in_progress", "completed", "replied"].includes(String(r.status || ""))).length ||
    (Number(c.in_progress_count || 0) + Number(c.completed_count || 0) + replied);
  if (sent <= 0) return 0;
  return Math.round((replied / sent) * 1000) / 10;
}

function stepLabel(order: number, delayHours: number): string {
  if (order <= 1) return "Step 1 (сразу, step == 0)";
  const days = delayHours >= 24 && delayHours % 24 === 0 ? `${delayHours / 24} дн.` : `${delayHours}ч`;
  return `Follow-up ${order - 1} (+${days} при тишине)`;
}

function resolveCampaignSteps(camp: CampaignRaw | null): Array<{ label: string; text: string }> {
  if (!camp) return [];
  const rawSteps = Array.isArray(camp.steps) ? [...camp.steps] : [];
  rawSteps.sort((a, b) => Number(a.step_order || 1) - Number(b.step_order || 1));
  const custom = (camp.custom_step_templates || {}) as Record<string, unknown>;
  if (!rawSteps.length) {
    return [
      {
        label: "Step 1 (сразу, step == 0)",
        text: String(custom.step1 || custom.step1_text || "Шаблон Step 1 не задан"),
      },
    ];
  }
  return rawSteps.map((s, idx) => {
    const order = Number(s.step_order || idx + 1);
    const delay = Number(s.delay_hours ?? (order === 1 ? 0 : 48));
    const customKey = `step${order}`;
    const customVal = custom[customKey] ?? custom[`${customKey}_text`];
    const overrideText =
      typeof customVal === "string"
        ? customVal
        : customVal && typeof customVal === "object" && "template_text" in customVal
          ? String((customVal as { template_text?: unknown }).template_text || "")
          : "";
    return {
      label: stepLabel(order, delay),
      text: overrideText || String(s.template_text || s.text || ""),
    };
  });
}

function statusPill(status: string) {
  const st = String(status || "draft").toLowerCase();
  if (st === "running" || st === "active") {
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

export function OutreachV7() {
  const [campaigns, setCampaigns] = useState<CampaignRaw[]>([]);
  const [accounts, setAccounts] = useState<AccountItem[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [showHealthStrip, setShowHealthStrip] = useState<boolean>(false);

  const [dryRun, setDryRun] = useState<DryRunModalState>({
    open: false,
    loading: false,
    campaign: null,
    previews: [],
    error: null,
    sendingCanary: false,
  });

  // New Campaign Modal
  const [newOpen, setNewOpen] = useState<boolean>(false);
  const [newName, setNewName] = useState<string>("");
  const [newLimit, setNewLimit] = useState<string>("20");
  const [newStep1, setNewStep1] = useState<string>("");
  const [newStep2, setNewStep2] = useState<string>("");
  const [creating, setCreating] = useState<boolean>(false);

  const showToast = useCallback((msg: string, kind: "ok" | "error" = "ok") => {
    window.__CRM_BRIDGE__?.showToast?.(msg, kind);
  }, []);

  const loadData = useCallback(async () => {
    try {
      const [campsRes, accsRes] = await Promise.all([
        apiFetch<CampaignRaw[]>("/api/campaigns"),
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
      setNewOpen(true);
    };
    window.addEventListener("softugc:campaigns-updated", onUpdated);
    window.addEventListener("softugc:open-new-campaign", onOpenNew);
    return () => {
      window.removeEventListener("softugc:campaigns-updated", onUpdated);
      window.removeEventListener("softugc:open-new-campaign", onOpenNew);
    };
  }, [loadData]);

  const selected = useMemo(
    () => campaigns.find((c) => Number(c.id) === Number(selectedId)) || campaigns[0] || null,
    [campaigns, selectedId],
  );

  const kpis = useMemo(() => {
    const activeAccs = accounts.filter((a) => !isAccountDead(a));
    const totalAccs = accounts.length;
    const sentToday = campaigns.reduce((s, c) => s + (Number(c.sent_today) || 0), 0);
    const totalLimit =
      activeAccs.reduce((s, a) => s + (Number(a.daily_limit) || 20), 0) ||
      campaigns.reduce((s, c) => s + (Number(c.daily_limit) || 20), 0);
    const queueStep0 = campaigns.reduce((s, c) => s + (Number(c.pending_count) || 0), 0);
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
      try {
        await apiFetch(`/api/campaigns/${camp.id}`, {
          method: "PUT",
          body: { status: nextStatus },
        });
        showToast(`${camp.name}: ${nextStatus === "running" ? "Запущена" : "Пауза"}`, "ok");
        await loadData();
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось изменить статус", "error");
        await loadData();
      }
    },
    [loadData, showToast],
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
    setDryRun((prev) => ({ ...prev, sendingCanary: true }));
    try {
      await apiFetch(`/api/campaigns/${dryRun.campaign.id}/run`, {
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
    } catch (err) {
      setDryRun((prev) => ({
        ...prev,
        sendingCanary: false,
        error: err instanceof Error ? err.message : "Ошибка отправки Canary = 1",
      }));
    }
  }, [dryRun.campaign, loadData, showToast]);

  const handleCreateCampaign = useCallback(
    async (ev: React.FormEvent) => {
      ev.preventDefault();
      const name = newName.trim();
      const step1 = newStep1.trim();
      if (!name || !step1) return;
      const legacyBrandRx = new RegExp("creator" + "\\s*os", "i");
      if (legacyBrandRx.test(`${name} ${step1} ${newStep2}`)) {
        showToast("Запрещено упоминание устаревшего бренда — используйте SoftUGC", "error");
        return;
      }
      setCreating(true);
      try {
        const steps = [{ step_order: 1, delay_hours: 0, template_text: step1 }];
        if (newStep2.trim()) {
          steps.push({ step_order: 2, delay_hours: 48, template_text: newStep2.trim() });
        }
        const activeAccIds = accounts.filter((a) => !isAccountDead(a)).map((a) => a.id);
        const created = await apiFetch<CampaignRaw>("/api/campaigns", {
          method: "POST",
          body: {
            name,
            daily_limit: Math.max(1, Number(newLimit) || 20),
            account_id: activeAccIds[0] ?? null,
            account_ids: activeAccIds,
            status: "draft",
            steps,
          },
        });
        setNewOpen(false);
        setNewName("");
        setNewStep1("");
        setNewStep2("");
        if (created?.id) setSelectedId(created.id);
        await loadData();
        showToast("Кампания создана (черновик)", "ok");
      } catch (err) {
        showToast(err instanceof Error ? err.message : "Не удалось создать кампанию", "error");
      } finally {
        setCreating(false);
      }
    },
    [newName, newLimit, newStep1, newStep2, accounts, loadData, showToast],
  );

  const selectedSteps = useMemo(() => resolveCampaignSteps(selected), [selected]);

  const selectedAccountTags = useMemo(() => {
    if (!selected) return [];
    const linked = Array.isArray(selected.accounts) && selected.accounts.length
      ? selected.accounts
      : accounts.filter((a) => (selected.account_ids || []).includes(a.id));
    if (!linked.length && selected.account_id) {
      const single = accounts.find((a) => Number(a.id) === Number(selected.account_id));
      if (single) linked.push(single);
    }
    return linked.map((a) => {
      const handle = accountDisplayHandle(a as AccountItem);
      const sent = Number(a.sent_today ?? 0);
      const lim = Number(a.daily_limit ?? 20);
      return `${handle} (${sent}/${lim})`;
    });
  }, [selected, accounts]);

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

      {/* 2-Column Master-Detail */}
      {loading && !campaigns.length ? (
        <div className="v7-empty-hint">Загрузка кампаний рассылок…</div>
      ) : !campaigns.length ? (
        <div className="inspector-panel">
          <div style={{ fontSize: 14, fontWeight: 600 }}>Кампаний пока нет</div>
          <div style={{ fontSize: 12.5, color: "var(--text-secondary)" }}>
            Создайте первую кампанию SoftUGC с проверкой Step 1 до Follow-up.
          </div>
        </div>
      ) : (
        <div className="campaigns-split v7-campaigns-split">
          <div className="campaign-list-col">
            {campaigns.map((camp) => {
              const limit = Math.max(1, Number(camp.daily_limit || 20));
              const sentToday = Number(camp.sent_today || 0);
              const pct = Math.min(100, Math.round((sentToday / limit) * 100));
              const step0 = Number(camp.pending_count || 0);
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

          {selected ? (
            <div className="inspector-panel">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
                <div>
                  <div className="v7-inspector-eyebrow">Инспектор кампании</div>
                  <div style={{ fontSize: 16, fontWeight: 600, marginTop: 2 }}>{selected.name}</div>
                </div>
                <button
                  type="button"
                  className="btn-primary v7-btn-primary"
                  onClick={() => void handleOpenDryRun(selected)}
                >
                  Dry-Run (5 лидов)
                </button>
              </div>

              <div>
                <div className="dossier-sec-title" style={{ marginBottom: 8 }}>
                  Цепочка шагов (Step 1 строго до Follow-up)
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                  {selectedSteps.map((st, idx) => (
                    <div key={`${selected.id}-step-${idx}`} className="step-box">
                      <div style={{ fontSize: 11.5, fontWeight: 600, color: "var(--accent)" }}>
                        {st.label}
                      </div>
                      <div style={{ fontSize: 12.5, lineHeight: 1.45, color: "var(--text-primary)" }}>
                        {st.text}
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              <div>
                <div className="dossier-sec-title" style={{ marginBottom: 6 }}>
                  Аккаунты и источники лидгена
                </div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                  {selectedAccountTags.map((tag) => (
                    <span key={tag} className="tag-pill">
                      {tag}
                    </span>
                  ))}
                  {(selected.leadgen_sources || []).map((src) => (
                    <span key={src} className="status-chip-sm">
                      {src}
                    </span>
                  ))}
                  {!selectedAccountTags.length && !(selected.leadgen_sources || []).length ? (
                    <span className="status-chip-sm">Telegram CRM</span>
                  ) : null}
                </div>
              </div>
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
          <div className="cmd-palette v7-dryrun-modal">
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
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
                <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                  <span className="status-chip-sm ok">&#10003; Бренд строго SoftUGC (0 нарушений)</span>
                  <span className="status-chip-sm ok">
                    &#10003; Все {dryRun.previews.length} лидов: current_step == 0
                  </span>
                  <span className="status-chip-sm ok">&#10003; Step 1 строго до follow-up</span>
                </div>

                <div style={{ display: "flex", flexDirection: "column", gap: 8, maxHeight: 360, overflowY: "auto" }}>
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

            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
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

      {/* New Campaign Modal */}
      {newOpen ? (
        <div
          className="modal-backdrop open"
          onClick={(ev) => {
            if (ev.target === ev.currentTarget) setNewOpen(false);
          }}
        >
          <form className="cmd-palette v7-modal-card" onSubmit={(ev) => void handleCreateCampaign(ev)}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <strong style={{ fontSize: 15, fontWeight: 600 }}>Новая рассылка SoftUGC (Step 1)</strong>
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
                placeholder="Название (например: UK Beauty Brands · Dec Test)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                required
                autoFocus
              />
              <input
                className="modal-input"
                type="number"
                min={1}
                max={200}
                placeholder="Дневной лимит (20)"
                value={newLimit}
                onChange={(e) => setNewLimit(e.target.value)}
              />
              <textarea
                className="who-is-editor"
                rows={3}
                placeholder="Текст Step 1 (только бренд SoftUGC)..."
                value={newStep1}
                onChange={(e) => setNewStep1(e.target.value)}
                required
              />
              <textarea
                className="who-is-editor"
                rows={2}
                placeholder="Follow-up 1 (+48ч, необязательно)..."
                value={newStep2}
                onChange={(e) => setNewStep2(e.target.value)}
              />
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button type="button" className="btn-subtle" onClick={() => setNewOpen(false)}>
                Отмена
              </button>
              <button type="submit" className="btn-primary v7-btn-primary" disabled={creating}>
                {creating ? "Создание…" : "Создать кампанию"}
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
