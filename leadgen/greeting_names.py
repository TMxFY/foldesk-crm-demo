"""Deterministic greeting name resolution and validation for SoftUGC outreach."""
from __future__ import annotations

import re
import unicodedata
from typing import Final

__all__ = [
    "LATIN_TO_CYRILLIC_FIRST_NAMES",
    "_looks_like_non_person_token",
    "resolve_greeting_first_name",
    "has_natural_greeting",
    "has_all_caps_greeting_name",
    "has_latin_name_in_ru_greeting",
    "has_non_person_greeting_name",
    "validate_greeting",
]

# Deliberately excludes ambiguous/brand/handle tokens such as:
# katrin, shaplin, klgr, crmedia, thermophoto.
LATIN_TO_CYRILLIC_FIRST_NAMES: dict[str, str] = {
    "aida": "Аида",
    "albert": "Альберт",
    "aleksandr": "Александр",
    "aleksandra": "Александра",
    "aleksei": "Алексей",
    "aleksey": "Алексей",
    "alena": "Алёна",
    "alex": "Алекс",
    "alexander": "Александр",
    "alexandr": "Александр",
    "alexandra": "Александра",
    "alexey": "Алексей",
    "alina": "Алина",
    "alisa": "Алиса",
    "alisher": "Алишер",
    "alla": "Алла",
    "alyona": "Алёна",
    "anastasia": "Анастасия",
    "anastasiia": "Анастасия",
    "anastasiya": "Анастасия",
    "anatoliy": "Анатолий",
    "anatoly": "Анатолий",
    "andrei": "Андрей",
    "andrey": "Андрей",
    "anna": "Анна",
    "anton": "Антон",
    "anya": "Аня",
    "arina": "Арина",
    "arkadiy": "Аркадий",
    "arkady": "Аркадий",
    "arman": "Арман",
    "arseniy": "Арсений",
    "arseny": "Арсений",
    "artem": "Артём",
    "arthur": "Артур",
    "artur": "Артур",
    "artyom": "Артём",
    "azamat": "Азамат",
    "azat": "Азат",
    "bogdan": "Богдан",
    "boris": "Борис",
    "christina": "Кристина",
    "damir": "Дамир",
    "daniil": "Даниил",
    "danil": "Данил",
    "danila": "Данила",
    "daria": "Дарья",
    "darya": "Дарья",
    "dasha": "Даша",
    "david": "Давид",
    "demid": "Демид",
    "denis": "Денис",
    "diana": "Диана",
    "dima": "Дима",
    "dmitrii": "Дмитрий",
    "dmitriy": "Дмитрий",
    "dmitry": "Дмитрий",
    "edgar": "Эдгар",
    "eduard": "Эдуард",
    "efim": "Ефим",
    "egor": "Егор",
    "ekaterina": "Екатерина",
    "eldar": "Эльдар",
    "elena": "Елена",
    "elisei": "Елисей",
    "elizaveta": "Елизавета",
    "emil": "Эмиль",
    "erik": "Эрик",
    "eugene": "Евгений",
    "eva": "Ева",
    "evgenia": "Евгения",
    "evgenii": "Евгений",
    "evgeniy": "Евгений",
    "evgeniya": "Евгения",
    "evgeny": "Евгений",
    "farhad": "Фархад",
    "farid": "Фарид",
    "fedir": "Фёдор",
    "fedor": "Фёдор",
    "felix": "Феликс",
    "filipp": "Филипп",
    "fyodor": "Фёдор",
    "galina": "Галина",
    "gennadii": "Геннадий",
    "gennadiy": "Геннадий",
    "gennady": "Геннадий",
    "georgii": "Георгий",
    "georgiy": "Георгий",
    "georgy": "Георгий",
    "german": "Герман",
    "gleb": "Глеб",
    "gordey": "Гордей",
    "grigorii": "Григорий",
    "grigoriy": "Григорий",
    "grigory": "Григорий",
    "igor": "Игорь",
    "ilya": "Илья",
    "inga": "Инга",
    "inna": "Инна",
    "ira": "Ира",
    "irina": "Ирина",
    "iskander": "Искандер",
    "ivan": "Иван",
    "julia": "Юлия",
    "kamil": "Камиль",
    "kamila": "Камила",
    "karen": "Карен",
    "karina": "Карина",
    "katerina": "Екатерина",
    "katya": "Катя",
    "kira": "Кира",
    "kirill": "Кирилл",
    "kolya": "Коля",
    "konstantin": "Константин",
    "kostya": "Костя",
    "kristina": "Кристина",
    "ksenia": "Ксения",
    "kseniya": "Ксения",
    "larisa": "Лариса",
    "leonid": "Леонид",
    "lera": "Лера",
    "lev": "Лев",
    "lidia": "Лидия",
    "lidiya": "Лидия",
    "liza": "Лиза",
    "ludmila": "Людмила",
    "lyubov": "Любовь",
    "lyudmila": "Людмила",
    "madi": "Мади",
    "madina": "Мадина",
    "maksim": "Максим",
    "marat": "Марат",
    "margarita": "Маргарита",
    "maria": "Мария",
    "mariia": "Мария",
    "marina": "Марина",
    "mariya": "Мария",
    "mark": "Марк",
    "masha": "Маша",
    "matvei": "Матвей",
    "matvey": "Матвей",
    "max": "Макс",
    "maxim": "Максим",
    "maya": "Майя",
    "mikhail": "Михаил",
    "milana": "Милана",
    "miron": "Мирон",
    "misha": "Миша",
    "nadezhda": "Надежда",
    "nastya": "Настя",
    "natalia": "Наталья",
    "natalya": "Наталья",
    "nazar": "Назар",
    "nazir": "Назир",
    "nikita": "Никита",
    "nikolai": "Николай",
    "nikolay": "Николай",
    "nina": "Нина",
    "nurlan": "Нурлан",
    "oksana": "Оксана",
    "oleg": "Олег",
    "olga": "Ольга",
    "olya": "Оля",
    "oskar": "Оскар",
    "ostap": "Остап",
    "pasha": "Паша",
    "pavel": "Павел",
    "petr": "Пётр",
    "philip": "Филипп",
    "platon": "Платон",
    "polina": "Полина",
    "prokhor": "Прохор",
    "pyotr": "Пётр",
    "rami": "Рами",
    "regina": "Регина",
    "renata": "Рената",
    "rinat": "Ринат",
    "rita": "Рита",
    "robert": "Роберт",
    "rodion": "Родион",
    "roman": "Роман",
    "rostislav": "Ростислав",
    "ruslan": "Руслан",
    "rustam": "Рустам",
    "samir": "Самир",
    "sasha": "Саша",
    "saveliy": "Савелий",
    "semen": "Семён",
    "semyon": "Семён",
    "senya": "Сеня",
    "serg": "Сергей",
    "sergei": "Сергей",
    "sergey": "Сергей",
    "slava": "Слава",
    "snezhana": "Снежана",
    "sofia": "София",
    "sofiya": "София",
    "sophia": "София",
    "stanislav": "Станислав",
    "stas": "Стас",
    "stepan": "Степан",
    "sveta": "Света",
    "svetlana": "Светлана",
    "sviatoslav": "Святослав",
    "svyatoslav": "Святослав",
    "tamara": "Тамара",
    "tanya": "Таня",
    "taras": "Тарас",
    "tatiana": "Татьяна",
    "tatyana": "Татьяна",
    "tema": "Тёма",
    "temik": "Тёма",
    "tikhon": "Тихон",
    "tim": "Тим",
    "timofei": "Тимофей",
    "timofey": "Тимофей",
    "timur": "Тимур",
    "tolya": "Толя",
    "ulyana": "Ульяна",
    "vadim": "Вадим",
    "valentin": "Валентин",
    "valentina": "Валентина",
    "valera": "Валера",
    "valeria": "Валерия",
    "valerii": "Валерий",
    "valeriy": "Валерий",
    "valeriya": "Валерия",
    "valery": "Валерий",
    "varvara": "Варвара",
    "vasilii": "Василий",
    "vasilisa": "Василиса",
    "vasiliy": "Василий",
    "vasily": "Василий",
    "vera": "Вера",
    "veronica": "Вероника",
    "veronika": "Вероника",
    "viacheslav": "Вячеслав",
    "viacheslaw": "Вячеслав",
    "victor": "Виктор",
    "victoria": "Виктория",
    "vika": "Вика",
    "viktor": "Виктор",
    "viktoria": "Виктория",
    "viktoriya": "Виктория",
    "vitalii": "Виталий",
    "vitaliy": "Виталий",
    "vitaly": "Виталий",
    "vlad": "Влад",
    "vladimir": "Владимир",
    "vladislav": "Владислав",
    "vova": "Вова",
    "vsevolod": "Всеволод",
    "vyacheslav": "Вячеслав",
    "yan": "Ян",
    "yana": "Яна",
    "yaroslav": "Ярослав",
    "yegor": "Егор",
    "yelena": "Елена",
    "yulia": "Юлия",
    "yuliya": "Юлия",
    "yuri": "Юрий",
    "yurii": "Юрий",
    "yury": "Юрий",
    "zakhar": "Захар",
    "zhanna": "Жанна",
    "zhenya": "Женя",
    "zlata": "Злата",
    "zoya": "Зоя",
}

