import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@astryxdesign/core/astryx.css";
import "@astryxdesign/theme-neutral/theme.css";
import "./styles/inbox-v2.css";
import { CalendarApp } from "./components/CalendarApp";
import { InboxApp } from "./components/InboxApp";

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
      <CalendarApp />
    </StrictMode>,
  );
}

function mountAll() {
  mountInboxV2();
  mountCalendarV7();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mountAll, { once: true });
} else {
  mountAll();
}
