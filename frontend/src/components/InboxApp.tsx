import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Theme } from "@astryxdesign/core/theme";
import {
  apiFetch,
  markDialogReadApi,
  markDialogUnreadApi,
} from "../api";
import * as themeMod from "../theme";
import { useInboxStore } from "../hooks/useInboxStore";
import type { DialogItem, LeadItem, SnippetItem } from "../types";
import {
  isDialogWaitingOurAnswer,
  isLeadStatusClosed,
  matchLeadForDialog,
  normalizeDialogStamp,
} from "../utils/format";
import { ClientContextPanel, type InternalNoteRecord } from "./ClientContextPanel";
import { CommandPalette } from "./CommandPalette";
import { DialogListPane } from "./DialogListPane";
import { NotificationsPopover, type NotificationFeedItem } from "./NotificationsPopover";
import { ThreadPane } from "./ThreadPane";

const RESOLVED_THEME = ((themeMod as Record<string, unknown>).softugcTheme ??
  (themeMod as Record<string, unknown>).foldeskTheme) as React.ComponentProps<
  typeof Theme
>["theme"];

type ExtStoreShape = ReturnType<typeof useInboxStore> & {
  activeQueue?: string;
  setActiveQueue?: (queue: string) => void;
  handleSelectQueue?: (queue: string) => Promise<void> | void;
  allDialogs?: DialogItem[];
  internalNotes?: InternalNoteRecord[];
  mediaSnippets?: SnippetItem[];
  notifications?: NotificationFeedItem[];
  presenceUsers?: Array<Record<string, unknown>>;
  hasMoreMessages?: boolean;
  loadingOlderMessages?: boolean;
  handleLoadOlderMessages?: () => Promise<void>;
  handleReactMessage?: (msgId: number, emoji: string) => Promise<void>;
  handleForwardMessage?: (msgId: number, targetDialogId: number) => Promise<void>;
  handleDeleteMessage?: (msgId: number, revoke?: boolean) => Promise<void>;
  handlePinMessage?: (msgId: number, unpin?: boolean) => Promise<void>;
  handleTranscribeMessage?: (msgId: number) => Promise<void>;
  handleAddInternalNote?: (
    arg1: number | string,
    arg2?: string | string[],
    arg3?: string[],
  ) => Promise<unknown>;
  handleRunVideoMacro?: (leadId: number) => Promise<void>;
  handleEnrichLead?: (leadId: number) => Promise<void>;
  handleChatState?: (
    dialogIdOrPatch: number | Record<string, unknown>,
    maybePatch?: Record<string, unknown>,
  ) => Promise<void>;
  handleSendScheduledText?: (
    text: string,
    scheduleDate: string,
  ) => Promise<"sent" | "failed-bubble" | "rejected">;
  handleMarkAllNotifsRead?: (notifId?: number) => Promise<void>;
};

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName.toUpperCase();
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

