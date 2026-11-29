import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import type { DialogItem, LeadItem, StageItem } from "../types";
import { matchLeadForDialog } from "../utils/format";

interface CommandAction {
  id: string;
  label: string;
  tag: string;
  keywords?: string;
  run: () => void;
}

interface CommandPaletteProps {
  isOpen: boolean;
  themeMode: "dark" | "light";
  dialogs: DialogItem[];
  leads: LeadItem[];
  stages: StageItem[];
  hasSelectedLead: boolean;
  onClose: () => void;
  onSelectDialog: (d: DialogItem) => void;
  onSelectQueue: (queue: string) => void;
  onToggleTheme: () => void;
  onToggleDossier: () => void;
  onRunVideoMacro: () => void;
  onSwitchSheet: (sheet: string) => void;
}

export function CommandPalette({
  isOpen,
  themeMode,
  dialogs,
  leads,
  stages,
  hasSelectedLead,
  onClose,
  onSelectDialog,
  onSelectQueue,
  onToggleTheme,
  onToggleDossier,
  onRunVideoMacro,
  onSwitchSheet,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [focusIdx, setFocusIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    setQuery("");
    setFocusIdx(0);
    const timer = window.setTimeout(() => {
      inputRef.current?.focus();
    }, 15);
    return () => window.clearTimeout(timer);
  }, [isOpen]);

  const actions = useMemo<CommandAction[]>(() => {
    const base: CommandAction[] = [];
    if (hasSelectedLead) {
      base.push({
        id: "macro-videos",
        label: "Макрос: Отправить пакет видосов + статус + Snooze 24ч",
        tag: "Макрос",
        keywords: "видосы макрос snooze videos",
        run: onRunVideoMacro,
      });
    }
    base.push(
      {
        id: "queue-all",
        label: "Очередь: Все диалоги",
        tag: "Очередь",
        keywords: "все очередь inbox",
        run: () => {
          onSwitchSheet("inbox");
          onSelectQueue("all");
        },
      },
      {
        id: "queue-waiting-videos",
        label: "Очередь: Ждут видосы",
        tag: "Очередь",
        keywords: "видосы ждут queue",
        run: () => {
          onSwitchSheet("inbox");
          onSelectQueue("waiting_videos");
        },
      },
      {
        id: "queue-silent-24h",
        label: "Очередь: Тишина >24ч после видосов",
        tag: "Очередь",
        keywords: "тишина 24ч дожим",
        run: () => {
          onSwitchSheet("inbox");
          onSelectQueue("videos_silent_24h");
        },
      },
      {
        id: "queue-whales",
        label: "Очередь: Whales $5k+",
        tag: "Очередь",
        keywords: "киты whales бюджет 5000",
        run: () => {
          onSwitchSheet("inbox");
          onSelectQueue("whales");
        },
      },
      {
        id: "nav-calendar",
        label: "Открыть Календарь и Фокус на сегодня",
        tag: "Раздел",
        keywords: "календарь созвоны фокус",
        run: () => onSwitchSheet("calendar"),
      },
      {
        id: "nav-leads",
        label: "Открыть Воронку сделок (Лиды)",
        tag: "Раздел",
        keywords: "воронка лиды канбан",
        run: () => onSwitchSheet("leads"),
      },
      {
        id: "nav-outreach",
        label: "Открыть Рассылки SoftUGC",
        tag: "Раздел",
        keywords: "рассылки кампании",
        run: () => onSwitchSheet("outreach"),
      },
      {
        id: "nav-analytics",
        label: "Открыть Статистику и конверсии",
        tag: "Раздел",
        keywords: "статистика аналитика",
        run: () => onSwitchSheet("analytics"),
      },
      {
        id: "view-theme",
        label: `Переключить тему (${themeMode === "dark" ? "Светлая" : "Тёмная"})`,
        tag: "Вид",
        keywords: "тема dark light светлая темная",
        run: onToggleTheme,
      },
      {
        id: "view-dossier",
        label: "Свернуть / открыть правое Досье",
        tag: "Вид",
        keywords: "досье панель справа",
        run: onToggleDossier,
      },
    );

    const dialogActions: CommandAction[] = dialogs.slice(0, 40).map((d) => {
      const lead = matchLeadForDialog(d, leads);
      const name = d.name || d.title || lead?.name || d.username || `Диалог #${d.id}`;
      const company = lead?.company || d.lead_company || d.company || "";
      const stageKey = lead?.status || d.lead_status || "";
      const stageLabel = stages.find((s) => s.key === stageKey)?.label || "Чат";
      const handle = d.username ? `@${d.username.replace(/^@+/, "")}` : "";
      return {
        id: `dlg-${d.id}`,
        label: company ? `${name} · ${company}` : name,
        tag: stageLabel,
        keywords: `${name} ${company} ${handle} ${d.last_message_preview || ""}`,
        run: () => {
          onSwitchSheet("inbox");
          onSelectDialog(d);
        },
      };
    });

    return [...base, ...dialogActions];
  }, [
    dialogs,
    hasSelectedLead,
    leads,
    onRunVideoMacro,
    onSelectDialog,
    onSelectQueue,
    onSwitchSheet,
    onToggleDossier,
    onToggleTheme,
    stages,
    themeMode,
  ]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return actions.slice(0, 14);
    return actions
      .filter(
        (a) =>
          a.label.toLowerCase().includes(q) ||
          a.tag.toLowerCase().includes(q) ||
          (a.keywords || "").toLowerCase().includes(q),
      )
      .slice(0, 16);
  }, [actions, query]);

  useEffect(() => {
    if (focusIdx >= filtered.length) {
      setFocusIdx(Math.max(0, filtered.length - 1));
    }
  }, [filtered.length, focusIdx]);

  if (!isOpen) return null;

  return (
    <div
      id="inbox-cmd-palette-modal"
      className="modal-backdrop open"
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="cmd-palette" role="dialog" aria-label="Командная палитра">
        <div className="cmd-input-row">
          <Search size={16} style={{ color: "var(--accent, #1E7CF5)", flexShrink: 0 }} aria-hidden="true" />
          <input
            ref={inputRef}
            id="inbox-cmd-input"
            type="text"
            placeholder="Перейти к лиду, очереди, макросу или действию..."
            value={query}
            onChange={(ev) => {
              setQuery(ev.target.value);
              setFocusIdx(0);
            }}
            onKeyDown={(ev) => {
              if (ev.key === "Escape") {
                ev.preventDefault();
                onClose();
              } else if (ev.key === "ArrowDown") {
                ev.preventDefault();
                setFocusIdx((idx) => (filtered.length ? Math.min(filtered.length - 1, idx + 1) : 0));
              } else if (ev.key === "ArrowUp") {
                ev.preventDefault();
                setFocusIdx((idx) => Math.max(0, idx - 1));
              } else if (ev.key === "Enter" && filtered[focusIdx]) {
                ev.preventDefault();
                const target = filtered[focusIdx];
                onClose();
                target.run();
              }
            }}
          />
          <button type="button" className="kbd-chip" onClick={onClose}>
            ESC
          </button>
        </div>

        <div className="cmd-list" role="listbox" aria-label="Команды">
          {filtered.length === 0 ? (
            <div
              style={{
                padding: "20px 12px",
                textAlign: "center",
                fontSize: "13px",
                color: "var(--text-muted, #6C727F)",
              }}
            >
              Ничего не найдено
            </div>
          ) : (
            filtered.map((item, idx) => (
              <button
                key={item.id}
                type="button"
                role="option"
                aria-selected={idx === focusIdx}
                className={`cmd-row${idx === focusIdx ? " focused" : ""}`}
                onMouseEnter={() => setFocusIdx(idx)}
                onClick={() => {
                  onClose();
                  item.run();
                }}
              >
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {item.label}
                </span>
                <span className="tag-pill">{item.tag}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