_TWO_LETTER_PERSON_NAMES: Final[frozenset[str]] = frozenset(
    {
        "vu", "qi", "bo", "yu", "ed", "al", "jo", "ty", "cy", "li",
        "ян", "яо", "ли",
    }
)

_ALLOWED_GENERIC_GREETINGS: Final[frozenset[str]] = frozenset(
    {"there", "team", "folks", "friends"}
)

_HONORIFIC_TOKENS: Final[frozenset[str]] = frozenset(
    {"mr", "mrs", "ms", "dr", "prof"}
)

_NON_PERSON_TOKENS: Final[frozenset[str]] = frozenset(
    {
        # Explicit handles, tickers, brands, roles, nicknames, mash
        "aaq", "bbb", "qqq", "xxx", "zzz", "aaa", "eee", "iii", "ooo", "uuu",
        "yyy", "www", "asd", "qwe", "zxc", "qwerty", "asdf", "zxcv",
        "btc", "eth", "sol", "bit", "nft", "ai", "ml", "crm", "seo", "smm",
        "pr", "hr", "ceo", "cmo", "cto", "coo", "cfo", "cro", "cpo", "cio",
        "bd", "bdm", "pm", "qa", "ui", "ux", "it", "kol", "ofm", "tg", "wa",
        "ws", "xyz", "io", "dao", "dex", "founder", "cofounder", "owner",
        "admin", "administrator", "support", "bot", "bots", "team", "official",
        "club", "group", "chat", "channel", "news", "crmedia", "thermophoto",
        "klgr", "skywalker", "wenaltseason", "salesmaker", "garnetgra-gra",
        "agency", "media", "studio", "labs", "lab", "dev", "tech", "digital",
        "capital", "ventures", "fund", "crypto", "defi", "web3", "saas", "ecom",
        "ecommerce", "marketing", "growth", "analytics", "cloud", "network",
        "protocol", "finance", "fintech", "pay", "payment", "payments", "trade",
        "trading", "global", "holdings", "tools", "app", "apps", "soft",
        "software", "softugc", "data", "auto", "plug", "shop", "store",
        "market", "marketplace", "advisory", "anon", "anonymous", "bank",
        "blog", "brand", "broker", "chain", "chief", "clinic", "coin",
        "company", "community", "consulting", "contact", "corp", "default",
        "demo", "director", "dr", "example", "exchange", "friend", "friends",
        "folks", "game", "games", "gaming", "ghost", "gmbh", "guest", "head",
        "hello", "help", "hey", "hi", "hub", "inc", "info", "infra",
        "investor", "lead", "llc", "ltd", "management", "manager", "mr", "mrs",
        "ms", "na", "nan", "nil", "none", "null", "partner", "partners",
        "partnership", "placeholder", "platform", "play", "prod", "product",
        "prof", "project", "reklama", "sales", "sample", "service", "services",
        "solo", "solutions", "sports", "stub", "systems", "test", "testing",
        "the", "there", "token", "undefined", "unknown", "user", "username",
        "vip", "void", "vp", "wallet", "foo", "bar", "baz", "spam", "fake",
        "bitcoin", "ethereum", "solana", "telegram", "whatsapp", "instagram",
        "youtube", "tiktok", "discord", "twitter", "linkedin", "facebook",
        "google", "apple", "amazon", "openai", "chatgpt",
        # Russian non-person labels
        "агентство", "админ", "администратор", "академия", "бизнес", "блог",
        "бот", "бренд", "вакансия", "видео", "владелец", "группа", "директор",
        "здравствуйте", "ищем", "канал", "клиент", "клиника", "коллега",
        "команда", "контент", "курс", "лид", "магазин", "маркетинг",
        "менеджер", "нет", "новости", "нужен", "нужна", "нужны", "онлайн",
        "основатель", "отдел", "партнер", "партнёр", "поддержка",
        "подработка", "пользователь", "привет", "приветствую", "продюсер",
        "проект", "работа", "редакция", "реклама", "рилс", "руководитель",
        "сервис", "сообщество", "студия", "тест", "требуется", "уважаемая",
        "уважаемый", "чат", "школа",
    }
)

