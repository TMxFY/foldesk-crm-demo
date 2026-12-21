import { StrictMode, useEffect, useState, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import "@astryxdesign/core/astryx.css";
import "@astryxdesign/theme-neutral/theme.css";
import "./styles/inbox-v2.css";
import { CalendarApp } from "./components/CalendarApp";
import { InboxApp } from "./components/InboxApp";
import { PipelineV7 } from "./components/PipelineV7";
import { OutreachV7 } from "./components/OutreachV7";
import { AnalyticsV7 } from "./components/AnalyticsV7";

function isSheetHostVisible(hostEl: HTMLElement, extraSelectors?: string[]): boolean {
  const ws = document.getElementById("workspace-main");
  if (ws && ws.dataset.viewMode && ws.dataset.viewMode !== "sheet") {
    return true;
  }
  if (hostEl.hidden || hostEl.closest("[hidden]") != null) {
    return false;
  }
  if (extraSelectors?.length) {
    for (const sel of extraSelectors) {
      const el = document.querySelector(sel) as HTMLElement | null;
      if (el && (el.hidden || el.closest("[hidden]") != null)) {
        return false;
      }
    }
  }
  return true;
}

function LazySheetGate({
  hostEl,
  extraSelectors,
  children,
}: {
  hostEl: HTMLElement;
  extraSelectors?: string[];
  children: ReactNode;
}) {
  const [activated, setActivated] = useState(() =>
    isSheetHostVisible(hostEl, extraSelectors),
  );

  useEffect(() => {
    if (activated) return;
    const check = () => {
      if (isSheetHostVisible(hostEl, extraSelectors)) {
        setActivated(true);
      }
    };
    check();
    const obs = new MutationObserver(check);
    const targets = new Set<HTMLElement>([hostEl]);
    const ws = document.getElementById("workspace-main");
    if (ws) targets.add(ws);
    let p: HTMLElement | null = hostEl.parentElement;
    while (p && p !== document.body) {
      targets.add(p);
      p = p.parentElement;
    }
    if (extraSelectors?.length) {
      for (const sel of extraSelectors) {
        const el = document.querySelector(sel) as HTMLElement | null;
        if (el) targets.add(el);
      }
    }
    for (const t of targets) {
      obs.observe(t, {
        attributes: true,
        attributeFilter: ["hidden", "data-view-mode", "data-active-sheet"],
      });
    }
    window.addEventListener("hashchange", check);
    return () => {
      obs.disconnect();
      window.removeEventListener("hashchange", check);
    };
  }, [activated, extraSelectors, hostEl]);

  if (!activated) return null;
  return <>{children}</>;
}

function mountInboxV2() {
  const host =
    document.getElementById("inbox-v2-host") ||
    (document.querySelector('.messenger-grid[data-sheet="inbox"]') as HTMLElement | null);

  if (!host) return;
  if (!host.id) host.id = "inbox-v2-host";

  // Signal to app.js immediately that React Inbox v2 owns #s04 / #s05 / #s06
  window.__INBOX_V2_ACTIVE__ = true;
  host.dataset.inboxV2 = "mounted";

  // Remove only the SSR fallback inbox sections while keeping .inspector-col > #s09 alive for Leads card drawer
  for (const legacySel of ["#s04", "#s05", "#s06", "#tg-web-a-panel"]) {
    const node = host.querySelector(legacySel);
    if (node && !node.closest("#inbox-v2-root")) {
      node.remove();
    }
  }

  let mountPoint = document.getElementById("inbox-v2-root");
  if (!mountPoint) {
    mountPoint = document.createElement("div");
    mountPoint.id = "inbox-v2-root";
    mountPoint.className = "inbox-v2-root";
    host.prepend(mountPoint);
  }

  createRoot(mountPoint).render(
    <StrictMode>
      <InboxApp hostEl={host} />
    </StrictMode>,
  );
}

function mountCalendarV7() {
  const host =
    document.getElementById("calendar") ||
    document.getElementById("calendar-v7-host");
  if (!host || host.dataset.calendarV7 === "mounted") return;
  (window as unknown as Record<string, unknown>).__CALENDAR_V7_ACTIVE__ = true;
  host.dataset.calendarV7 = "mounted";

  // Replace SSR fallback calendar markup while preserving the outer #calendar[data-sheet="calendar"] host
  let mountPoint = document.getElementById("calendar-v7-root");
  if (!mountPoint) {
    host.replaceChildren();
    mountPoint = document.createElement("div");
    mountPoint.id = "calendar-v7-root";
    mountPoint.className = "calendar-v7-root";
    mountPoint.style.height = "100%";
    mountPoint.style.width = "100%";
    host.appendChild(mountPoint);
  }

  createRoot(mountPoint).render(
    <StrictMode>
      <LazySheetGate hostEl={host}>
        <CalendarApp />
      </LazySheetGate>
    </StrictMode>,
  );
}

function mountPipelineV7() {
  const s07 = document.getElementById("s07");
  const host = document.getElementById("pipeline-v7-host") || s07;
  if (!host || host.dataset.pipelineV7 === "mounted") return;
  (window as unknown as Record<string, unknown>).__PIPELINE_V7_ACTIVE__ = true;
  host.dataset.pipelineV7 = "mounted";

  // Hide legacy SSR header/board while keeping #pipeline-analytics-bar hydrated in DOM
  for (const legacySel of ["#leads-view-bar", "#s07 > .pipeline-header", "#pipeline-counter-strip", "#board-view"]) {
    const node = document.querySelector(legacySel);
    if (node && !node.closest("#pipeline-v7-host")) {
      node.remove();
    }
  }
  const bar = document.getElementById("pipeline-analytics-bar");
  if (bar) bar.hidden = true;

  let mountPoint = document.getElementById("pipeline-v7-root");
  if (!mountPoint) {
    mountPoint = document.createElement("div");
    mountPoint.id = "pipeline-v7-root";
    mountPoint.className = "pipeline-v7-root";
    host.appendChild(mountPoint);
  }

  createRoot(mountPoint).render(
    <StrictMode>
      <LazySheetGate hostEl={host} extraSelectors={["#s07"]}>
        <PipelineV7 />
      </LazySheetGate>
    </StrictMode>,
  );
}

function mountOutreachV7() {
  const pane = document.getElementById("outreach-campaigns-pane");
  const host = document.getElementById("outreach-v7-host") || pane;
  if (!host || host.dataset.outreachV7 === "mounted") return;
  (window as unknown as Record<string, unknown>).__OUTREACH_V7_ACTIVE__ = true;
  host.dataset.outreachV7 = "mounted";

  for (const legacySel of ["#outreach-kpi-grid", "#outreach-campaigns-pane > .outreach-grid"]) {
    const node = document.querySelector(legacySel);
    if (node && !node.closest("#outreach-v7-host")) {
      node.remove();
    }
  }

  let mountPoint = document.getElementById("outreach-v7-root");
  if (!mountPoint) {
    mountPoint = document.createElement("div");
    mountPoint.id = "outreach-v7-root";
    mountPoint.className = "outreach-v7-root";
    host.appendChild(mountPoint);
  }

  createRoot(mountPoint).render(
    <StrictMode>
      <LazySheetGate hostEl={host} extraSelectors={["#outreach", "#outreach-campaigns-pane"]}>
        <OutreachV7 />
      </LazySheetGate>
    </StrictMode>,
  );
}

function mountAnalyticsV7() {
  const analyticsSec = document.getElementById("analytics");
  const host = document.getElementById("analytics-v7-host") || analyticsSec;
  if (!host || host.dataset.analyticsV7 === "mounted") return;
  (window as unknown as Record<string, unknown>).__ANALYTICS_V7_ACTIVE__ = true;
  host.dataset.analyticsV7 = "mounted";

  if (analyticsSec) {
    for (const child of Array.from(analyticsSec.children)) {
      if (child.id !== "analytics-v7-host" && !child.contains(host)) {
        child.remove();
      }
    }
  }

  let mountPoint = document.getElementById("analytics-v7-root");
  if (!mountPoint) {
    mountPoint = document.createElement("div");
    mountPoint.id = "analytics-v7-root";
    mountPoint.className = "analytics-v7-root";
    host.appendChild(mountPoint);
  }

  createRoot(mountPoint).render(
    <StrictMode>
      <LazySheetGate hostEl={host} extraSelectors={["#analytics"]}>
        <AnalyticsV7 />
      </LazySheetGate>
    </StrictMode>,
  );
}

function mountAll() {
  mountInboxV2();
  mountCalendarV7();
  mountPipelineV7();
  mountOutreachV7();
  mountAnalyticsV7();
}

const PRELOAD_RELOAD_KEY = "crmtg_preload_reload_ts";
const PRELOAD_RELOAD_COOLDOWN_MS = 60_000;

window.addEventListener("vite:preloadError", (event) => {
  try {
    const now = Date.now();
    const lastRaw = window.sessionStorage.getItem(PRELOAD_RELOAD_KEY);
    const lastTs = lastRaw ? Number(lastRaw) : 0;
    if (Number.isFinite(lastTs) && lastTs > 0 && now - lastTs < PRELOAD_RELOAD_COOLDOWN_MS) {
      return;
    }
    window.sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(now));
    event.preventDefault();
    window.location.reload();
  } catch {
    // Ignore storage failures in restricted browsers to avoid reload loops.
  }
});

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mountAll, { once: true });
} else {
  mountAll();
}
