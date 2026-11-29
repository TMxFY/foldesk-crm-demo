import { useEffect } from "react";
import { ChevronLeft, ChevronRight, Download, X } from "lucide-react";

export interface LightboxPhoto {
  src: string;
  caption?: string;
}

export interface PhotoLightboxProps {
  open: boolean;
  photos: LightboxPhoto[];
  index: number;
  onChangeIndex: (nextIndex: number) => void;
  onClose: () => void;
}

export function PhotoLightbox({
  open,
  photos,
  index,
  onChangeIndex,
  onClose,
}: PhotoLightboxProps) {
  const count = photos.length;
  const safeIdx = count > 0 ? ((index % count) + count) % count : 0;
  const current = photos[safeIdx] || null;

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        onClose();
      } else if (ev.key === "ArrowLeft" && count > 1) {
        ev.preventDefault();
        onChangeIndex((safeIdx - 1 + count) % count);
      } else if (ev.key === "ArrowRight" && count > 1) {
        ev.preventDefault();
        onChangeIndex((safeIdx + 1) % count);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [count, onChangeIndex, onClose, open, safeIdx]);

  if (!open || !current) return null;

  return (
    <div
      className="lightbox-backdrop open"
      id="lightboxModal"
      role="dialog"
      aria-label="Просмотр фотографии"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="lightbox-topbar">
        <span className="lightbox-counter" id="lbCounter">
          {`${safeIdx + 1} / ${count}`}
        </span>
        <span className="lightbox-caption" id="lbCaption">
          {current.caption || ""}
        </span>
        <div className="lightbox-top-actions">
          <a
            href={current.src}
            target="_blank"
            rel="noreferrer noopener"
            download
            className="lightbox-action-btn"
            title="Открыть / скачать оригинал"
            aria-label="Скачать фото"
          >
            <Download size={16} aria-hidden="true" />
          </a>
          <button
            type="button"
            id="lbCloseBtn"
            className="lightbox-action-btn"
            aria-label="Закрыть просмотр"
            onClick={onClose}
          >
            <X size={16} aria-hidden="true" />
          </button>
        </div>
      </div>

      <div className="lightbox-stage">
        {count > 1 ? (
          <button
            type="button"
            id="lbPrevBtn"
            className="lb-nav-btn lb-prev"
            aria-label="Предыдущее фото"
            onClick={() => onChangeIndex((safeIdx - 1 + count) % count)}
          >
            <ChevronLeft size={18} aria-hidden="true" />
          </button>
        ) : null}

        <img
          id="lbImg"
          className="lightbox-img"
          src={current.src}
          alt={current.caption || "Фото из переписки"}
        />

        {count > 1 ? (
          <button
            type="button"
            id="lbNextBtn"
            className="lb-nav-btn lb-next"
            aria-label="Следующее фото"
            onClick={() => onChangeIndex((safeIdx + 1) % count)}
          >
            <ChevronRight size={18} aria-hidden="true" />
          </button>
        ) : null}
      </div>
    </div>
  );
}
