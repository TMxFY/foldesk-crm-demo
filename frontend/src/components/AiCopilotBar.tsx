import { useEffect, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { ApiError, fetchAiReplyDraft } from "../api";
import type { AiDraftMode } from "../types";

export interface AiCopilotBarProps {
  dialogId: number | null;
  disabled?: boolean;
  onInsertDraft: (
    draftText: string,
    meta?: { mode: AiDraftMode; intent?: string | null; warnings?: string[] },
  ) => void;
  onToast?: (msg: string, kind?: "ok" | "error") => void;
}

const COPILOT_BUTTONS: ReadonlyArray<{
  mode: AiDraftMode;
  icon: string;
  label: string;
  title: string;
}> = [
  {
    mode: "draft",
    icon: "✨",
    label: "Draft",
    title: "Собрать контекстный черновик ответа (только в поле ввода, без отправки)",
  },
  {
    mode: "the_go",
    icon: "📅",
    label: "The Go",
    title: "Перевод на короткий созвон 15 мин без нуждаемости",
  },
  {
    mode: "price_deflect",
    icon: "💰",
    label: "Цена",
    title: "Ответ на вопрос про цену без слива прайса до созвона",
  },
  {
    mode: "calm_bump",
    icon: "👋",
    label: "Бамп",
    title: "Спокойный Anti-Needy бамп / takeaway для молчащего лида",
  },
];

export function AiCopilotBar({
  dialogId,
  disabled = false,
  onInsertDraft,
  onToast,
}: AiCopilotBarProps) {
  const [loadingMode, setLoadingMode] = useState<AiDraftMode | null>(null);
  const [lastMode, setLastMode] = useState<AiDraftMode | null>(null);
  const [statusHint, setStatusHint] = useState<string>("");
  const reqSeqRef = useRef(0);

  useEffect(() => {
    reqSeqRef.current += 1;
    setLoadingMode(null);
    setLastMode(null);
    setStatusHint("");
  }, [dialogId]);

  const handleGenerate = async (mode: AiDraftMode) => {
    if (!dialogId || disabled || loadingMode !== null) return;
    const seq = ++reqSeqRef.current;
    setLoadingMode(mode);
    setStatusHint("");
    try {
      const res = await fetchAiReplyDraft(dialogId, mode);
      if (seq !== reqSeqRef.current) return;
      const text = String(res?.draft ?? res?.text ?? "").trim();
      if (!text) {
        setStatusHint("Пустой черновик");
        onToast?.("AI Co-Pilot вернул пустой черновик", "error");
        return;
      }
      setLastMode(mode);
      onInsertDraft(text, {
        mode,
        intent: res?.intent ?? null,
        warnings: Array.isArray(res?.warnings) ? res.warnings : undefined,
      });
      if (Array.isArray(res?.warnings) && res.warnings.length > 0) {
        setStatusHint(res.warnings[0]);
      }
    } catch (err) {
      if (seq !== reqSeqRef.current) return;
      const msg =
        err instanceof ApiError && (err.status === 404 || err.status === 501)
          ? "AI Co-Pilot пока не подключён на сервере"
          : err instanceof Error
            ? err.message
            : "Не удалось собрать черновик";
      setStatusHint(msg);
      onToast?.(msg, "error");
    } finally {
      if (seq === reqSeqRef.current) {
        setLoadingMode(null);
      }
    }
  };

  if (!dialogId) return null;

  return (
    <div
      id="ai-copilot-bar"
      className="ai-copilot-bar"
      role="toolbar"
      aria-label="AI Co-Pilot черновики ответа"
    >
      <span className="ai-copilot-eyebrow">Co-Pilot</span>
      <div className="ai-copilot-actions">
        {COPILOT_BUTTONS.map((btn) => {
          const isBusy = loadingMode === btn.mode;
          const isLast = lastMode === btn.mode && loadingMode === null;
          return (
            <button
              key={btn.mode}
              type="button"
              className={`ai-copilot-btn${isBusy ? " is-loading" : ""}${isLast ? " is-used" : ""}`}
              data-copilot-mode={btn.mode}
              title={btn.title}
              disabled={disabled || loadingMode !== null}
              aria-busy={isBusy ? "true" : "false"}
              onClick={() => void handleGenerate(btn.mode)}
            >
              {isBusy ? (
                <Loader2 size={11} className="v7-spin" aria-hidden="true" />
              ) : (
                <span className="ai-copilot-ico" aria-hidden="true">
                  {btn.icon}
                </span>
              )}
              <span>{btn.label}</span>
            </button>
          );
        })}
      </div>
      {statusHint ? (
        <span className="ai-copilot-hint" title={statusHint}>
          {statusHint}
        </span>
      ) : null}
    </div>
  );
}