_COMPOUND_BRAND_SUFFIXES: Final[tuple[str, ...]] = (
    "media",
    "agency",
    "studio",
    "labs",
    "photo",
    "bots",
    "bot",
    "shop",
    "store",
    "trade",
    "pay",
    "coin",
    "swap",
    "dex",
    "tech",
    "soft",
    "apps",
    "corp",
    "inc",
    "llc",
    "wallet",
    "chain",
    "club",
    "group",
    "news",
    "market",
    "capital",
    "ventures",
    "digital",
    "network",
    "protocol",
    "finance",
    "cloud",
)

# Used ONLY after skipping a leading non-person tag/brand/segment (e.g. "BIT | Anastasia", "KLGR Yan").
_KNOWN_HUMAN_FIRST_NAMES: Final[frozenset[str]] = frozenset(LATIN_TO_CYRILLIC_FIRST_NAMES) | frozenset(
    {
        "adam", "alan", "alice", "amber", "amy", "andrew", "andy", "angela",
        "anine", "anthony", "ashley", "austin", "ben", "benjamin", "beth",
        "bill", "billy", "bob", "brad", "brandon", "brian", "bruce", "carl",
        "carol", "caroline", "catherine", "charles", "charlie", "charlotte",
        "chloe", "chris", "christian", "christopher", "claire", "craig", "dan",
        "daniel", "dave", "david", "dean", "derek", "donna", "doug", "dylan",
        "ed", "edward", "ehsani", "elizabeth", "ellen", "emily", "emma",
        "eric", "ethan", "evan", "fiona", "frank", "fred", "gabriel", "gary",
        "george", "grace", "graham", "grant", "greg", "hannah", "harold",
        "harry", "helen", "henry", "hoc", "holly", "ian", "isaac", "isabella",
        "jack", "jacob", "jake", "james", "jamie", "jane", "jason", "jay",
        "jeff", "jennifer", "jenny", "jeremy", "jessica", "jill", "jim",
        "jimmy", "jo", "joan", "joe", "joel", "john", "jon", "jonathan",
        "jordan", "jose", "joseph", "josh", "joshua", "joy", "juan", "judy",
        "julian", "julie", "justin", "kate", "katherine", "katie", "katrin",
        "keith", "kelly", "ken", "kenneth", "kevin", "kim", "kyle", "larry",
        "laura", "lauren", "lee", "leo", "liam", "lily", "linda", "lisa",
        "logan", "louis", "lucas", "lucy", "luke", "lynn", "madison", "marc",
        "marcus", "margaret", "marie", "mario", "martin", "mary", "mason",
        "matt", "matthew", "megan", "melanie", "melissa", "mia", "michael",
        "michelle", "mike", "morgan", "nancy", "nathan", "neil", "nicholas",
        "nick", "nicole", "noah", "nora", "noufal", "oliver", "olivia", "oscar",
        "owen", "pat", "patricia", "patrick", "paul", "paula", "peter", "phil",
        "rachel", "ray", "raymond", "rebecca", "richard", "rick", "rob",
        "robin", "roger", "ron", "rose", "ross", "roy", "russell", "ryan",
        "sam", "samantha", "samuel", "sandra", "sara", "sarah", "scott",
        "sean", "sebastian", "sharon", "simon", "sophie", "stephanie",
        "stephen", "steve", "steven", "stuart", "sue", "susan", "taylor",
        "ted", "teresa", "thomas", "tina", "todd", "tom", "tony", "tracy",
        "travis", "trevor", "tyler", "uri", "val", "vanessa", "vincent", "vu",
        "walter", "wayne", "wendy", "will", "william", "zayd", "zoe",
    }
)

