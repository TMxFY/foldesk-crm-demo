import { useEffect, useRef } from "react";
import { Bell, CheckCheck, X } from "lucide-react";

export interface NotificationFeedItem {
  id: number | string;
  user_target?: string;
  kind?: string;
  dialog_id?: number | null;
  lead_id?: number | null;
  title: string;
  body?: string | null;
  read_at?: string | null;
  tg_sent_at?: string | null;
  created_at?: string | null;
}

interface NotificationsPopoverProps {
  isOpen: boolean;
  notifications: NotificationFeedItem[];
  tgDigestEnabled: boolean;
  onToggleTgDigest: (enabled: boolean) => void;
  onClose: () => void;
  onMarkAllRead: () => void;
  onSelectNotification: (item: NotificationFeedItem) => void;
}

function formatNotifTime(raw?: string | null): string {
  if (!raw) return "";
  const normalized = String(raw).trim().replace(" ", "T");
  const ms = Date.parse(normalized);
  if (Number.isNaN(ms)) return String(raw);
  const diffMin = Math.max(0, Math.round((Date.now() - ms) / 60000));
  if (diffMin < 1) return "сейчас";
  if (diffMin < 60) return `${diffMin} мин`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr} ч`;
  return new Date(ms).toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
}

export function NotificationsPopover({
  isOpen,
  notifications,
  tgDigestEnabled,
  onToggleTgDigest,
  onClose,
  onMarkAllRead,
  onSelectNotification,
}: NotificationsPopoverProps) {
  const popRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    const onPointerDown = (ev: MouseEvent) => {
      const target = ev.target as HTMLElement | null;
      if (!target) return;
      if (popRef.current?.contains(target)) return;
      if (target.closest("[data-rail-notif-trigger]") || target.closest("#rail-notif-btn")) return;
      onClose();
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [isOpen, onClose]);

  if (!isOpen) return null;

  const unreadCount = notifications.filter((n) => !n.read_at).length;

  return (
    <div
      ref={popRef}
      id="inbox-notifications-popover"
      className="floating-popover notif-popover open"
      role="dialog"
      aria-label="Уведомления CRM"
      style={{
        position: "fixed",
        left: "66px",
        bottom: "64px",
        zIndex: 210,
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "2px 4px",
          gap: "8px",
        }}
      >
        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: "6px",
            fontSize: "13px",
            fontWeight: 600,
            color: "var(--text-primary, #F5F6FA)",
          }}
        >
          <Bell size={14} aria-hidden="true" />
          Уведомления ({unreadCount})
        </span>
        <div style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}>
          <button
            type="button"
            className="ghost-btn"
            style={{ color: "var(--accent, #1E7CF5)" }}
            onClick={onMarkAllRead}
          >
            <CheckCheck size={13} aria-hidden="true" />
            Прочитать все
          </button>
          <button
            type="button"
            className="ghost-btn"
            aria-label="Закрыть уведомления"
            onClick={onClose}
            style={{ padding: "0 5px" }}
          >
            <X size={13} aria-hidden="true" />
          </button>
        </div>
      </div>

      <label
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "8px 10px",
          borderRadius: "9px",
          background: "var(--bg-surface, rgba(255, 255, 255, 0.045))",
          fontSize: "12px",
          cursor: "pointer",
          color: "var(--text-primary, #F5F6FA)",
        }}
      >
        <span>Дублировать срочные в TG-бот</span>
        <input
          type="checkbox"
          checked={tgDigestEnabled}
          onChange={(ev) => onToggleTgDigest(ev.target.checked)}
          style={{ accentColor: "var(--accent, #1E7CF5)" }}
        />
      </label>

      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "6px",
          maxHeight: "290px",
          overflowY: "auto",
        }}
      >
        {notifications.length === 0 ? (
          <div
            style={{
              padding: "20px 10px",
              textAlign: "center",
              fontSize: "12.5px",
              color: "var(--text-muted, #6C727F)",
            }}
          >
            Новых уведомлений нет
          </div>
        ) : (
          notifications.map((n) => {
            const isUnread = !n.read_at;
            return (
              <button
                key={n.id}
                type="button"
                className={`notif-item${isUnread ? " unread" : ""}`}
                onClick={() => onSelectNotification(n)}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    gap: "8px",
                    fontSize: "12.5px",
                    fontWeight: 600,
                    width: "100%",
                  }}
                >
                  <span style={{ textAlign: "left" }}>{n.title}</span>
                  <span
                    style={{
                      fontSize: "11px",
                      color: "var(--text-muted, #6C727F)",
                      fontWeight: 400,
                      fontFamily: "var(--font-mono, monospace)",
                      flexShrink: 0,
                    }}
                  >
                    {formatNotifTime(n.created_at)}
                  </span>
                </div>
                {n.body ? (
                  <div
                    style={{
                      fontSize: "12px",
                      color: "var(--text-secondary, #9A9FAA)",
                      textAlign: "left",
                    }}
                  >
                    {n.body}
                  </div>
                ) : null}
              </button>
            );
          })
        )}
      </div>
    </div>
  );
}
