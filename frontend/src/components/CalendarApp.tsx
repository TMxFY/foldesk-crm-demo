import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Theme } from "@astryxdesign/core/theme";
import { CalendarDays, Clock, Copy, ExternalLink, MessageSquare, Plus, X } from "lucide-react";
import { apiFetch, fetchLeadsApi, patchLeadApi } from "../api";
import * as themeMod from "../theme";
import type { LeadItem } from "../types";
import { formatMoney, normalizeDialogStamp, safeHref } from "../utils/format";

type ExtLeadItem = LeadItem & {
  video_status?: string | null;
  videos_sent_at?: string | null;
  snooze_until?: string | null;
};

export interface CalendarApiItem {
  id: number;
  uid: string;
  item_kind: string;
  title: string;
  event_type: string;
  start_at: string;
  end_at?: string | null;
  date: string;
  all_day?: boolean;
  lead_id?: number | null;
  lead_name?: string | null;
  lead_username?: string | null;
  lead_company?: string | null;
  lead_status?: string | null;
  meet_link?: string | null;
  notes?: string | null;
  status?: string | null;
  source?: string | null;
  color?: string | null;
}

interface FocusTodayResponse {
  waiting_reply?: Array<Record<string, unknown>>;
  due_reminders?: Array<Record<string, unknown>>;
  stale_leads?: ExtLeadItem[];
  today_calls?: Array<Record<string, unknown>>;
}

interface PositionedEvent {
  item: CalendarApiItem;
  startMin: number;
  endMin: number;
  colIdx: number;
  colCount: number;
}

const HOURS = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19];
const HOUR_HEIGHT_PX = 54;
const GRID_START_HOUR = 10;
const DAY_SHORT_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт"];

const RESOLVED_THEME = ((themeMod as Record<string, unknown>).softugcTheme ??
  (themeMod as Record<string, unknown>).foldeskTheme) as React.ComponentProps<
  typeof Theme
>["theme"];