_VOWELS: Final[frozenset[str]] = frozenset("aeiouyøæœаеёиоуыэюя")
_MAC_NAME_RE = re.compile(r"^(?:Mc|Mac)[A-Z][a-z]+$")
_SEGMENT_SPLIT_RE = re.compile(r"[|/•·—–]+")
_TRIPLE_REPEAT_RE = re.compile(r"(.)\1\1")
_URL_OR_HANDLE_MARKERS_RE = re.compile(r"(?:^@|://|t\.me/|www\.)", re.IGNORECASE)
_OUTER_PUNCT_RE = re.compile(r"^[^\w]+|[^\w]+$", re.UNICODE)

_RU_GREETING_KEYWORDS = (
    r"(?:привет|приветствую|здравствуй(?:те)?|"
    r"добрый[ \t]+(?:день|вечер)|доброе[ \t]+утро)"
)
_EN_NATURAL_GREETING_RE = re.compile(r"^(?:hey|hi|hello)\b(?!-)", re.IGNORECASE)
_RU_NATURAL_GREETING_RE = re.compile(
    rf"^(?:{_RU_GREETING_KEYWORDS}\b|"
    rf"[A-Za-z\u00C0-\u024FА-Яа-яЁё][A-Za-z\u00C0-\u024FА-Яа-яЁё0-9._'-]{{0,28}},?[ \t]+{_RU_GREETING_KEYWORDS}\b)",
    re.IGNORECASE,
)
_RU_LATIN_START_RE = re.compile(r"^[A-Za-z\u00C0-\u024F]")
_RU_LATIN_AFTER_GREETING_RE = re.compile(
    rf"^{_RU_GREETING_KEYWORDS}[, \t]+[A-Za-z\u00C0-\u024F]{{2,}}\b",
    re.IGNORECASE,
)