function getDomThemeMode(): "dark" | "light" {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function isInboxContainerVisible(hostEl: HTMLElement): boolean {
  if (typeof document === "undefined") return true;
  const ws = document.getElementById("workspace-main");
  if (ws && ws.dataset.viewMode && ws.dataset.viewMode !== "sheet") {
    return true;
  }
  if (hostEl.hidden || hostEl.closest("[hidden]") != null) {
    return false;
  }
  const activeSheet = ws?.dataset.activeSheet;
  if (activeSheet && activeSheet !== "inbox" && activeSheet !== "s04") {
    return false;
  }
  return true;
}

export function InboxApp({ hostEl }: { hostEl: HTMLElement }) {
  const store = useInboxStore() as ExtStoreShape;
  const [inboxActivated, setInboxActivated] = useState<boolean>(() =>
    isInboxContainerVisible(hostEl),
  );

  const [themeMode, setThemeMode] = useState<"dark" | "light">(getDomThemeMode);
  const [clientPanelOpen, setClientPanelOpen] = useState<boolean>(true);
  const [dealPopupOpen, setDealPopupOpen] = useState<boolean>(false);
  const [mobilePane, setMobilePane] = useState<"list" | "thread">("list");

  const [localQueue, setLocalQueue] = useState<string>("all");
  const [cmdOpen, setCmdOpen] = useState<boolean>(false);
  const [notifOpen, setNotifOpen] = useState<boolean>(false);
  const [tgDigestEnabled, setTgDigestEnabled] = useState<boolean>(true);
  const [localNotifications, setLocalNotifications] = useState<NotificationFeedItem[]>([]);
  const [localInternalNotes, setLocalInternalNotes] = useState<InternalNoteRecord[]>([]);
  const [localMediaSnippets, setLocalMediaSnippets] = useState<SnippetItem[]>([]);
  const [externalSnippetRequest, setExternalSnippetRequest] = useState<{
    text: string;
    shortcut: string;
    seq: number;
  } | null>(null);

  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const activeQueue = store.activeQueue ?? localQueue;
  const setActiveQueue = useCallback(
    (nextQueue: string) => {
      setLocalQueue(nextQueue);
      if (typeof store.handleSelectQueue === "function") {
        store.handleSelectQueue(nextQueue);
      } else {
        store.setActiveQueue?.(nextQueue);
      }
      window.dispatchEvent(
        new CustomEvent("softugc:active-queue-updated", { detail: { queue: nextQueue } }),
      );
    },
    [store],
  );

  // Defer secondary Inbox metadata fetches (/api/media-snippets, fallback /api/notifications) until Inbox is visible
  useEffect(() => {
    if (inboxActivated) return;
    const check = () => {
      if (isInboxContainerVisible(hostEl)) {
        setInboxActivated(true);
      }
    };
    check();
    const obs = new MutationObserver(check);
    const targets = new Set<HTMLElement>([hostEl]);
    const ws = document.getElementById("workspace-main");
    if (ws) targets.add(ws);
    let parent: HTMLElement | null = hostEl.parentElement;
    while (parent && parent !== document.body) {
      targets.add(parent);
      parent = parent.parentElement;
    }
    for (const target of targets) {
      obs.observe(target, {
        attributes: true,
        attributeFilter: ["hidden", "data-view-mode", "data-active-sheet"],
      });
    }
    window.addEventListener("hashchange", check);
    window.addEventListener("softugc:sheet-changed", check);
    return () => {
      obs.disconnect();
      window.removeEventListener("hashchange", check);
      window.removeEventListener("softugc:sheet-changed", check);
    };
  }, [hostEl, inboxActivated]);

  // Sync theme mode with <html data-theme> and softugc:theme-change event
  useEffect(() => {
    const sync = () => setThemeMode(getDomThemeMode());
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

  const toggleThemeMode = useCallback(() => {
    const next: "dark" | "light" = themeMode === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try {
      window.localStorage.setItem("softugc_theme", next);
    } catch {
      /* ignore storage failure */
    }
    setThemeMode(next);
    window.dispatchEvent(new CustomEvent("softugc:theme-change", { detail: { theme: next } }));
  }, [themeMode]);

  useEffect(() => {
    hostEl.dataset.mobilePane = mobilePane;
  }, [hostEl, mobilePane]);

  useEffect(() => {
    if (store.selectedDialog) {
      setMobilePane("thread");
    } else {
      setMobilePane("list");
    }
  }, [store.selectedDialog?.id]);

  // Load internal notes for selected dialog when not already provided by store
  useEffect(() => {
    if (Array.isArray(store.internalNotes)) return;
    const dlgId = store.selectedDialog?.id;
    if (!dlgId) {
      setLocalInternalNotes([]);
      return;
    }
    let cancelled = false;
    apiFetch<InternalNoteRecord[]>(`/api/dialogs/${dlgId}/notes`)
      .then((rows) => {
        if (!cancelled && Array.isArray(rows)) setLocalInternalNotes(rows);
      })
      .catch(() => {
        if (!cancelled) setLocalInternalNotes([]);
      });
    return () => {
      cancelled = true;
    };
  }, [store.internalNotes, store.selectedDialog?.id]);

  // Load media snippets / macros fallback once Inbox is visible
  useEffect(() => {
    if (!inboxActivated || Array.isArray(store.mediaSnippets)) return;
    let cancelled = false;
    apiFetch<SnippetItem[]>("/api/media-snippets")
      .then((rows) => {
        if (!cancelled && Array.isArray(rows)) setLocalMediaSnippets(rows);
      })
      .catch(() => {
        if (!cancelled) setLocalMediaSnippets([]);
      });
    return () => {
      cancelled = true;
    };
  }, [inboxActivated, store.mediaSnippets]);

  // Load notifications feed fallback once Inbox is visible
  const loadNotifications = useCallback(async () => {
    if (!inboxActivated || Array.isArray(store.notifications)) return;
    try {
      const rows = await apiFetch<NotificationFeedItem[]>("/api/notifications");
      if (Array.isArray(rows)) setLocalNotifications(rows);
    } catch {
      /* notifications endpoint optional before Wave B backend merge */
    }
  }, [inboxActivated, store.notifications]);

  useEffect(() => {
    if (!inboxActivated) return;
    loadNotifications();
  }, [inboxActivated, loadNotifications]);

  const notifications = store.notifications ?? localNotifications;
  const internalNotes = store.internalNotes ?? localInternalNotes;
  const mediaSnippets = useMemo(() => {
    if (Array.isArray(store.mediaSnippets) && store.mediaSnippets.length > 0) {
      return store.mediaSnippets;
    }
    return localMediaSnippets.length > 0 ? localMediaSnippets : store.snippets;
  }, [localMediaSnippets, store.mediaSnippets, store.snippets]);

  // Broadcast live queue counts to the 56px left rail
  useEffect(() => {
    const queueCounts = {
      all: store.visibleDialogs.length,
      waiting_videos: 0,
      videos_silent_24h: 0,
      whales: 0,
    };
    for (const d of store.visibleDialogs) {
      const lead = matchLeadForDialog(d, store.leads) as (LeadItem & {
        video_status?: string | null;
        videos_sent_at?: string | null;
      }) | null;
      if (
        isLeadStatusClosed(
          lead?.status || d.lead_status,
          lead?.airtable_status || d.lead_airtable_status,
        )
      ) {
        continue;
      }
      const vs = String(
        lead?.video_status ||
          (d as DialogItem & { video_status?: string | null }).video_status ||
          "",
      ).toLowerCase();
      if (vs === "waiting_videos") queueCounts.waiting_videos += 1;
      if (vs === "videos_silent_24h") {
        queueCounts.videos_silent_24h += 1;
      } else if (vs === "videos_sent") {
        const refStamp = lead?.videos_sent_at || d.last_message_at;
        const ms = refStamp ? Date.parse(normalizeDialogStamp(refStamp)) : NaN;
        if (!Number.isNaN(ms) && Date.now() - ms >= 24 * 3600 * 1000) {
          queueCounts.videos_silent_24h += 1;
        }
      }
      if (Number(lead?.amount ?? d.lead_amount ?? 0) >= 5000) {
        queueCounts.whales += 1;
      }
    }
    window.dispatchEvent(new CustomEvent("softugc:queue-counts", { detail: queueCounts }));
  }, [store.leads, store.visibleDialogs]);

  // Bridge events from 56px left rail (queues, notifications, ⌘K)
  useEffect(() => {
    const onQueueEvent = (ev: Event) => {
      const detail = (ev as CustomEvent<{ queue?: string } | string>).detail;
      const nextQ = typeof detail === "string" ? detail : detail?.queue;
      if (nextQ) setActiveQueue(nextQ);
    };
    const onToggleNotif = () => setNotifOpen((v) => !v);
    const onOpenCmd = () => setCmdOpen(true);

    window.addEventListener("softugc:queue-change", onQueueEvent);
    window.addEventListener("softugc:set-queue", onQueueEvent);
    window.addEventListener("crm:queue-select", onQueueEvent);
    window.addEventListener("crm:queue-change", onQueueEvent);
    window.addEventListener("softugc:toggle-notifications", onToggleNotif);
    window.addEventListener("softugc:open-cmd-palette", onOpenCmd);

    // Attach helpers to bridges so rail can also call directly
    if (window.__INBOX_V2_BRIDGE__) {
      const bridgeObj = window.__INBOX_V2_BRIDGE__ as unknown as Record<string, unknown>;
      bridgeObj.setQueue = setActiveQueue;
      bridgeObj.setVladQueue = setActiveQueue;
      bridgeObj.openCommandPalette = () => setCmdOpen(true);
      bridgeObj.toggleNotifications = () => setNotifOpen((v) => !v);
      bridgeObj.openNotifications = () => setNotifOpen((v) => !v);
    }
    if (window.__CRM_BRIDGE__) {
      const crmBridge = window.__CRM_BRIDGE__ as unknown as Record<string, unknown>;
      if (typeof crmBridge.setInboxQueue !== "function") {
        crmBridge.setInboxQueue = (q: string) => {
          window.__CRM_BRIDGE__?.switchSheet?.("inbox");
          setActiveQueue(q || "all");
        };
      }
    }

    return () => {
      window.removeEventListener("softugc:queue-change", onQueueEvent);
      window.removeEventListener("softugc:set-queue", onQueueEvent);
      window.removeEventListener("crm:queue-select", onQueueEvent);
      window.removeEventListener("crm:queue-change", onQueueEvent);
      window.removeEventListener("softugc:toggle-notifications", onToggleNotif);
      window.removeEventListener("softugc:open-cmd-palette", onOpenCmd);
    };
  }, [setActiveQueue]);

  // Global keyboard shortcuts (⌘K works anywhere; J/K/E/?/ work inside Inbox)
  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        setCmdOpen((v) => !v);
        return;
      }

      if (ev.key === "Escape") {
        if (cmdOpen) {
          setCmdOpen(false);
          return;
        }
        if (notifOpen) {
          setNotifOpen(false);
          return;
        }
        if (dealPopupOpen) {
          setDealPopupOpen(false);
          return;
        }
      }

      // Only handle Inbox triage shortcuts when Inbox sheet is visible
      const wsMain = document.getElementById("workspace-main");
      const viewMode = wsMain?.dataset.viewMode || "sheet";
      const activeSheet = wsMain?.dataset.activeSheet || "inbox";
      if (viewMode === "sheet" && activeSheet !== "inbox") return;

      if (isEditableTarget(ev.target)) return;

      const list = store.visibleDialogs;
      const curIdx = list.findIndex((d) => Number(d.id) === Number(store.selectedDialog?.id));

      if (ev.key === "j" || ev.key === "J" || (ev.altKey && ev.key === "ArrowDown")) {
        if (!list.length) return;
        ev.preventDefault();
        const nextIdx = curIdx < 0 ? 0 : Math.min(list.length - 1, curIdx + 1);
        store.selectDialog(list[nextIdx], { markRead: true });
        return;
      }

      if (ev.key === "k" || ev.key === "K" || (ev.altKey && ev.key === "ArrowUp")) {
        if (!list.length) return;
        ev.preventDefault();
        const prevIdx = curIdx <= 0 ? 0 : curIdx - 1;
        store.selectDialog(list[prevIdx], { markRead: true });
        return;
      }

      if (ev.key === "e" || ev.key === "E") {
        if (!list.length) return;
        ev.preventDefault();
        const start = curIdx >= 0 ? curIdx + 1 : 0;
        for (let offset = 0; offset < list.length; offset += 1) {
          const idx = (start + offset) % list.length;
          const cand = list[idx];
          const lead = matchLeadForDialog(cand, store.leads);
          if (isDialogWaitingOurAnswer(cand, lead)) {
            store.selectDialog(cand, { markRead: true });
            break;
          }
        }
        return;
      }

      if (ev.key === "/") {
        ev.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
        return;
      }

      if (ev.key === "?") {
        const pop = document.getElementById("inbox-shortcuts-popover") as HTMLElement & {
          togglePopover?: () => void;
        };
        if (pop?.togglePopover) {
          ev.preventDefault();
          pop.togglePopover();
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [cmdOpen, dealPopupOpen, notifOpen, store]);

  const handleOpenFullProfile = () => {
    const leadId = store.selectedLead?.id ?? store.selectedDialog?.lead_id ?? null;
    const dialogId = store.selectedDialog?.id ?? null;
    if (leadId == null && dialogId == null) return;
    window.__CRM_BRIDGE__?.openClientProfile?.(leadId, dialogId);
  };

  const handleRunVideoMacro = async () => {
    const leadId = store.selectedLead?.id ?? store.selectedDialog?.lead_id;
    if (!leadId) {
      window.__CRM_BRIDGE__?.showToast?.("Сначала выберите диалог с лидом", "error");
      return;
    }
    try {
      if (store.handleRunVideoMacro) {
        await store.handleRunVideoMacro(leadId);
      } else {
        await apiFetch(`/api/leads/${leadId}/video-macro`, { method: "POST" });
        await window.__INBOX_V2_BRIDGE__?.refresh?.();
      }
      window.__CRM_BRIDGE__?.showToast?.("Статус «Видосы отпр.» + Snooze 24ч активированы", "ok");
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось выполнить макрос видосов",
        "error",
      );
    }
  };

  const handleEnrichLead = async (leadId: number) => {
    if (store.handleEnrichLead) {
      await store.handleEnrichLead(leadId);
    } else {
      await apiFetch(`/api/leads/${leadId}/enrich`, { method: "POST" });
      await window.__INBOX_V2_BRIDGE__?.refresh?.();
    }
  };

  const handleChatStateAction = async (
    dialog: DialogItem,
    action: "read" | "unread" | "pin" | "mute" | "archive",
  ) => {
    const dlgId = Number(dialog.id);
    const extDlg = dialog as DialogItem & { is_pinned_chat?: boolean; archived?: boolean };
    try {
      if (action === "read") {
        await markDialogReadApi(dlgId);
        await window.__INBOX_V2_BRIDGE__?.refresh?.();
      } else if (action === "unread") {
        if (Number(store.selectedDialog?.id) === dlgId) {
          await store.handleMarkUnread();
        } else {
          await markDialogUnreadApi(dlgId);
          await window.__INBOX_V2_BRIDGE__?.refresh?.();
        }
      } else {
        const patch: Record<string, unknown> =
          action === "pin"
            ? { pinned: !extDlg.is_pinned_chat }
            : action === "mute"
              ? { muted: !extDlg.muted }
              : { archived: !extDlg.archived };
        if (store.handleChatState) {
          await store.handleChatState(dlgId, patch);
        } else {
          await apiFetch(`/api/dialogs/${dlgId}/state`, { method: "PATCH", body: patch });
          await window.__INBOX_V2_BRIDGE__?.refresh?.();
        }
      }
    } catch (err) {
      window.__CRM_BRIDGE__?.showToast?.(
        err instanceof Error ? err.message : "Не удалось обновить диалог",
        "error",
      );
    }
  };

  const handleMarkAllNotifsRead = async () => {
    if (store.handleMarkAllNotifsRead) {
      await store.handleMarkAllNotifsRead();
    } else {
      setLocalNotifications((prev) =>
        prev.map((n) => ({ ...n, read_at: n.read_at || new Date().toISOString() })),
      );
      await apiFetch("/api/notifications/read", { method: "POST", body: {} }).catch(() => {});
    }
  };

  const handleSelectNotification = async (item: NotificationFeedItem) => {
    if (typeof item.id === "number") {
      if (store.handleMarkAllNotifsRead) {
        await store.handleMarkAllNotifsRead(item.id).catch(() => {});
      } else {
        setLocalNotifications((prev) =>
          prev.map((n) =>
            n.id === item.id ? { ...n, read_at: n.read_at || new Date().toISOString() } : n,
          ),
        );
        await apiFetch("/api/notifications/read", {
          method: "POST",
          body: { notification_id: item.id },
        }).catch(() => {});
      }
    }
    setNotifOpen(false);
    window.__CRM_BRIDGE__?.switchSheet?.("inbox");
    if (item.dialog_id != null) {
      await window.__INBOX_V2_BRIDGE__?.selectDialogById?.(Number(item.dialog_id));
    } else if (item.lead_id != null) {
      await window.__INBOX_V2_BRIDGE__?.openLeadDialog?.(Number(item.lead_id));
    }
  };

  // Extra props passed dynamically so ThreadPane works across both origin/main and merged fe-messenger
  const threadExtraProps: Record<string, unknown> = {
    allDialogs: store.allDialogs ?? store.visibleDialogs,
    internalNotes,
    mediaSnippets,
    presenceUsers: store.presenceUsers,
    hasMoreMessages: store.hasMoreMessages,
    loadingOlderMessages: store.loadingOlderMessages,
    onLoadOlderMessages: store.handleLoadOlderMessages,
    onReactMessage: store.handleReactMessage,
    onForwardMessage: store.handleForwardMessage,
    onDeleteMessage: store.handleDeleteMessage,
    onPinMessage: store.handlePinMessage,
    onTranscribeMessage: store.handleTranscribeMessage,
    onAddInternalNote: store.handleAddInternalNote,
    onRunVideoMacro: store.handleRunVideoMacro ?? handleRunVideoMacro,
    onChatState: store.handleChatState,
    onSendMediaMultipart: store.handleSendMediaMultipart,
    onSendScheduledText:
      store.handleSendScheduledText ??
      (store.handleSendText
        ? (text: string, scheduleDate: string) =>
            store.handleSendText(text, { schedule_date: scheduleDate })
        : undefined),
    onSendTyping: store.handleSendTyping,
    onPatchLeadField: store.handlePatchLeadField,
  };

  const mergedSnippets = useMemo(() => {
    const base = Array.isArray(store.snippets) ? store.snippets : [];
    const seen = new Set(base.map((s) => s.shortcut));
    const extras = mediaSnippets.filter((s) => !seen.has(s.shortcut));
    return [...base, ...extras];
  }, [mediaSnippets, store.snippets]);

  return (
    <Theme theme={RESOLVED_THEME} mode={themeMode}>
      <div
        className={`inbox-v2-shell${clientPanelOpen ? " has-client-panel" : ""}`}
        data-mobile-pane={mobilePane}
      >
        <DialogListPane
          accounts={store.accounts}
          connectedAccounts={store.connectedAccounts}
          leads={store.leads}
          stages={store.stages}
          dialogs={store.visibleDialogs}
          selectedDialogId={store.selectedDialog?.id ?? null}
          inboxMode={store.inboxMode}
          searchMode={store.searchMode}
          sessionFilter={store.sessionFilter}
          activeChips={store.activeChips}
          activeQueue={activeQueue}
          query={store.query}
          telegramSubmittedQuery={store.telegramSubmittedQuery}
          inboxViewState={store.inboxViewState}
          inboxError={store.inboxError}
          counts={store.counts}
          syncing={store.syncing}
          searchInputRef={searchInputRef}
          hasDraftForDialog={store.hasDraftForDialog}
          onSelectDialog={(d) => {
            store.selectDialog(d, { markRead: true });
            setMobilePane("thread");
          }}
          onQueryChange={store.handleQueryChange}
          onSearchSubmit={() => store.handleSearchSubmit()}
          onSearchModeChange={store.handleSearchModeChange}
          onSessionChange={store.handleSessionChange}
          onInboxModeChange={store.handleInboxModeChange}
          onToggleChip={store.handleToggleChip}
          onSyncNow={store.handleSyncNow}
          onQueueChange={setActiveQueue}
          onOpenCmdPalette={() => setCmdOpen(true)}
          onChatStateAction={handleChatStateAction}
        />

        <ThreadPane
          accounts={store.accounts}
          leads={store.leads}
          stages={store.stages}
          snippets={mergedSnippets}
          selectedDialog={store.selectedDialog}
          selectedLead={store.selectedLead}
          messages={store.selectedMessages}
          threadViewState={store.threadViewState}
          threadError={store.threadError}
          replyToMessage={store.replyToMessage}
          editingMessage={store.editingMessage}
          switchingAccount={store.switchingAccount}
          isClientPanelOpen={clientPanelOpen}
          onSetReplyTo={store.setReplyToMessage}
          onSetEditing={store.setEditingMessage}
          onDraftSaved={() => store.setDraftRevision((r) => r + 1)}
          onSendText={store.handleSendText}
          onSendMedia={store.handleSendMedia}
          onMarkUnread={store.handleMarkUnread}
          onMoveStage={store.handleMoveStage}
          onSwitchAccount={store.handleSwitchAccount}
          onOpenFullProfile={handleOpenFullProfile}
          onOpenDealPopup={() => {
            setClientPanelOpen(true);
            setDealPopupOpen(true);
          }}
          onToggleClientPanel={() => {
            setDealPopupOpen(false);
            setClientPanelOpen((v) => !v);
          }}
          onMobileBack={() => setMobilePane("list")}
          onDeleteSnippet={store.handleDeleteSnippet}
          externalSnippetRequest={externalSnippetRequest}
          {...threadExtraProps}
        />

        <ClientContextPanel
          isOpen={clientPanelOpen}
          isPopupMode={dealPopupOpen}
          accounts={store.accounts}
          selectedDialog={store.selectedDialog}
          selectedLead={store.selectedLead}
          selectedProfile={store.selectedProfile}
          stages={store.stages}
          snippets={store.snippets}
          messages={store.selectedMessages}
          internalNotes={internalNotes}
          onClose={() => {
            if (dealPopupOpen) {
              setDealPopupOpen(false);
            } else {
              setClientPanelOpen(false);
            }
          }}
          onOpenFullProfile={handleOpenFullProfile}
          onCreateLead={store.handleCreateLeadFromDialog}
          onMarkUnqualified={() => store.handleMoveStage("unqualified")}
          onPatchLeadField={store.handlePatchLeadField}
          onAddNote={store.handleAddNote}
          onCreateSnippet={store.handleCreateSnippet}
          onApplySnippetText={(text, shortcut) => {
            setExternalSnippetRequest({ text, shortcut, seq: Date.now() });
          }}
          onEnrichLead={handleEnrichLead}
          onOpenCalendar={() => window.__CRM_BRIDGE__?.switchSheet?.("calendar")}
        />
      </div>

      <CommandPalette
        isOpen={cmdOpen}
        themeMode={themeMode}
        dialogs={store.visibleDialogs}
        leads={store.leads}
        stages={store.stages}
        hasSelectedLead={Boolean(store.selectedLead?.id ?? store.selectedDialog?.lead_id)}
        onClose={() => setCmdOpen(false)}
        onSelectDialog={(d) => {
          store.selectDialog(d, { markRead: true });
          setMobilePane("thread");
        }}
        onSelectQueue={setActiveQueue}
        onToggleTheme={toggleThemeMode}
        onToggleDossier={() => setClientPanelOpen((v) => !v)}
        onRunVideoMacro={handleRunVideoMacro}
        onSwitchSheet={(sheet) => window.__CRM_BRIDGE__?.switchSheet?.(sheet)}
      />

      <NotificationsPopover
        isOpen={notifOpen}
        notifications={notifications}
        tgDigestEnabled={tgDigestEnabled}
        onToggleTgDigest={(enabled) => {
          setTgDigestEnabled(enabled);
          window.__CRM_BRIDGE__?.showToast?.(
            enabled ? "TG-бот алерты включены" : "TG-бот алерты на паузе",
            "ok",
          );
        }}
        onClose={() => setNotifOpen(false)}
        onMarkAllRead={handleMarkAllNotifsRead}
        onSelectNotification={handleSelectNotification}
      />
    </Theme>
  );
}