function getThemeFromDom(): "dark" | "light" {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function getMondayOfWeek(baseDate: Date, weekOffset: number): Date {
  const d = new Date(baseDate.getFullYear(), baseDate.getMonth(), baseDate.getDate());
  const day = d.getDay(); // 0=Sun..6=Sat
  const diffToMon = day === 0 ? -6 : 1 - day;
  d.setDate(d.getDate() + diffToMon + weekOffset * 7);
  return d;
}

function toIsoDate(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function formatDayChip(d: Date, idx: number): string {
  const label = d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" }).replace(".", "");
  return `${DAY_SHORT_NAMES[idx]} ${label}`;
}

function formatRangeLabel(mon: Date): string {
  const fri = new Date(mon.getFullYear(), mon.getMonth(), mon.getDate() + 4);
  const startStr = mon.toLocaleDateString("ru-RU", { day: "numeric", month: "short" }).replace(".", "");
  const endStr = fri.toLocaleDateString("ru-RU", { day: "numeric", month: "short" }).replace(".", "");
  return `${startStr} – ${endStr}`;
}

function buildMonthGridDates(cursorDateIso: string): string[] {
  const [yy, mm] = cursorDateIso.split("-").map(Number);
  const year = Number.isFinite(yy) ? yy : new Date().getFullYear();
  const month = Number.isFinite(mm) ? mm - 1 : new Date().getMonth();
  const firstOfMonth = new Date(year, month, 1);
  const dayOfWeek = firstOfMonth.getDay(); // 0=Sun..6=Sat
  const offsetToMon = dayOfWeek === 0 ? 6 : dayOfWeek - 1;
  const gridStart = new Date(year, month, 1 - offsetToMon);
  const out: string[] = [];
  for (let i = 0; i < 42; i += 1) {
    const d = new Date(gridStart.getFullYear(), gridStart.getMonth(), gridStart.getDate() + i);
    out.push(toIsoDate(d));
  }
  return out;
}

function addDaysIso(iso: string, delta: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(y, (m || 1) - 1, (d || 1) + delta);
  return toIsoDate(dt);
}

function addMonthsIso(iso: string, delta: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(y, (m || 1) - 1 + delta, Math.min(d || 1, 28));
  return toIsoDate(dt);
}

function formatMonthLabel(iso: string): string {
  const [y, m] = iso.split("-").map(Number);
  const dt = new Date(y, (m || 1) - 1, 1);
  const raw = dt.toLocaleDateString("ru-RU", { month: "long", year: "numeric" });
  return raw.charAt(0).toUpperCase() + raw.slice(1);
}

function parseMinutesFromIso(raw: string | null | undefined): { startMin: number; label: string } {
  if (!raw) return { startMin: 10 * 60, label: "10:00" };
  const s = String(raw).trim();
  const match = s.match(/T(\d{2}):(\d{2})/);
  if (!match) return { startMin: 11 * 60, label: "11:00" };
  const hh = Number(match[1]);
  const mm = Number(match[2]);
  return {
    startMin: hh * 60 + mm,
    label: `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`,
  };
}

function classifyEventTone(item: CalendarApiItem): "call" | "followup" | "deadline" {
  const t = String(item.event_type || "").toLowerCase();
  const k = String(item.item_kind || "").toLowerCase();
  if (t === "call" || t === "meeting") return "call";
  if (
    t === "deadline" ||
    t === "task" ||
    t === "project" ||
    k === "airtable_task" ||
    k === "airtable_project"
  ) {
    return "deadline";
  }
  return "followup";
}

function matchesTypeFilter(item: CalendarApiItem, filter: string): boolean {
  if (filter === "all") return true;
  return classifyEventTone(item) === filter;
}

/**
 * Splits overlapping events on the same day into side-by-side columns so cards never overlap.
 */
function layoutDayEvents(items: CalendarApiItem[]): PositionedEvent[] {
  const raw = items
    .map((item) => {
      const parsedStart = parseMinutesFromIso(item.start_at);
      const parsedEnd = item.end_at ? parseMinutesFromIso(item.end_at) : null;
      const clampedStart = Math.max(GRID_START_HOUR * 60, Math.min(19 * 60 + 30, parsedStart.startMin));
      const defaultDur = 55;
      const rawEnd = parsedEnd && parsedEnd.startMin > clampedStart ? parsedEnd.startMin : clampedStart + defaultDur;
      const clampedEnd = Math.min(20 * 60, Math.max(clampedStart + 42, rawEnd));
      return { item, startMin: clampedStart, endMin: clampedEnd };
    })
    .sort((a, b) => a.startMin - b.startMin || a.endMin - b.endMin);

  if (raw.length === 0) return [];

  // Connected overlap clusters
  const clusters: Array<typeof raw> = [];
  let currentCluster: typeof raw = [];
  let clusterEnd = -1;

  for (const ev of raw) {
    if (currentCluster.length === 0 || ev.startMin < clusterEnd) {
      currentCluster.push(ev);
      clusterEnd = Math.max(clusterEnd, ev.endMin);
    } else {
      clusters.push(currentCluster);
      currentCluster = [ev];
      clusterEnd = ev.endMin;
    }
  }
  if (currentCluster.length) clusters.push(currentCluster);

  const positioned: PositionedEvent[] = [];
  for (const cluster of clusters) {
    const colEnds: number[] = [];
    const placed: Array<{ item: CalendarApiItem; startMin: number; endMin: number; colIdx: number }> = [];

    for (const ev of cluster) {
      let colIdx = colEnds.findIndex((endTime) => endTime <= ev.startMin);
      if (colIdx === -1) {
        colIdx = colEnds.length;
        colEnds.push(ev.endMin);
      } else {
        colEnds[colIdx] = ev.endMin;
      }
      placed.push({ ...ev, colIdx });
    }

    const colCount = Math.max(1, colEnds.length);
    for (const p of placed) {
      positioned.push({ ...p, colCount });
    }
  }

  return positioned;
}

function getCurrentMskTime(): { dateStr: string; minutesFromMidnight: number; label: string } {
  try {
    const now = new Date();
    const fmt = new Intl.DateTimeFormat("sv-SE", {
      timeZone: "Europe/Moscow",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
    const str = fmt.format(now); // "YYYY-MM-DD HH:MM"
    const [datePart, timePart] = str.split(" ");
    const [hh, mm] = (timePart || "12:00").split(":").map(Number);
    return {
      dateStr: datePart,
      minutesFromMidnight: hh * 60 + mm,
      label: `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`,
    };
  } catch {
    const now = new Date();
    return {
      dateStr: toIsoDate(now),
      minutesFromMidnight: now.getHours() * 60 + now.getMinutes(),
      label: `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`,
    };
  }
}

export function CalendarApp() {
  const [themeMode, setThemeMode] = useState<"dark" | "light">(getThemeFromDom);
  const [cursorDate, setCursorDate] = useState<string>(() => toIsoDate(new Date()));
  const [weekOffset, setWeekOffset] = useState(0);
  const [viewMode, setViewMode] = useState<"month" | "week" | "day" | "agenda">("month");
  const [typeFilter, setTypeFilter] = useState<"all" | "call" | "followup" | "deadline">("all");

  const [items, setItems] = useState<CalendarApiItem[]>([]);
  const [focusData, setFocusData] = useState<FocusTodayResponse | null>(null);
  const [leads, setLeads] = useState<ExtLeadItem[]>(() => {
    const bootLeads = window.__CRM_BRIDGE__?.getBootData?.()?.leads;
    return Array.isArray(bootLeads) ? (bootLeads as ExtLeadItem[]) : [];
  });
  const [loading, setLoading] = useState(false);

  const [selectedEvent, setSelectedEvent] = useState<CalendarApiItem | null>(null);
  const [newCallOpen, setNewCallOpen] = useState(false);
  const [newCallLeadId, setNewCallLeadId] = useState<string>("");
  const [newCallDate, setNewCallDate] = useState<string>(() => toIsoDate(new Date()));
  const [newCallHour, setNewCallHour] = useState<string>("16");
  const [newCallTitle, setNewCallTitle] = useState<string>("Разбор кейсов SoftUGC и пилот");
  const [newCallMeet, setNewCallMeet] = useState<string>("");
  const [newCallNotes, setNewCallNotes] = useState<string>("");
  const [savingCall, setSavingCall] = useState(false);

  // Quick inline event creation bar (#calendar-event-form)
  const [quickTitle, setQuickTitle] = useState("");
  const [quickType, setQuickType] = useState("call");
  const [quickStart, setQuickStart] = useState(() => `${toIsoDate(new Date())}T14:00`);
  const [quickEnd, setQuickEnd] = useState(() => `${toIsoDate(new Date())}T14:30`);
  const [quickLink, setQuickLink] = useState("");
  const [savingQuick, setSavingQuick] = useState(false);

  const draggedUidRef = useRef<string | null>(null);
  const [dragOverDate, setDragOverDate] = useState<string | null>(null);

  // Sync dark/light theme with <html data-theme> and softugc:theme-change
  useEffect(() => {
    const sync = () => setThemeMode(getThemeFromDom());
    const obs = new MutationObserver(sync);
    obs.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
    const onThemeEvent = (ev: Event) => {
      const detail = (ev as CustomEvent<{ theme?: string }>).detail;
      if (detail?.theme === "light" || detail?.theme === "dark") {
        setThemeMode(detail.theme);
      } else {
        sync();
      }
    };
    window.addEventListener("softugc:theme-change", onThemeEvent);
    return () => {
      obs.disconnect();
      window.removeEventListener("softugc:theme-change", onThemeEvent);
    };
  }, []);

  const baseDateObj = useMemo(() => {
    const [y, m, d] = cursorDate.split("-").map(Number);
    return new Date(y, (m || 1) - 1, d || 1);
  }, [cursorDate]);

  const monday = useMemo(() => getMondayOfWeek(baseDateObj, weekOffset), [baseDateObj, weekOffset]);
  const weekDates = useMemo(
    () =>
      Array.from({ length: 5 }, (_, i) => {
        const d = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
        return { dateObj: d, iso: toIsoDate(d), label: formatDayChip(d, i) };
      }),
    [monday],
  );
  const monthGridDates = useMemo(() => buildMonthGridDates(cursorDate), [cursorDate]);
  const rangeLabel = useMemo(() => {
    if (viewMode === "month") return formatMonthLabel(cursorDate);
    if (viewMode === "day") return cursorDate;
    return formatRangeLabel(monday);
  }, [cursorDate, monday, viewMode]);

  const loadCalendarData = useCallback(async () => {
    setLoading(true);
    try {
      const startIso =
        viewMode === "month" || viewMode === "agenda"
          ? monthGridDates[0]
          : weekDates[0].iso;
      const endIso =
        viewMode === "month" || viewMode === "agenda"
          ? monthGridDates[monthGridDates.length - 1]
          : weekDates[4].iso;
      const [calRes, focusRes, leadsRes] = await Promise.all([
        apiFetch<{ items?: CalendarApiItem[] }>(
          `/api/calendar?start_date=${encodeURIComponent(startIso)}&end_date=${encodeURIComponent(endIso)}&include_completed=false`,
        ).catch(() => ({ items: [] })),
        apiFetch<FocusTodayResponse>("/api/focus/today").catch(() => null),
        fetchLeadsApi().catch(() => [] as LeadItem[]),
      ]);
      if (Array.isArray(calRes?.items)) setItems(calRes.items);
      if (focusRes) setFocusData(focusRes);
      if (Array.isArray(leadsRes) && leadsRes.length > 0) {
        setLeads(leadsRes as ExtLeadItem[]);
      }
    } finally {
      setLoading(false);
    }
  }, [monthGridDates, viewMode, weekDates]);

  useEffect(() => {
    const calEl =
      document.getElementById("calendar") || document.getElementById("sheet-calendar");
    if (!calEl || !calEl.hidden) {
      loadCalendarData();
    }
  }, [loadCalendarData]);

  // Refresh whenever #calendar becomes visible or custom refresh event fires
  useEffect(() => {
    const onRefresh = () => {
      loadCalendarData();
    };
    window.addEventListener("softugc:calendar-refresh", onRefresh);
    const calEl =
      document.getElementById("calendar") || document.getElementById("sheet-calendar");
    let obs: MutationObserver | null = null;
    if (calEl) {
      obs = new MutationObserver(() => {
        if (!calEl.hidden) loadCalendarData();
      });
      obs.observe(calEl, { attributes: true, attributeFilter: ["hidden"] });
    }
    return () => {
      window.removeEventListener("softugc:calendar-refresh", onRefresh);
      obs?.disconnect();
    };
  }, [loadCalendarData]);

  const filteredItems = useMemo(
    () =>
      items.filter(
        (it) => it.status !== "completed" && it.status !== "cancelled" && matchesTypeFilter(it, typeFilter),
      ),
    [items, typeFilter],
  );

  const openChatForLead = async (leadId?: number | null) => {
    window.__CRM_BRIDGE__?.switchSheet?.("inbox");
    if (leadId != null && window.__INBOX_V2_BRIDGE__?.openLeadDialog) {
      await window.__INBOX_V2_BRIDGE__.openLeadDialog(Number(leadId));
    }
  };

  const handleRescheduleNextDay = async (evItem: CalendarApiItem) => {
    const curDate = evItem.date || evItem.start_at.slice(0, 10);
    const baseMs = Date.parse(`${curDate}T12:00:00Z`);
    const nextDate = Number.isNaN(baseMs)
      ? toIsoDate(new Date(Date.now() + 86400000))
      : new Date(baseMs + 86400000).toISOString().slice(0, 10);
    const timePart = evItem.start_at.includes("T") ? evItem.start_at.slice(10) : "T12:00:00";
    const newStart = evItem.all_day ? nextDate : `${nextDate}${timePart}`;
    try {
      await apiFetch("/api/calendar/reschedule", {
        method: "POST",
        body: {
          uid: evItem.uid,
          item_kind: evItem.item_kind,
          item_id: evItem.id,
          new_start_at: newStart,
        },
      });
      setSelectedEvent(null);
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.("Событие перенесено (+1 день)", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Ошибка переноса",
        "error",
      );
    }
  };

  const handleCompleteEvent = async (evItem: CalendarApiItem) => {
    try {
      if (evItem.item_kind === "calendar_event") {
        await apiFetch(`/api/calendar/events/${evItem.id}`, {
          method: "PATCH",
          body: { status: "completed" },
        });
      }
      setSelectedEvent(null);
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.("Отмечено выполненным", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось обновить событие",
        "error",
      );
    }
  };

  const handleCreateCall = async (ev: React.FormEvent) => {
    ev.preventDefault();
    if (savingCall || !newCallTitle.trim()) return;
    setSavingCall(true);
    try {
      const hh = String(Number(newCallHour) || 16).padStart(2, "0");
      const hhEnd = String(Math.min(23, (Number(newCallHour) || 16) + 1)).padStart(2, "0");
      const startAt = `${newCallDate}T${hh}:00:00`;
      const endAt = `${newCallDate}T${hhEnd}:00:00`;
      const leadIdNum = newCallLeadId ? Number(newCallLeadId) : null;
      await apiFetch("/api/calendar/events", {
        method: "POST",
        body: {
          title: newCallTitle.trim(),
          start_at: startAt,
          end_at: endAt,
          event_type: "call",
          all_day: false,
          lead_id: leadIdNum,
          meet_link: newCallMeet.trim() || null,
          notes: newCallNotes.trim() || null,
          status: "scheduled",
        },
      });
      setNewCallOpen(false);
      setNewCallNotes("");
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.("Созвон запланирован", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось создать созвон",
        "error",
      );
    } finally {
      setSavingCall(false);
    }
  };

  const handleQuickCreate = async (ev: React.FormEvent) => {
    ev.preventDefault();
    if (savingQuick || !quickTitle.trim()) return;
    setSavingQuick(true);
    try {
      const startVal = quickStart.trim() || `${cursorDate}T14:00`;
      const endVal = quickEnd.trim() || `${startVal.slice(0, 10)}T14:30`;
      const normStart = startVal.length === 16 ? `${startVal}:00` : startVal;
      const normEnd = endVal.length === 16 ? `${endVal}:00` : endVal;
      const created = await apiFetch<CalendarApiItem>("/api/calendar/events", {
        method: "POST",
        body: {
          title: quickTitle.trim(),
          start_at: normStart,
          end_at: normEnd,
          event_type: quickType || "call",
          all_day: false,
          meet_link: quickLink.trim() || null,
          status: "scheduled",
        },
      });
      if (created?.uid) {
        setItems((prev) => (prev.some((x) => x.uid === created.uid) ? prev : [...prev, created]));
      }
      const createdDate = normStart.slice(0, 10);
      if (createdDate.length === 10) {
        setCursorDate(createdDate);
        setWeekOffset(0);
      }
      setQuickTitle("");
      setQuickLink("");
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.("Событие добавлено в календарь", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось создать событие",
        "error",
      );
    } finally {
      setSavingQuick(false);
    }
  };

  const handleDropReschedule = async (uid: string, targetDate: string) => {
    if (!uid || !targetDate) return;
    setDragOverDate(null);
    draggedUidRef.current = null;
    const matched = items.find((it) => it.uid === uid);
    setItems((prev) =>
      prev.map((it) =>
        it.uid === uid
          ? {
              ...it,
              date: targetDate,
              start_at: it.start_at.includes("T")
                ? `${targetDate}${it.start_at.slice(10)}`
                : targetDate,
            }
          : it,
      ),
    );
    try {
      const newStart = matched?.start_at?.includes("T")
        ? `${targetDate}${matched.start_at.slice(10)}`
        : targetDate;
      await apiFetch("/api/calendar/reschedule", {
        method: "POST",
        body: {
          uid,
          item_kind: matched?.item_kind,
          item_id: matched?.id,
          new_start_at: newStart,
        },
      });
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.(`Перенесено на ${targetDate}`, "ok");
    } catch (err) {
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось перенести событие",
        "error",
      );
    }
  };

  const handleSnoozeLead24h = async (leadId: number) => {
    const snoozeUntil = new Date(Date.now() + 24 * 3600 * 1000).toISOString().slice(0, 19);
    try {
      await patchLeadApi(leadId, { snooze_until: snoozeUntil, snooze_cancel_on_reply: 1 });
      await loadCalendarData();
      window.__CRM_BRIDGE__?.showToast?.("Snooze +24ч установлен", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось поставить Snooze",
        "error",
      );
    }
  };

  const mskNow = getCurrentMskTime();
  const isCurrentWeek = weekOffset === 0;
  const showNowLine =
    isCurrentWeek &&
    mskNow.minutesFromMidnight >= GRID_START_HOUR * 60 &&
    mskNow.minutesFromMidnight <= 20 * 60;
  const nowLineTopPx = Math.round(
    ((mskNow.minutesFromMidnight - GRID_START_HOUR * 60) / 60) * HOUR_HEIGHT_PX,
  );

  // Focus rail lists
  const todayCalls = useMemo(() => {
    if (focusData?.today_calls?.length) {
      return focusData.today_calls.map((c) => ({
        id: Number(c.id),
        title: String(c.title || "Созвон"),
        time: String(c.start_at || "").slice(11, 16) || "Сегодня",
        date: String(c.start_at || "").slice(0, 10),
        meet: c.meet_link ? String(c.meet_link) : "",
        leadId: c.lead_id != null ? Number(c.lead_id) : null,
      }));
    }
    return filteredItems
      .filter((i) => classifyEventTone(i) === "call")
      .slice(0, 4)
      .map((i) => ({
        id: i.id,
        title: i.title,
        time: parseMinutesFromIso(i.start_at).label,
        date: i.date,
        meet: i.meet_link || "",
        leadId: i.lead_id ?? null,
      }));
  }, [filteredItems, focusData]);

  const silentLeads = useMemo(() => {
    const explicit = leads.filter((l) => {
      if (l.video_status === "videos_silent_24h") return true;
      if (l.video_status === "videos_sent" && l.videos_sent_at) {
        const ms = Date.parse(normalizeDialogStamp(l.videos_sent_at));
        return !Number.isNaN(ms) && Date.now() - ms >= 24 * 3600 * 1000;
      }
      return false;
    });
    if (explicit.length > 0) return explicit.slice(0, 6);
    return (focusData?.stale_leads || []).slice(0, 5);
  }, [focusData?.stale_leads, leads]);

  const waitingVideosLeads = useMemo(
    () => leads.filter((l) => l.video_status === "waiting_videos").slice(0, 6),
    [leads],
  );

  return (
    <Theme theme={RESOLVED_THEME} mode={themeMode}>
      <div
        className="calendar-v7-shell"
        style={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
          background: "var(--bg-canvas, #0A0B0E)",
          color: "var(--text-primary, #F5F6FA)",
        }}
      >
        {/* Header */}
        <header className="subview-header">
          <div className="subview-title-group">
            <div className="subview-title-row">
              <h2 className="subview-title">Календарь и созвоны</h2>
              <span className="tag-pill" style={{ fontFamily: "var(--font-mono, monospace)" }}>
                {rangeLabel} · MSK
              </span>
              {loading ? (
                <span style={{ fontSize: "11.5px", color: "var(--text-muted, #6C727F)" }}>
                  Обновление...
                </span>
              ) : null}
            </div>
            <div className="subview-subtitle">
              Созвоны с лидами, дедлайны тестовых роликов и просроченные Snooze с быстрым выходом в чат
            </div>
          </div>

          <div className="subview-controls">
            <div className="seg-control">
              <button
                type="button"
                id="cal-prev-btn"
                className="seg-btn"
                aria-label="Предыдущий период"
                onClick={() => {
                  if (viewMode === "month") setCursorDate((d) => addMonthsIso(d, -1));
                  else if (viewMode === "day") setCursorDate((d) => addDaysIso(d, -1));
                  else setWeekOffset((w) => w - 1);
                }}
              >
                ←
              </button>
              <button
                type="button"
                id="cal-today-btn"
                className="seg-btn"
                onClick={() => {
                  setCursorDate(toIsoDate(new Date()));
                  setWeekOffset(0);
                }}
              >
                Сегодня
              </button>
              <button
                type="button"
                id="cal-next-btn"
                className="seg-btn"
                aria-label="Следующий период"
                onClick={() => {
                  if (viewMode === "month") setCursorDate((d) => addMonthsIso(d, 1));
                  else if (viewMode === "day") setCursorDate((d) => addDaysIso(d, 1));
                  else setWeekOffset((w) => w + 1);
                }}
              >
                →
              </button>
            </div>

            <div id="cal-view-switch" className="seg-control" role="group" aria-label="Вид календаря">
              <button
                type="button"
                className={`seg-btn${viewMode === "month" ? " active" : ""}`}
                data-cal-view="month"
                aria-pressed={viewMode === "month" ? "true" : "false"}
                onClick={() => setViewMode("month")}
              >
                Месяц
              </button>
              <button
                type="button"
                className={`seg-btn${viewMode === "week" ? " active" : ""}`}
                data-cal-view="week"
                aria-pressed={viewMode === "week" ? "true" : "false"}
                onClick={() => setViewMode("week")}
              >
                Неделя
              </button>
              <button
                type="button"
                className={`seg-btn${viewMode === "day" ? " active" : ""}`}
                data-cal-view="day"
                aria-pressed={viewMode === "day" ? "true" : "false"}
                onClick={() => setViewMode("day")}
              >
                День
              </button>
              <button
                type="button"
                className={`seg-btn${viewMode === "agenda" ? " active" : ""}`}
                data-cal-view="agenda"
                aria-pressed={viewMode === "agenda" ? "true" : "false"}
                onClick={() => setViewMode("agenda")}
              >
                Повестка
              </button>
            </div>

            <button
              type="button"
              id="cal-new-call-btn"
              className="btn-primary"
              onClick={() => {
                setNewCallDate(mskNow.dateStr || weekDates[0].iso);
                if (!newCallLeadId && leads[0]?.id) {
                  setNewCallLeadId(String(leads[0].id));
                }
                setNewCallOpen(true);
              }}
            >
              <Plus size={14} aria-hidden="true" /> Новый созвон
            </button>
          </div>
        </header>

        {/* Scrollable Content */}
        <div className="subview-scroll">
          <form
            id="calendar-event-form"
            onSubmit={handleQuickCreate}
            style={{
              display: "grid",
              gridTemplateColumns: "minmax(170px, 1.5fr) 120px 165px 165px minmax(140px, 1fr) auto",
              gap: "8px",
              alignItems: "center",
              marginBottom: "14px",
              padding: "10px 12px",
              borderRadius: "10px",
              border: "1px solid var(--hairline)",
              background: "var(--bg-list, rgba(255,255,255,0.03))",
            }}
          >
            <input
              id="cal-ev-title"
              name="title"
              type="text"
              className="modal-input"
              style={{ height: "32px", fontSize: "12.5px" }}
              placeholder="Название созвона / события..."
              value={quickTitle}
              onChange={(ev) => setQuickTitle(ev.target.value)}
              required
            />
            <select
              id="cal-ev-type"
              name="event_type"
              className="modal-input"
              style={{ height: "32px", fontSize: "12.5px" }}
              value={quickType}
              onChange={(ev) => setQuickType(ev.target.value)}
            >
              <option value="call">Созвон</option>
              <option value="meeting">Встреча</option>
              <option value="followup">Follow-up</option>
              <option value="task_deadline">Дедлайн</option>
            </select>
            <input
              id="cal-ev-start"
              name="start_at"
              type="datetime-local"
              className="modal-input"
              style={{ height: "32px", fontSize: "12px" }}
              value={quickStart}
              onChange={(ev) => setQuickStart(ev.target.value)}
              required
            />
            <input
              id="cal-ev-end"
              name="end_at"
              type="datetime-local"
              className="modal-input"
              style={{ height: "32px", fontSize: "12px" }}
              value={quickEnd}
              onChange={(ev) => setQuickEnd(ev.target.value)}
            />
            <input
              id="cal-ev-link"
              name="meet_link"
              type="text"
              className="modal-input"
              style={{ height: "32px", fontSize: "12.5px" }}
              placeholder="Ссылка Meet / Zoom"
              value={quickLink}
              onChange={(ev) => setQuickLink(ev.target.value)}
            />
            <button
              type="submit"
              id="cal-ev-submit-btn"
              className="btn-primary"
              disabled={savingQuick}
              style={{ height: "32px", whiteSpace: "nowrap" }}
            >
              {savingQuick ? "..." : "+ Добавить"}
            </button>
          </form>

          <div className="chip-bar" style={{ marginBottom: "16px" }}>
            <button
              type="button"
              className={`chip-filter${typeFilter === "all" ? " active" : ""}`}
              onClick={() => setTypeFilter("all")}
            >
              Все события
            </button>
            <button
              type="button"
              className={`chip-filter${typeFilter === "call" ? " active" : ""}`}
              onClick={() => setTypeFilter("call")}
            >
              Созвоны
            </button>
            <button
              type="button"
              className={`chip-filter${typeFilter === "followup" ? " active" : ""}`}
              onClick={() => setTypeFilter("followup")}
            >
              Фоллоу-апы / Snooze
            </button>
            <button
              type="button"
              className={`chip-filter${typeFilter === "deadline" ? " active" : ""}`}
              onClick={() => setTypeFilter("deadline")}
            >
              Дедлайны видосов
            </button>
          </div>

          <div className="calendar-layout">
            <div id="calendar-grid-container" className="calendar-grid-container" data-cal-view={viewMode}>
              {viewMode === "month" ? (
                <div className="cal-grid-wrap" style={{ padding: "10px" }}>
                  <div className="cal-weekdays-row">
                    {["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"].map((w) => (
                      <div key={w} className="cal-weekday-head">
                        {w}
                      </div>
                    ))}
                  </div>
                  <div className="cal-month-grid">
                    {monthGridDates.map((dStr) => {
                      const activeMonth = cursorDate.slice(0, 7);
                      const isOtherMonth = dStr.slice(0, 7) !== activeMonth;
                      const isToday = dStr === mskNow.dateStr;
                      const dayEvents = filteredItems.filter(
                        (ev) => (ev.date || ev.start_at.slice(0, 10)) === dStr,
                      );
                      const dayNum = Number(dStr.slice(8, 10));
                      return (
                        <div
                          key={dStr}
                          data-cal-date={dStr}
                          className={`cal-day-cell${isOtherMonth ? " is-muted-month" : ""}${isToday ? " is-today" : ""}${dragOverDate === dStr ? " is-drag-over" : ""}`}
                          onDragOver={(ev) => {
                            ev.preventDefault();
                            if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
                            if (dragOverDate !== dStr) setDragOverDate(dStr);
                          }}
                          onDragLeave={() => {
                            if (dragOverDate === dStr) setDragOverDate(null);
                          }}
                          onDrop={(ev) => {
                            ev.preventDefault();
                            const dtUid = ev.dataTransfer?.getData("text/plain") || "";
                            const uid = draggedUidRef.current || dtUid;
                            if (uid) handleDropReschedule(uid, dStr);
                            else setDragOverDate(null);
                          }}
                        >
                          <div className="cal-day-head">
                            <span className="cal-day-num">{dayNum}</span>
                            {dayEvents.length > 0 ? (
                              <span className="cal-day-count">{dayEvents.length}</span>
                            ) : null}
                          </div>
                          <div className="cal-day-items">
                            {dayEvents.map((evItem) => {
                              const tone = classifyEventTone(evItem);
                              const timeLbl = evItem.all_day
                                ? "День"
                                : parseMinutesFromIso(evItem.start_at).label;
                              return (
                                <div
                                  key={evItem.uid}
                                  draggable
                                  data-cal-uid={evItem.uid}
                                  data-cal-date={dStr}
                                  className={`cal-item-chip cal-event-card type-${tone}`}
                                  style={{ position: "relative", left: "auto", right: "auto", cursor: "grab" }}
                                  onDragStart={(de) => {
                                    draggedUidRef.current = evItem.uid;
                                    if (de.dataTransfer) {
                                      de.dataTransfer.effectAllowed = "move";
                                      de.dataTransfer.setData("text/plain", evItem.uid);
                                    }
                                  }}
                                  onDragEnd={() => {
                                    draggedUidRef.current = null;
                                    setDragOverDate(null);
                                  }}
                                  onClick={() => setSelectedEvent(evItem)}
                                >
                                  <span className="cal-chip-time">{timeLbl}</span>{" "}
                                  <strong className="cal-chip-title">{evItem.title}</strong>
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ) : viewMode === "week" ? (
                <div className="cal-grid-wrap">
                  <div className="cal-days-head">
                    <div
                      style={{
                        padding: "10px 8px",
                        fontSize: "11px",
                        color: "var(--text-muted, #6C727F)",
                        textAlign: "right",
                        fontFamily: "var(--font-mono, monospace)",
                      }}
                    >
                      MSK
                    </div>
                    {weekDates.map((d) => (
                      <div
                        key={d.iso}
                        className={`cal-day-col-head${d.iso === mskNow.dateStr ? " today" : ""}`}
                      >
                        <span>{d.label}</span>
                      </div>
                    ))}
                  </div>

                  <div className="cal-body-grid">
                    {showNowLine ? (
                      <div
                        className="cal-now-line"
                        data-now-label={mskNow.label}
                        style={{ top: `${nowLineTopPx}px`, zIndex: 2 }}
                      />
                    ) : null}

                    <div className="cal-hours-col">
                      {HOURS.map((h) => (
                        <div key={h} className="cal-hour-lbl">
                          {String(h).padStart(2, "0")}:00
                        </div>
                      ))}
                    </div>

                    {weekDates.map((dayInfo) => {
                      const dayEvents = filteredItems.filter((ev) => ev.date === dayInfo.iso);
                      const laidOut = layoutDayEvents(dayEvents);
                      return (
                        <div
                          key={dayInfo.iso}
                          data-cal-date={dayInfo.iso}
                          className={`cal-day-col cal-day-cell${dragOverDate === dayInfo.iso ? " is-drag-over" : ""}`}
                          onDragOver={(ev) => {
                            ev.preventDefault();
                            if (dragOverDate !== dayInfo.iso) setDragOverDate(dayInfo.iso);
                          }}
                          onDrop={(ev) => {
                            ev.preventDefault();
                            const dtUid = ev.dataTransfer?.getData("text/plain") || "";
                            const uid = draggedUidRef.current || dtUid;
                            if (uid) handleDropReschedule(uid, dayInfo.iso);
                            else setDragOverDate(null);
                          }}
                        >
                          {laidOut.map(({ item, startMin, endMin, colIdx, colCount }) => {
                            const topPx =
                              ((startMin - GRID_START_HOUR * 60) / 60) * HOUR_HEIGHT_PX + 2;
                            const heightPx = Math.max(
                              44,
                              ((endMin - startMin) / 60) * HOUR_HEIGHT_PX - 4,
                            );
                            const tone = classifyEventTone(item);
                            const timeLbl = parseMinutesFromIso(item.start_at).label;
                            const cardStyle: React.CSSProperties =
                              colCount > 1
                                ? {
                                    top: `${topPx}px`,
                                    height: `${heightPx}px`,
                                    width: `calc((100% - 10px - ${(colCount - 1) * 4}px) / ${colCount})`,
                                    left: `calc(5px + ${colIdx} * ((100% - 10px + 4px) / ${colCount}))`,
                                    right: "auto",
                                    zIndex: 3,
                                  }
                                : {
                                    top: `${topPx}px`,
                                    height: `${heightPx}px`,
                                    zIndex: 3,
                                  };

                            return (
                              <button
                                key={item.uid}
                                type="button"
                                draggable
                                data-cal-uid={item.uid}
                                className={`cal-item-chip cal-event-card type-${tone}`}
                                style={cardStyle}
                                onDragStart={(de) => {
                                  draggedUidRef.current = item.uid;
                                  de.dataTransfer?.setData("text/plain", item.uid);
                                }}
                                onClick={() => setSelectedEvent(item)}
                              >
                                <div
                                  style={{
                                    fontSize: "11.5px",
                                    fontWeight: 600,
                                    whiteSpace: "nowrap",
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                  }}
                                >
                                  {item.title}
                                </div>
                                <div
                                  style={{
                                    fontSize: "10.5px",
                                    color: "var(--text-secondary, #9A9FAA)",
                                    fontFamily: "var(--font-mono, monospace)",
                                  }}
                                >
                                  {timeLbl} MSK
                                </div>
                              </button>
                            );
                          })}
                        </div>
                      );
                    })}
                  </div>
                </div>
              ) : viewMode === "day" ? (
                <div className="cal-day-view-layout">
                  {[cursorDate, addDaysIso(cursorDate, 1)].map((dStr, idx) => {
                    const dayEvents = filteredItems.filter(
                      (ev) => (ev.date || ev.start_at.slice(0, 10)) === dStr,
                    );
                    return (
                      <div
                        key={dStr}
                        data-cal-date={dStr}
                        className="cal-day-cell cal-day-focus-col campaign-card"
                        style={{ cursor: "default" }}
                      >
                        <div className="cal-day-head">
                          <strong>{idx === 0 ? `Расписание на ${dStr}` : `Следующий день (${dStr})`}</strong>
                          <span className="tag-pill">{dayEvents.length}</span>
                        </div>
                        <div className="cal-day-items">
                          {dayEvents.length === 0 ? (
                            <span style={{ fontSize: "12.5px", color: "var(--text-muted)" }}>
                              Событий нет
                            </span>
                          ) : (
                            dayEvents.map((evItem) => (
                              <div
                                key={evItem.uid}
                                data-cal-uid={evItem.uid}
                                className="cal-item-chip"
                                onClick={() => setSelectedEvent(evItem)}
                              >
                                <strong>{evItem.title}</strong> ·{" "}
                                {parseMinutesFromIso(evItem.start_at).label} MSK
                              </div>
                            ))
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                  {filteredItems.length === 0 ? (
                    <div
                      className="campaign-card"
                      style={{
                        cursor: "default",
                        textAlign: "center",
                        color: "var(--text-muted, #6C727F)",
                        padding: "32px 16px",
                      }}
                    >
                      На выбранную неделю событий нет
                    </div>
                  ) : (
                    filteredItems.map((ev) => (
                      <div key={ev.uid} className="campaign-card" style={{ cursor: "default" }}>
                        <div
                          style={{
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "space-between",
                            gap: "12px",
                            flexWrap: "wrap",
                          }}
                        >
                          <div>
                            <div style={{ fontSize: "14px", fontWeight: 600 }}>{ev.title}</div>
                            <div
                              style={{
                                fontSize: "12px",
                                color: "var(--text-secondary, #9A9FAA)",
                                marginTop: "2px",
                              }}
                            >
                              {ev.date} · {parseMinutesFromIso(ev.start_at).label} MSK
                              {ev.lead_name ? ` · ${ev.lead_name}` : ""}
                            </div>
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            {(() => {
                              const meetHref = safeHref(ev.meet_link);
                              return meetHref ? (
                                <a
                                  className="btn-primary"
                                  style={{ textDecoration: "none", height: "28px", fontSize: "12px" }}
                                  href={meetHref}
                                  target="_blank"
                                  rel="noreferrer noopener"
                                >
                                  Войти в Meet
                                </a>
                              ) : null;
                            })()}
                            {ev.lead_id != null ? (
                              <button
                                type="button"
                                className="btn-subtle"
                                onClick={() => openChatForLead(ev.lead_id)}
                              >
                                Чат
                              </button>
                            ) : null}
                            <button
                              type="button"
                              className="btn-subtle"
                              onClick={() => setSelectedEvent(ev)}
                            >
                              Детали
                            </button>
                          </div>
                        </div>
                        {ev.notes ? (
                          <div style={{ fontSize: "12.5px", color: "var(--text-secondary, #9A9FAA)" }}>
                            {ev.notes}
                          </div>
                        ) : null}
                      </div>
                    ))
                  )}
                </div>
              )}
            </div>

            {/* Right Focus Column */}
            <aside className="focus-rail" aria-label="Фокус на сегодня">
              <div>
                <div className="dossier-sec-title" style={{ marginBottom: "8px" }}>
                  Фокус на сегодня · Созвоны ({todayCalls.length})
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                  {todayCalls.length === 0 ? (
                    <span style={{ fontSize: "12px", color: "var(--text-muted, #6C727F)" }}>
                      Созвонов на сегодня нет
                    </span>
                  ) : (
                    todayCalls.slice(0, 4).map((call) => (
                      <div key={call.id} className="focus-item">
                        <div style={{ fontSize: "12.5px", fontWeight: 600 }}>{call.title}</div>
                        <div
                          style={{
                            fontSize: "11.5px",
                            color: "var(--accent, #1E7CF5)",
                            fontFamily: "var(--font-mono, monospace)",
                            display: "inline-flex",
                            alignItems: "center",
                            gap: "5px",
                          }}
                        >
                          <Clock size={11} aria-hidden="true" />
                          {call.date} · {call.time} MSK
                        </div>
                        <div style={{ display: "flex", gap: "6px", marginTop: "2px" }}>
                          {(() => {
                            const callMeetHref = safeHref(call.meet);
                            return callMeetHref ? (
                              <a
                                className="btn-primary"
                                style={{
                                  textDecoration: "none",
                                  height: "25px",
                                  fontSize: "11.5px",
                                  padding: "0 9px",
                                }}
                                href={callMeetHref}
                                target="_blank"
                                rel="noreferrer noopener"
                              >
                                Meet
                              </a>
                            ) : null;
                          })()}
                          {call.leadId != null ? (
                            <button
                              type="button"
                              className="btn-subtle"
                              style={{ height: "25px", fontSize: "11.5px" }}
                              onClick={() => openChatForLead(call.leadId)}
                            >
                              Открыть чат
                            </button>
                          ) : null}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>

              <div style={{ borderTop: "1px solid var(--hairline)", paddingTop: "12px" }}>
                <div
                  className="dossier-sec-title"
                  style={{ color: "var(--red, #FF453A)", marginBottom: "8px" }}
                >
                  Тишина &gt;24ч ({silentLeads.length})
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "7px" }}>
                  {silentLeads.length === 0 ? (
                    <span style={{ fontSize: "12px", color: "var(--text-muted, #6C727F)" }}>
                      Просроченных ответов нет
                    </span>
                  ) : (
                    silentLeads.map((l) => (
                      <div key={l.id} className="focus-item">
                        <div
                          style={{
                            display: "flex",
                            justifyContent: "space-between",
                            fontSize: "12.5px",
                            fontWeight: 600,
                            gap: "6px",
                          }}
                        >
                          <span>{l.name || l.username || `Лид #${l.id}`}</span>
                          <span
                            style={{
                              fontFamily: "var(--font-mono, monospace)",
                              color: "var(--text-muted, #6C727F)",
                            }}
                          >
                            {formatMoney(l.amount, l.currency || "USD")}
                          </span>
                        </div>
                        <div style={{ display: "flex", gap: "6px" }}>
                          <button
                            type="button"
                            className="btn-subtle"
                            style={{ height: "25px", fontSize: "11.5px" }}
                            onClick={() => openChatForLead(l.id)}
                          >
                            Написать пинг
                          </button>
                          <button
                            type="button"
                            className="btn-subtle"
                            style={{ height: "25px", fontSize: "11.5px" }}
                            onClick={() => handleSnoozeLead24h(l.id)}
                          >
                            +24ч
                          </button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>

              <div style={{ borderTop: "1px solid var(--hairline)", paddingTop: "12px" }}>
                <div
                  className="dossier-sec-title"
                  style={{ color: "var(--amber-muted, #E5B842)", marginBottom: "8px" }}
                >
                  Ждут видосы ({waitingVideosLeads.length})
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "7px" }}>
                  {waitingVideosLeads.length === 0 ? (
                    <span style={{ fontSize: "12px", color: "var(--text-muted, #6C727F)" }}>
                      Очередь пуста
                    </span>
                  ) : (
                    waitingVideosLeads.map((l) => (
                      <div key={l.id} className="focus-item">
                        <div style={{ fontSize: "12.5px", fontWeight: 600 }}>
                          {l.name || l.username || `Лид #${l.id}`}
                          {l.company ? ` · ${l.company}` : ""}
                        </div>
                        <button
                          type="button"
                          className="btn-subtle"
                          style={{
                            height: "25px",
                            fontSize: "11.5px",
                            alignSelf: "flex-start",
                          }}
                          onClick={() => openChatForLead(l.id)}
                        >
                          <MessageSquare size={11} aria-hidden="true" /> В чат
                        </button>
                      </div>
                    ))
                  )}
                </div>
              </div>
            </aside>
          </div>
        </div>

        {/* Event Detail Modal */}
        {selectedEvent ? (
          <div
            className="modal-backdrop open"
            onMouseDown={(ev) => {
              if (ev.target === ev.currentTarget) setSelectedEvent(null);
            }}
          >
            <div className="cmd-palette" style={{ width: "460px", padding: "20px", gap: "14px" }}>
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: "10px",
                }}
              >
                <div>
                  <strong style={{ fontSize: "15px" }}>{selectedEvent.title}</strong>
                  <div
                    style={{
                      fontSize: "12px",
                      color: "var(--accent, #1E7CF5)",
                      fontFamily: "var(--font-mono, monospace)",
                      marginTop: "2px",
                    }}
                  >
                    {selectedEvent.date} · {parseMinutesFromIso(selectedEvent.start_at).label} MSK
                  </div>
                </div>
                <button
                  type="button"
                  className="btn-subtle"
                  onClick={() => setSelectedEvent(null)}
                >
                  Закрыть
                </button>
              </div>

              <div
                style={{
                  padding: "11px 13px",
                  borderRadius: "10px",
                  background: "var(--bg-surface, rgba(255,255,255,0.045))",
                  display: "flex",
                  flexDirection: "column",
                  gap: "6px",
                  fontSize: "12.5px",
                }}
              >
                {selectedEvent.lead_name || selectedEvent.lead_username ? (
                  <div>
                    <strong>Лид:</strong> {selectedEvent.lead_name || selectedEvent.lead_username}
                    {selectedEvent.lead_company ? ` · ${selectedEvent.lead_company}` : ""}
                  </div>
                ) : null}
                {selectedEvent.meet_link ? (
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: "8px",
                    }}
                  >
                    {(() => {
                      const selectedMeetHref = safeHref(selectedEvent.meet_link);
                      return selectedMeetHref ? (
                        <a
                          className="dossier-link"
                          href={selectedMeetHref}
                          target="_blank"
                          rel="noreferrer noopener"
                          style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}
                        >
                          {selectedEvent.meet_link}
                          <ExternalLink size={11} aria-hidden="true" />
                        </a>
                      ) : (
                        <span className="dossier-link" style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}>
                          {selectedEvent.meet_link}
                        </span>
                      );
                    })()}
                    <button
                      type="button"
                      className="btn-subtle"
                      style={{ height: "24px", fontSize: "11px" }}
                      onClick={() => {
                        navigator.clipboard?.writeText(selectedEvent.meet_link || "").catch(() => {});
                        window.__CRM_BRIDGE__?.showToast?.("Ссылка Meet скопирована", "ok");
                      }}
                    >
                      <Copy size={11} aria-hidden="true" /> Копировать
                    </button>
                  </div>
                ) : null}
                {selectedEvent.notes ? (
                  <div style={{ color: "var(--text-secondary, #9A9FAA)" }}>
                    {selectedEvent.notes}
                  </div>
                ) : null}
              </div>

              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  gap: "8px",
                  flexWrap: "wrap",
                }}
              >
                <div style={{ display: "flex", gap: "6px" }}>
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={() => handleRescheduleNextDay(selectedEvent)}
                  >
                    Перенести (+1 день)
                  </button>
                  {selectedEvent.item_kind === "calendar_event" ? (
                    <button
                      type="button"
                      className="btn-subtle"
                      onClick={() => handleCompleteEvent(selectedEvent)}
                    >
                      Выполнено
                    </button>
                  ) : null}
                </div>
                {selectedEvent.lead_id != null ? (
                  <button
                    type="button"
                    className="btn-primary"
                    onClick={() => {
                      const lid = selectedEvent.lead_id;
                      setSelectedEvent(null);
                      openChatForLead(lid);
                    }}
                  >
                    Открыть чат
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        ) : null}

        {/* + New Call Modal */}
        {newCallOpen ? (
          <div
            className="modal-backdrop open"
            onMouseDown={(ev) => {
              if (ev.target === ev.currentTarget) setNewCallOpen(false);
            }}
          >
            <form
              className="cmd-palette"
              style={{ width: "440px", padding: "20px", gap: "14px" }}
              onSubmit={handleCreateCall}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <strong
                  style={{
                    fontSize: "15px",
                    fontWeight: 600,
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "7px",
                  }}
                >
                  <CalendarDays size={16} aria-hidden="true" /> Новый созвон с лидом
                </strong>
                <button
                  type="button"
                  className="comp-btn"
                  aria-label="Закрыть"
                  onClick={() => setNewCallOpen(false)}
                >
                  <X size={16} aria-hidden="true" />
                </button>
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                <select
                  className="modal-input"
                  value={newCallLeadId}
                  onChange={(ev) => setNewCallLeadId(ev.target.value)}
                >
                  <option value="">Без привязки к лиду</option>
                  {leads.map((l) => (
                    <option key={l.id} value={String(l.id)}>
                      {(l.name || l.username || `Лид #${l.id}`) +
                        (l.company ? ` · ${l.company}` : "")}
                    </option>
                  ))}
                </select>

                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "8px" }}>
                  <input
                    type="date"
                    className="modal-input"
                    value={newCallDate}
                    onChange={(ev) => setNewCallDate(ev.target.value)}
                    required
                  />
                  <select
                    className="modal-input"
                    value={newCallHour}
                    onChange={(ev) => setNewCallHour(ev.target.value)}
                  >
                    {HOURS.map((h) => (
                      <option key={h} value={String(h)}>
                        {String(h).padStart(2, "0")}:00 MSK
                      </option>
                    ))}
                  </select>
                </div>

                <input
                  type="text"
                  className="modal-input"
                  value={newCallTitle}
                  onChange={(ev) => setNewCallTitle(ev.target.value)}
                  placeholder="Тема созвона"
                  required
                />
                <input
                  type="text"
                  className="modal-input"
                  value={newCallMeet}
                  onChange={(ev) => setNewCallMeet(ev.target.value)}
                  placeholder="Ссылка на Meet / Zoom (необязательно)"
                />
                <input
                  type="text"
                  className="modal-input"
                  value={newCallNotes}
                  onChange={(ev) => setNewCallNotes(ev.target.value)}
                  placeholder="Комментарий к созвону"
                />
              </div>

              <div style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}>
                <button
                  type="button"
                  className="btn-subtle"
                  onClick={() => setNewCallOpen(false)}
                >
                  Отмена
                </button>
                <button type="submit" className="btn-primary" disabled={savingCall}>
                  {savingCall ? "Сохраняем..." : "Запланировать созвон"}
                </button>
              </div>
            </form>
          </div>
        ) : null}
      </div>
    </Theme>
  );
}