# Greeting-name extractors operate on first_line only with horizontal whitespace [ \t].
_NAME_BEFORE_GREETING_RE = re.compile(
    rf"^(?P<name>[^\s,!:;?]+)[ \t]*,?[ \t]+(?P<greet>{_RU_GREETING_KEYWORDS}|hey|hi|hello)\b",
    re.IGNORECASE,
)
_EN_AFTER_GREETING_NO_COMMA_RE = re.compile(
    r"^(?:hey|hi|hello)[ \t]+(?P<name>[^\s,!:;.?]+)",
    re.IGNORECASE,
)
_EN_AFTER_GREETING_WITH_COMMA_RE = re.compile(
    r"^(?:hey|hi|hello)[ \t]*,[ \t]+(?P<name>[^\s,!:;?]+)(?=[ \t]*(?:[,!]|\.[ \t]*$)|$)",
    re.IGNORECASE,
)
_RU_AFTER_GREETING_NAME_RE = re.compile(
    rf"^{_RU_GREETING_KEYWORDS}(?:[ \t]*,[ \t]+(?P<name_c>[^\s,!:;?]+)(?=[ \t]*[,!.]|$)|[ \t]+(?P<name_nc>[^\s,!:;?]+)(?=[ \t]*[,!]|$))",
    re.IGNORECASE,
)


def _char_script(ch: str) -> str:
    name = unicodedata.name(ch, "")
    if name.startswith("LATIN "):
        return "latin"
    if name.startswith("CYRILLIC "):
        return "cyrillic"
    return "other"


def _strip_diacritics_lower(text: str) -> str:
    out: list[str] = []
    for ch in text:
        low = ch.lower()
        if low in ("ё", "й", "ø", "æ", "œ"):
            out.append(low)
            continue
        decomp = unicodedata.normalize("NFD", low)
        for d in decomp:
            if unicodedata.category(d) != "Mn":
                out.append(d)
    return "".join(out)


