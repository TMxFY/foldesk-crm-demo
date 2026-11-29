import { useEffect, useMemo, useRef, useState } from "react";

export const TG_QUICK_REACTIONS = ["👍", "🔥", "❤️", "😂", "😮", "🎉"];

export const TG_ALL_REACTIONS = [
  "👍", "🔥", "❤️", "😂", "😮", "😢", "🙏",
  "🎉", "⚡", "👏", "🤔", "💯", "🫡", "🤝",
  "🚀", "👀", "💎", "😍", "🤯", "🤩", "🫶",
  "✅", "💅", "🎬", "📹", "✨", "🧠", "💬",
];

interface EmojiEntry {
  emoji: string;
  keywords: string;
}

interface EmojiCategory {
  id: string;
  label: string;
  items: EmojiEntry[];
}

export const TG_EMOJI_CATALOG: EmojiCategory[] = [
  {
    id: "freq",
    label: "Частые",
    items: [
      { emoji: "👍", keywords: "лайк ок класс палец thumbs up" },
      { emoji: "🔥", keywords: "огонь топ fire hot" },
      { emoji: "❤️", keywords: "сердце любовь heart love" },
      { emoji: "😂", keywords: "смех хаха lol laugh" },
      { emoji: "😮", keywords: "вау ого wow" },
      { emoji: "🎉", keywords: "праздник салют ура party" },
      { emoji: "⚡", keywords: "молния быстро макрос zap" },
      { emoji: "👀", keywords: "глаза смотрю look eyes" },
      { emoji: "🙏", keywords: "спасибо пожалуйста pray thanks" },
      { emoji: "👏", keywords: "браво хлопаю clap" },
      { emoji: "🤝", keywords: "сделка рукопожатие deal shake" },
      { emoji: "🚀", keywords: "ракета запуск старт rocket" },
      { emoji: "💯", keywords: "сто процентов точно 100" },
      { emoji: "✅", keywords: "готово галочка ок check done" },
      { emoji: "🎬", keywords: "видео клип ролик сценарий film" },
      { emoji: "📹", keywords: "камера видео кружок video" },
      { emoji: "✨", keywords: "искра магия чисто sparkle" },
      { emoji: "💬", keywords: "чат сообщение текст comment" },
      { emoji: "😊", keywords: "улыбка рад smile" },
      { emoji: "😎", keywords: "крутой очки cool" },
      { emoji: "🙌", keywords: "ура руки вверх" },
      { emoji: "🫡", keywords: "честь есть понял salute" },
      { emoji: "🫶", keywords: "сердечко руки забота" },
      { emoji: "💎", keywords: "алмаз премиум whale diamond" },
    ],
  },
  {
    id: "faces",
    label: "Эмоции",
    items: [
      { emoji: "😀", keywords: "улыбка радость smile" },
      { emoji: "😄", keywords: "смех весело happy" },
      { emoji: "😁", keywords: "довольный grin" },
      { emoji: "😅", keywords: "неловко пот sweat" },
      { emoji: "😂", keywords: "смех слезы lol" },
      { emoji: "🤣", keywords: "катаюсь смех rofl" },
      { emoji: "😊", keywords: "милый улыбка blush" },
      { emoji: "😉", keywords: "подмигнул wink" },
      { emoji: "😍", keywords: "влюблен сердце love" },
      { emoji: "🤩", keywords: "звезды восторг star" },
      { emoji: "😘", keywords: "поцелуй kiss" },
      { emoji: "🤔", keywords: "думаю вопрос think" },
      { emoji: "🤨", keywords: "сомнение бровь" },
      { emoji: "😐", keywords: "покерфейс neutral" },
      { emoji: "😏", keywords: "ухмылка smirk" },
      { emoji: "😮", keywords: "удивление wow" },
      { emoji: "🤯", keywords: "взрыв мозга mind blown" },
      { emoji: "🥳", keywords: "праздник торт party" },
      { emoji: "😎", keywords: "крутой cool" },
      { emoji: "🥹", keywords: "тронут слезы" },
      { emoji: "😢", keywords: "грусть слеза sad" },
      { emoji: "😭", keywords: "плач cry" },
      { emoji: "🤝", keywords: "рукопожатие deal" },
      { emoji: "🙏", keywords: "пожалуйста спасибо" },
    ],
  },
  {
    id: "gestures",
    label: "Жесты",
    items: [
      { emoji: "👍", keywords: "лайк класс да thumbs up" },
      { emoji: "👎", keywords: "дизлайк нет thumbs down" },
      { emoji: "👌", keywords: "ок идеально ok" },
      { emoji: "✌️", keywords: "победа мир peace" },
      { emoji: "🤞", keywords: "удача пальцы luck" },
      { emoji: "🤟", keywords: "любовь рок" },
      { emoji: "🤘", keywords: "рок метал" },
      { emoji: "🤙", keywords: "позвони шака call" },
      { emoji: "👏", keywords: "аплодисменты clap" },
      { emoji: "🙌", keywords: "супер ура" },
      { emoji: "👐", keywords: "руки" },
      { emoji: "🤲", keywords: "ладони" },
      { emoji: "🤝", keywords: "договорились сделка" },
      { emoji: "🙏", keywords: "спасибо молюсь" },
      { emoji: "💪", keywords: "сила мощь strong" },
      { emoji: "🫵", keywords: "ты указатель" },
      { emoji: "👆", keywords: "вверх" },
      { emoji: "👇", keywords: "вниз" },
      { emoji: "👉", keywords: "вправо туда" },
      { emoji: "👈", keywords: "влево сюда" },
      { emoji: "🫶", keywords: "сердце руки" },
      { emoji: "✊", keywords: "кулак" },
      { emoji: "👊", keywords: "бро кулак" },
      { emoji: "✋", keywords: "привет стоп" },
    ],
  },
  {
    id: "ugc",
    label: "Работа и UGC",
    items: [
      { emoji: "🎬", keywords: "видео дубль хлопушка ugc" },
      { emoji: "📹", keywords: "видео камера кружок" },
      { emoji: "📸", keywords: "фото снимок камера" },
      { emoji: "🎙️", keywords: "микрофон голос озвучка" },
      { emoji: "🎧", keywords: "наушники звук аудио" },
      { emoji: "🎥", keywords: "съемка кино камера" },
      { emoji: "📱", keywords: "телефон смартфон рилс" },
      { emoji: "💻", keywords: "ноутбук работа сайт" },
      { emoji: "📈", keywords: "рост метрики охват график" },
      { emoji: "📊", keywords: "статистика аналитика отчет" },
      { emoji: "💰", keywords: "деньги бюджет чек" },
      { emoji: "💎", keywords: "кит премиум ценность" },
      { emoji: "🔥", keywords: "хит огонь тренд" },
      { emoji: "⚡", keywords: "быстро тест пилот" },
      { emoji: "🚀", keywords: "запуск масштаб рост" },
      { emoji: "🎯", keywords: "цель таргет точность" },
      { emoji: "🏆", keywords: "победа кейс топ" },
      { emoji: "📋", keywords: "бриф список тз" },
      { emoji: "📌", keywords: "закрепить пин важно" },
      { emoji: "🗓️", keywords: "календарь слот дата" },
      { emoji: "⏰", keywords: "дедлайн время напоминание" },
      { emoji: "✅", keywords: "согласовано ок готово" },
      { emoji: "✉️", keywords: "письмо аутрич сообщение" },
      { emoji: "🔔", keywords: "уведомление пинг алерт" },
    ],
  },
  {
    id: "symbols",
    label: "Символы",
    items: [
      { emoji: "❤️", keywords: "красное сердце" },
      { emoji: "🧡", keywords: "оранжевое сердце" },
      { emoji: "💛", keywords: "желтое сердце" },
      { emoji: "💚", keywords: "зеленое сердце" },
      { emoji: "💙", keywords: "синее сердце" },
      { emoji: "🖤", keywords: "черное сердце" },
      { emoji: "🤍", keywords: "белое сердце" },
      { emoji: "✨", keywords: "звездочки магия" },
      { emoji: "⭐", keywords: "звезда рейтинг" },
      { emoji: "🌟", keywords: "сияние звезда" },
      { emoji: "💫", keywords: "комета" },
      { emoji: "💯", keywords: "сто процентов" },
      { emoji: "💥", keywords: "взрыв бум" },
      { emoji: "❗", keywords: "важно внимание" },
      { emoji: "❓", keywords: "вопрос" },
      { emoji: "➕", keywords: "плюс добавить" },
      { emoji: "➖", keywords: "минус" },
      { emoji: "➡️", keywords: "стрелка вправо" },
      { emoji: "↗️", keywords: "ссылка рост" },
      { emoji: "🔄", keywords: "обновить цикл" },
      { emoji: "🔒", keywords: "замок приватно" },
      { emoji: "🔓", keywords: "открыто" },
      { emoji: "🏷️", keywords: "тег метка цена" },
      { emoji: "🟣", keywords: "круг фиолетовый" },
    ],
  },
];