def _has_bad_casing(chunk: str) -> bool:
    if len(chunk) < 3:
        return False
    has_lower_to_upper = any(
        chunk[i - 1].islower() and chunk[i].isupper()
        for i in range(1, len(chunk))
    )
    if has_lower_to_upper and not _MAC_NAME_RE.fullmatch(chunk):
        return True
    # Catch mixed brand acronyms like CRMedia, AIStudio, FXTrade.
    if re.search(r"[A-ZА-ЯЁ\u00C0-\u00DE]{2,}[a-zа-яё\u00DF-\u00FF]", chunk):
        return True
    return False


def _looks_like_non_person_token(tok: str, *, allow_cyrillic: bool = True) -> bool:
    """Return True when tok looks like a handle, brand, role, ticker, or gibberish."""
    s = unicodedata.normalize("NFKC", str(tok or "")).strip()
    if not s:
        return True
    if len(s) > 16:
        return True
    if any(ch.isdigit() or ch.isspace() for ch in s):
        return True
    if any(ch in s for ch in ("_", "@", ".", "/", "\\", ":", ";", ",", "!", "?", "(", ")", "[", "]", "{", "}")):
        return True
    if "--" in s or "''" in s or "’’" in s:
        return True
    if s[0] in "-'’" or s[-1] in "-'’":
        return True

    scripts: set[str] = set()
    letters: list[str] = []
    for ch in s:
        if ch in "-'’":
            continue
        if not ch.isalpha():
            return True
        script = _char_script(ch)
        if script == "other":
            return True
        if script == "cyrillic" and not allow_cyrillic:
            return True
        scripts.add(script)
        letters.append(ch)

    if not letters or len(scripts) != 1:
        return True

    folded = _strip_diacritics_lower(s)
    if folded in _NON_PERSON_TOKENS:
        return True

    letter_count = len(letters)
    if letter_count <= 1:
        return True
    if letter_count == 2:
        if s.isupper():
            return True
        return folded not in _TWO_LETTER_PERSON_NAMES

    if len(folded) > 4 and any(folded.endswith(sfx) for sfx in _COMPOUND_BRAND_SUFFIXES):
        return True

    if _TRIPLE_REPEAT_RE.search(folded):
        return True

    chunks = s.split("-")
    if len(chunks) > 2:
        return True
    if len(chunks) == 2:
        c0_fold = _strip_diacritics_lower(chunks[0])
        c1_fold = _strip_diacritics_lower(chunks[1])
        if len(c0_fold) < 2 or len(c1_fold) < 2:
            return True
        if c0_fold == c1_fold or c0_fold.endswith(c1_fold) or c1_fold.endswith(c0_fold):
            return True

    for chunk in chunks:
        if _has_bad_casing(chunk):
            return True
        chunk_folded = _strip_diacritics_lower(chunk)
        if len(chunk_folded) >= 3 and not any(ch in _VOWELS for ch in chunk_folded):
            return True

    return False


def _format_person_token(tok: str) -> str:
    parts = tok.split("-")
    formatted: list[str] = []
    for part in parts:
        alpha = "".join(ch for ch in part if ch.isalpha())
        if not alpha:
            return ""
        if (len(alpha) >= 3 and alpha.isupper()) or alpha.islower():
            formatted.append(part.capitalize())
        else:
            formatted.append(part)
    return "-".join(formatted)


def _is_high_confidence_person(tok: str, *, allow_cyrillic: bool) -> bool:
    if _looks_like_non_person_token(tok, allow_cyrillic=allow_cyrillic):
        return False
    folded = _strip_diacritics_lower(tok)
    if folded in _KNOWN_HUMAN_FIRST_NAMES:
        return True
    if allow_cyrillic and all(_char_script(ch) == "cyrillic" for ch in tok if ch.isalpha()):
        return True
    return False


def _convert_candidate_for_lang(tok: str, norm_lang: str, *, skipped_prefix: bool) -> str:
    is_ru = norm_lang == "ru"
    allow_cyrillic = is_ru
    if skipped_prefix:
        if not _is_high_confidence_person(tok, allow_cyrillic=allow_cyrillic):
            return ""
    elif _looks_like_non_person_token(tok, allow_cyrillic=allow_cyrillic):
        return ""

    alpha_chars = [ch for ch in tok if ch.isalpha()]
    if not alpha_chars:
        return ""
    is_cyr = _char_script(alpha_chars[0]) == "cyrillic"

    if is_ru:
        if is_cyr:
            return _format_person_token(tok)
        return LATIN_TO_CYRILLIC_FIRST_NAMES.get(tok.casefold(), "")

    if is_cyr:
        return ""
    return _format_person_token(tok)


def _extract_segment_tokens(segment: str) -> list[str]:
    tokens: list[str] = []
    for raw in segment.split():
        if _URL_OR_HANDLE_MARKERS_RE.search(raw):
            tokens.append(raw)
            continue
        cleaned = _OUTER_PUNCT_RE.sub("", raw)
        if not cleaned:
            continue
        # Preserve trailing dot on single-letter initials like "S." / "A." so they are rejected.
        if raw.endswith(".") and len("".join(ch for ch in cleaned if ch.isalpha())) == 1:
            tokens.append(f"{cleaned}.")
        else:
            tokens.append(cleaned)
    return tokens


def resolve_greeting_first_name(raw_name: str, lang: str) -> str:
    """Resolve a clean, naturally capitalized first name for lang ('ru' or 'en'), or ''."""
    normalized = unicodedata.normalize("NFKC", str(raw_name or "")).strip()
    if not normalized:
        return ""
    norm_lang = str(lang or "").strip().lower()

    segments = [seg.strip() for seg in _SEGMENT_SPLIT_RE.split(normalized) if seg.strip()]
    if not segments:
        return ""

    for seg_idx, segment in enumerate(segments[:2]):
        tokens = _extract_segment_tokens(segment)
        if not tokens:
            continue
        for tok_idx, tok in enumerate(tokens[:3]):
            if _URL_OR_HANDLE_MARKERS_RE.search(tok):
                if tok_idx == 0 and seg_idx == 0:
                    break
                continue
            alpha_len = sum(1 for ch in tok if ch.isalpha())
            skipped = seg_idx > 0 or tok_idx > 0
            resolved = _convert_candidate_for_lang(tok, norm_lang, skipped_prefix=skipped)
            if resolved:
                return resolved
            # Never skip over a 1-letter initial like "A." or "S." onto a possible surname.
            if alpha_len <= 1 and tok_idx == 0 and seg_idx == 0:
                return ""
            # If token 0 looked like a valid human word (not a non-person tag/role)
            # and failed RU Latin->Cyrillic lookup (e.g. "Shaplin", "KATRIN"), stop cleanly.
            if not skipped and not _looks_like_non_person_token(tok, allow_cyrillic=(norm_lang == "ru")):
                return ""
    return ""