export interface EmojiPickerProps {
  open: boolean;
  mode: "composer" | "reaction";
  anchorRect: { left: number; top: number; right: number; bottom: number } | null;
  onSelect: (emoji: string) => void;
  onClose: () => void;
}

export function EmojiPicker({
  open,
  mode,
  anchorRect,
  onSelect,
  onClose,
}: EmojiPickerProps) {
  const [activeTab, setActiveTab] = useState<string>("freq");
  const [search, setSearch] = useState<string>("");
  const popRef = useRef<HTMLDivElement | null>(null);
  const searchRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setSearch("");
    if (mode === "composer") {
      window.setTimeout(() => searchRef.current?.focus(), 20);
    }
  }, [mode, open]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (ev: MouseEvent) => {
      const target = ev.target as HTMLElement | null;
      if (popRef.current && target && !popRef.current.contains(target)) {
        if (target.closest("#emojiBtn") || target.closest("[data-more-react]") || target.closest("[data-ctx-more]")) {
          return;
        }
        onClose();
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        onClose();
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [onClose, open]);

  const filteredComposerEmojis = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) {
      const cat = TG_EMOJI_CATALOG.find((c) => c.id === activeTab) || TG_EMOJI_CATALOG[0];
      return cat.items.map((item) => item.emoji);
    }
    const seen = new Set<string>();
    const out: string[] = [];
    for (const cat of TG_EMOJI_CATALOG) {
      for (const item of cat.items) {
        if (
          !seen.has(item.emoji) &&
          (item.keywords.includes(q) || item.emoji.includes(q) || cat.label.toLowerCase().includes(q))
        ) {
          seen.add(item.emoji);
          out.push(item.emoji);
        }
      }
    }
    return out;
  }, [activeTab, search]);

  if (!open || !anchorRect) return null;

  const popWidth = 320;
  const popHeight = mode === "reaction" ? 210 : 300;
  const left = Math.max(10, Math.min(window.innerWidth - popWidth - 10, anchorRect.right - popWidth));
  const topCandidate = anchorRect.top - popHeight - 8;
  const top =
    topCandidate >= 10
      ? topCandidate
      : Math.min(window.innerHeight - popHeight - 10, anchorRect.bottom + 8);

  return (
    <div
      ref={popRef}
      className="floating-popover open emoji-picker-pop"
      style={{ left: `${left}px`, top: `${Math.max(10, top)}px` }}
      role="dialog"
      aria-label={mode === "reaction" ? "Выбор реакции Telegram" : "Выбор эмодзи"}
      onClick={(ev) => ev.stopPropagation()}
    >
      {mode === "reaction" ? (
        <>
          <div className="emoji-picker-head-label">Реакции Telegram</div>
          <div className="emoji-grid" style={{ maxHeight: "176px" }}>
            {TG_ALL_REACTIONS.map((em) => (
              <button
                key={em}
                type="button"
                className="emoji-cell"
                title={em}
                onClick={() => {
                  onSelect(em);
                  onClose();
                }}
              >
                <span className="tg-emoji">{em}</span>
              </button>
            ))}
          </div>
        </>
      ) : (
        <>
          <input
            ref={searchRef}
            type="text"
            className="emoji-search-inp"
            placeholder="Поиск эмодзи (огонь, сделка, видео)..."
            value={search}
            onChange={(ev) => setSearch(ev.target.value)}
          />
          <div className="emoji-cat-tabs" role="tablist" aria-label="Категории эмодзи">
            {TG_EMOJI_CATALOG.map((cat) => (
              <button
                key={cat.id}
                type="button"
                role="tab"
                aria-selected={cat.id === activeTab && !search.trim() ? "true" : "false"}
                className={`emoji-cat-tab${cat.id === activeTab && !search.trim() ? " active" : ""}`}
                onClick={() => {
                  setActiveTab(cat.id);
                  setSearch("");
                }}
              >
                {cat.label}
              </button>
            ))}
          </div>
          <div className="emoji-grid">
            {filteredComposerEmojis.length > 0 ? (
              filteredComposerEmojis.map((em) => (
                <button
                  key={em}
                  type="button"
                  className="emoji-cell"
                  title={em}
                  onClick={() => onSelect(em)}
                >
                  <span className="tg-emoji">{em}</span>
                </button>
              ))
            ) : (
              <div className="emoji-empty-hint">Ничего не найдено</div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