def _prepare_first_line(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lstrip().lstrip("\"'«„")
    if not s:
        return ""
    return s.split("\n", 1)[0]


def has_natural_greeting(text: str, lang: str) -> bool:
    """Return True when text opens with a natural RU or EN Telegram greeting."""
    first_line = _prepare_first_line(text)
    if not first_line:
        return False
    norm_lang = str(lang or "").strip().lower()
    if norm_lang == "ru":
        return bool(_RU_NATURAL_GREETING_RE.match(first_line))
    if norm_lang == "en":
        return bool(_EN_NATURAL_GREETING_RE.match(first_line))
    return False


def has_all_caps_greeting_name(text: str) -> bool:
    """Return True when first_line addresses the recipient in ALL CAPS."""
    first_line = _prepare_first_line(text)
    if not first_line:
        return False

    m_before = _NAME_BEFORE_GREETING_RE.match(first_line)
    if m_before:
        cand = m_before.group("name").strip(".,!?")
        letters = [ch for ch in cand if ch.isalpha()]
        if len(letters) >= 3 and all(ch.isupper() for ch in letters):
            return True

    m_en_nc = _EN_AFTER_GREETING_NO_COMMA_RE.match(first_line)
    if m_en_nc:
        cand = m_en_nc.group("name").strip(".,!?")
        letters = [ch for ch in cand if ch.isalpha()]
        if len(letters) >= 3 and all(ch.isupper() for ch in letters):
            return True

    m_en_c = _EN_AFTER_GREETING_WITH_COMMA_RE.match(first_line)
    if m_en_c:
        cand = m_en_c.group("name").strip(".,!?")
        letters = [ch for ch in cand if ch.isalpha()]
        if len(letters) >= 3 and all(ch.isupper() for ch in letters):
            return True

    m_ru = _RU_AFTER_GREETING_NAME_RE.match(first_line)
    if m_ru:
        raw_cand = m_ru.group("name_c") or m_ru.group("name_nc") or ""
        cand = raw_cand.strip(".,!?")
        letters = [ch for ch in cand if ch.isalpha()]
        if len(letters) >= 3 and all(ch.isupper() for ch in letters):
            return True

    return False


def has_latin_name_in_ru_greeting(text: str) -> bool:
    """Return True when a Russian greeting's first_line opens with or contains a Latin name."""
    first_line = _prepare_first_line(text)
    if not first_line:
        return False
    if _RU_LATIN_START_RE.match(first_line):
        return True
    if _RU_LATIN_AFTER_GREETING_RE.match(first_line):
        return True
    return False


def _extract_greeting_name_token(first_line: str, norm_lang: str) -> str:
    m_before = _NAME_BEFORE_GREETING_RE.match(first_line)
    if m_before:
        raw = m_before.group("name")
        if raw.casefold() not in {"hey", "hi", "hello", "привет", "приветствую", "здравствуй", "здравствуйте", "добрый", "доброе"}:
            return raw

    if norm_lang == "ru":
        m_ru = _RU_AFTER_GREETING_NAME_RE.match(first_line)
        if m_ru:
            return (m_ru.group("name_c") or m_ru.group("name_nc") or "").strip()
        return ""

    m_en_nc = _EN_AFTER_GREETING_NO_COMMA_RE.match(first_line)
    if m_en_nc:
        return m_en_nc.group("name").strip()

    m_en_c = _EN_AFTER_GREETING_WITH_COMMA_RE.match(first_line)
    if m_en_c:
        return m_en_c.group("name").strip()

    return ""


def has_non_person_greeting_name(text: str, lang: str) -> bool:
    """Return True when the greeting addresses a non-person token (brand, role, ticker, gibberish)."""
    first_line = _prepare_first_line(text)
    if not first_line:
        return False
    norm_lang = str(lang or "").strip().lower()
    raw_tok = _extract_greeting_name_token(first_line, norm_lang)
    if not raw_tok:
        return False
    # Separator punctuation immediately after "Hey " (e.g. "Hey — saw...") is not a greeting name.
    if all(ch in "-—–" for ch in raw_tok):
        return False
    cleaned = _OUTER_PUNCT_RE.sub("", raw_tok)
    if not cleaned:
        # Emoji/symbol-only token in the greeting name slot (e.g. "Hey 🐤,").
        return True
    if raw_tok.endswith(".") and len("".join(ch for ch in cleaned if ch.isalpha())) == 1:
        cleaned = f"{cleaned}."
    if cleaned.casefold() in _ALLOWED_GENERIC_GREETINGS:
        return False
    return _looks_like_non_person_token(cleaned, allow_cyrillic=(norm_lang == "ru"))


def validate_greeting(text: str, lang: str) -> tuple[bool, str]:
    """Validate opening greeting quality for outreach copy in deterministic order."""
    norm_lang = str(lang or "").strip().lower()
    if not has_natural_greeting(text, norm_lang):
        return (
            False,
            "missing natural opening greeting (start with 'Hey <Name>,'/'Hey,' for en or '<Name>, привет!'/'Привет!' for ru)",
        )
    if norm_lang == "ru" and has_latin_name_in_ru_greeting(text):
        return False, "latin name in Russian greeting; use Cyrillic name or omit name"
    if has_all_caps_greeting_name(text):
        return False, "ALL CAPS name in greeting; use normal capitalization"
    if has_non_person_greeting_name(text, norm_lang):
        return False, "non-person token used as greeting name"
    return True, ""
