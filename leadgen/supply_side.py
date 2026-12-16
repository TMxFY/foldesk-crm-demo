"""Clippers, freelancers, agencies, and service shops sell labour. Buyers own a product."""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from urllib.parse import urlparse

WHALE_SEGMENT = "whale"
NON_WHALE_SEGMENTS = frozenset(
    {
        "vacancy",
        "client_reels",
        "ru_expert",
        "ofm",
        "vacancy_assisted",
        "social_manual",
    }
)

HARD_PLATFORM_GAMING_CATEGORIES = frozenset(
    {
        "gaming / roblox",
        "gaming / fortnite",
        "gaming / fivem",
        "roblox",
        "fortnite",
        "fivem",
        "uefn",
    }
)

WHALE_REJECTED_CATEGORIES = frozenset(
    {
        "gaming",
        "gamedev",
        "gamefi",
        "p2e",
        "game studio",
        "gaming studio",
        "low-cpm gaming",
        "mobile games",
        "pc games",
        "геймдев",
        "игровая студия",
        "игры / геймдев",
        "solopreneur",
        "solopreneurs",
        "indie hacker",
        "indie hackers",
        "hobby / indie",
        "hobby project",
        "micro-arbitrage",
        "micro arbitrage",
        "low-margin e-com",
        "cheap e-com",
        "cheap goods",
        "dropshipping",
        "дропшиппинг",
        "мелкий арбитраж",
    }
    | HARD_PLATFORM_GAMING_CATEGORIES
)

REJECTED_BUYER_CATEGORIES = frozenset(
    {
        "агентство",
        "сервис / агентство",
        "партнёр, не ца",
        "партнер, не ца",
        "низкий приоритет",
        "инфра",
        "инфраструктура / dev",
    }
    | HARD_PLATFORM_GAMING_CATEGORIES
)

NON_BUYER_ROLES = frozenset(
    {
        "Community",
        "Creator/KOL",
        "Dev",
        "Trader",
        "Investor",
        "Other",
    }
)

PLATFORM_AGGREGATOR_HOSTS = (
    "x.com",
    "twitter.com",
    "mobile.twitter.com",
    "t.co",
    "linkedin.com",
    "instagram.com",
    "t.me",
    "telegram.me",
    "telegram.dog",
    "telegram.org",
    "telegra.ph",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "facebook.com",
    "fb.com",
    "reddit.com",
    "pinterest.com",
    "threads.net",
    "vk.com",
    "vc.ru",
    "habr.com",
    "discord.gg",
    "discord.com",
    "wa.me",
    "whatsapp.com",
    "api.whatsapp.com",
    "gmail.com",
    "bit.ly",
    "tinyurl.com",
    "beacons.ai",
    "solo.to",
    "carrd.co",
    "github.com",
    "gitlab.com",
    "lu.ma",
    "luma.com",
    "news.ycombinator.com",
    "ycombinator.com",
    "huggingface.co",
    "itunes.apple.com",
    "apps.apple.com",
    "play.google.com",
    "chromewebstore.google.com",
    "linktr.ee",
    "linktree.com",
    "notion.site",
    "notion.so",
    "calendly.com",
    "medium.com",
    "substack.com",
    "docs.google.com",
    "drive.google.com",
    "producthunt.com",
    "whop.com",
    "apps.whop.com",
    "gumroad.com",
    "skool.com",
    "patreon.com",
    "stan.store",
    "taplink.cc",
    "clck.ru",
    "cutt.ly",
    "ow.ly",
    "buff.ly",
    "rb.gy",
    "is.gd",
    "shorturl.at",
    "lnkd.in",
    "bento.me",
    "bio.site",
    "campsite.bio",
    "roblox.com",
    "apps.shopify.com",
    "store.steampowered.com",
)

PLATFORM_GARBAGE_COMPANY_NAMES = frozenset(
    {
        "lu",
        "luma",
        "news",
        "huggingface",
        "itunes",
        "apps",
        "play",
        "linktr",
        "linktree",
        "notion",
        "calendly",
        "medium",
        "substack",
        "docs",
        "drive",
        "github",
        "gitlab",
        "ycombinator",
        "telegram",
        "twitter",
        "linkedin",
        "instagram",
        "youtube",
        "discord",
        "producthunt",
        "whop",
        "gumroad",
        "skool",
        "clck",
        "taplink",
        "roblox",
        "shopify",
        "steampowered",
    }
)

# Unconditional vendor / agency / freelancer / spammer / dev-only / forum-collab signals.
# These ALWAYS win, even if the bio also says "Founder", "CEO", "hiring", or "my community".
_EXPLICIT_AGENCY_OR_FOR_HIRE_PATTERNS = (
    r"got accepted into.{0,40}content rewards|my (?:last|next) payout|"
    r"getting paid for (?:my|our) content|revenue sharing program|"
    r"original content rewards|clipster withdrawal|x pays creators|@xcreators|"
    r"\bfreelancer\b|\bfreelance\s+(?:video|editor|marketer|dev|developer|designer|writer|creator)\b|"
    r"\bvideo\s+creator\b|\bambassador\b|"
    r"\bshiller\b|\bhype\s+builder\b|\bkol\s+manager\b|"
    r"\bcommunity\s+moderator\b|\bcommunity\s+manager\b|"
    r"\bgtm\s+consultanc\w*\b|"
    r"\bfinpr\b|\bmarketacross\b|\bpr\s*&\s*growth\b|"
    r"trusted\s+by\s+top\s+web3\s+names|case\s+studies\s+show\s+how\s+great\s+pr|"
    r"\btalent\s+recruitment\b|\brecruiting\s+agenc\w*\b|"
    r"отдел\w*\s+продаж\s+(?:b2b|под\s+ключ)|"
    r"\btaboola\s+expert\b|\bshopify\s+expert\b|\becommerce\s+helper\b|"
    r"\bbot\s+hosting\b|\bmanaged\s+hosting\b|"
    r"\b(?:it|ит)[\s-]+ментор\w*\b|\bсторисмейкер\w*\b|\bтаргетолог\w*\b|"
    r"\bфулфилмент\w*\b|\bfulfillment\s+(?:center|service|warehouse)\b|"
    r"\bменеджер\w*\s+(?:вб|wb|wildberries|ozon|озон|маркетплейс\w*)\b|"
    r"myageapp\?startapp=|"
    r"\b(?:marketing|growth|pr|smm|seo|web3|kol|shilling|clipping|ugc|video|dev|development|automation|crypto|digital|creative|recruiting)\s+(?:agenc\w*|consultanc\w*)\b|"
    r"\bconsultanc\w*\s+for\s+(?:ai|web3|crypto|saas|startups|brands|blockchain|tech|b2b|ecom\w*)\b|"
    r"helping\s+(?:projects|brands|online\s+stores|stores|merchants|founders|startups|clients|businesses|companies)\s+"
    r"(?:trend|get\s+consistent|gain\s+real\s+traction|grow|scale|boost|get\s+more\s+sales)|"
    r"\bshopify\s+merchant\s+help\b|\bmerchant\s+help\s+and\s+developer\b|"
    r"разрабатываем\s+ии-агентов|создаю\s+автономных\s+ии-агентов|"
    r"сервис\s+информационной\s+безопасности|разработк\w*\s+(?:ботов|телеграм-ботов|tg-ботов|сайтов)|"
    r"seo-аудит,\s*продвижение\s+и\s+создание\s+сайтов|"
    r"\[open\]|\[(?:builder|modeler|scripter|animator)s?\s+needed\]|"
    r"looking\s+for\s+(?:a\s+|an\s+)?(?:new\s+)?(?:experienced\s+)?(?:3d\s+modeler|modeler|builder|scripter)\b|"
    r"design\s+an\s+asym\s+map|"
    r"\bi\s+clip\b|\bi['’]?m\s+a\s+clipper\b|\bi\s+am\s+a\s+clipper\b|\bwe\s+clip\b|"
    r"\$\s*\d+\s*(?:per|/)\s*(?:clip|video|gig)\b|\bper\s+gig\b|"
    r"\[for\s*hire\]|\bfor\s+hire\b|\bopen\s+to\s+work\b|"
    r"looking\s+for\s+(?:a\s+)?job|looking\s+for\s+work|ищу\s+работу|ищу\s+заказы|"
    r"партн[её]р,\s*не\s*ца|сервис\s*/\s*агентство"
)
_OSS_OR_DEVTOOL_SUPPLY_PATTERNS = (
    r"free,?\s+open[- ]source|\bopen[- ]source\s+(?:mac\s+app|app|cli|tool|library|framework|engine|sdk|слой)\b|"
    r"\bmit\s+licens\w*\b|\bapache[\s-]+2\.0\b|\bclaude\s+skills?\b|\bvibecoded\b|"
    r"\bngrok\s+alternative\b|\bcontainer\s+runtime\b|\bcodebase\s+knowledge\s+graph\b|"
    r"движок\s+графов\s+знаний(?:\s+кодовой\s+базы)?|"
    r"синхронизирует\s+ai[- ]кодинг[- ]агентов|\bкодинг[- ]агентов\b|"
    r"\baccount\s+recovery\s+apis?\b|\bethical\s+hacking\b|\bbacklink\s+indexing\b|"
    r"\btelegram\s+bot\s+setup\b|"
    r"\bjava\s+build\s+tool\b|\bold\s+css\s+hack\b"
)
_EXPLICIT_AGENCY_OR_FOR_HIRE_RE = re.compile(_EXPLICIT_AGENCY_OR_FOR_HIRE_PATTERNS, re.I)
_UNCONDITIONAL_SUPPLY_OR_AGENCY = re.compile(
    f"{_EXPLICIT_AGENCY_OR_FOR_HIRE_PATTERNS}|{_OSS_OR_DEVTOOL_SUPPLY_PATTERNS}",
    re.I,
)
_VACANCY_FOR_HIRE_SPAM_RE = re.compile(
    r"\[for\s*hire\]|\bfor\s+hire\b|\bopen\s+to\s+work\b|"
    r"looking\s+for\s+(?:a\s+)?job|looking\s+for\s+work|ищу\s+работу|ищу\s+заказы",
    re.I,
)

_UGC_CREATOR_RE = re.compile(r"\bugc\s+creator\b", re.I)
_BUYING_UGC_CREATOR_RE = re.compile(
    r"(?:"
    r"\b(?:looking\s+for|hiring|need|seeking|hire|find)\s+(?:a\s+|an\s+|some\s+)?ugc\s+creators?\b"
    r"|(?:\b(?:ищем|ищу|нужен|нужна|нужны|нужно|требуется|требуются|найти|найд[её]м|подбор|поиск|вакансия|заказ\s+на|заказать)\b"
    r"(?:\s+(?!работ\w*\b|заказ\w*\b)[а-яёa-z0-9\-]+){0,3}\s+ugc(?:\s*[-—]?\s*creators?)?)"
    r")",
    re.I,
)

# Explicit clipper-recruitment phrases override soft "portfolio" mentions only.
_BUYER = re.compile(
    r"\bwe\s+acquire\b|\bwe\s+buy\s+and\s+grow\b|\bacquisition\s+studio\b|"
    r"looking\s+for\s+clippers|hiring\s+clippers|need\s+clippers|"
    r"paying\s+clippers|pay\s+per\s+view|"
    r"my\s+students|my\s+cohort|my\s+course",
    re.I,
)
_SUPPLY = re.compile(
    r"(?<!investment\s)(?<!crypto\s)(?<!stock\s)(?<!trading\s)\bportfolio\b"
    r"(?!\s+(?:app|apps|tracker|trackers|analytics|management|manager|monitoring|tool|tools|dashboard))"
    r"|no\s+followers\s+needed",
    re.I,
)

_RAW_COHORT_RE = re.compile(
    r"^(?:yc\s*)?[swfx]\d{2}$|^yc\s+(?:winter|summer|fall|spring)\s+20\d{2}$",
    re.I,
)
_INSUFFICIENT_PRODUCT_INFO_RE = re.compile(
    r"(?:недостаточно\s+(?:информации|данных)(?:\s+о\s+продукте)?|"
    r"insufficient\s+information\s+about\s+(?:the\s+)?product|"
    r"not\s+enough\s+information\s+about\s+(?:the\s+)?product)",
    re.I,
)


def supply_reason(text: str) -> str:
    """Matched supply/agency phrase, or empty when this person may be a product buyer."""
    blob = text or ""
    early = _UNCONDITIONAL_SUPPLY_OR_AGENCY.search(blob)
    if early:
        return early.group(0)
    ugc_m = _UGC_CREATOR_RE.search(blob)
    if ugc_m and not _BUYING_UGC_CREATOR_RE.search(blob):
        return ugc_m.group(0)
    if _BUYER.search(blob):
        return ""
    match = _SUPPLY.search(blob)
    return match.group(0) if match else ""


def is_supply_side(text: str) -> bool:
    """True when the author is selling labour/agency services rather than buying traffic for own product."""
    return bool(supply_reason(text))


def is_rejected_buyer_category(category: str | None) -> bool:
    """True for non-ICP/agency/dev and hard platform-gaming (Roblox/Fortnite/FiveM/UEFN) categories."""
    cat = " ".join(str(category or "").strip().lower().split())
    if not cat:
        return False
    if cat in REJECTED_BUYER_CATEGORIES:
        return True
    return any(
        tok in cat
        for tok in (
            "сервис / агентство",
            "партнёр, не ца",
            "партнер, не ца",
            "низкий приоритет",
            "инфраструктура / dev",
            "roblox",
            "fortnite",
            "fivem",
            "uefn",
        )
    )


def is_whale_rejected_category(category: str | None) -> bool:
    """True for categories rejected under the Whale ICP gate (generic gaming, solo, cheap e-com, etc.)."""
    if is_rejected_buyer_category(category):
        return True
    cat = " ".join(str(category or "").strip().lower().split())
    if not cat or cat == "gaming / ai":
        return False
    if cat in WHALE_REJECTED_CATEGORIES:
        return True
    if any(
        tok in cat
        for tok in (
            "game studio",
            "gaming studio",
            "low-cpm",
            "mobile game",
            "pc game",
            "gamedev",
            "gamefi",
            "геймдев",
            "игровая студия",
            "solopreneur",
            "indie hacker",
            "hobby project",
            "micro-arbitrage",
            "micro arbitrage",
            "low-margin",
            "cheap e-com",
            "cheap goods",
            "dropship",
            "дропшиппинг",
            "мелкий арбитраж",
        )
    ):
        return True
    return bool(re.search(r"\bgaming\b", cat))


def is_raw_cohort_tag(value: str | None) -> bool:
    cleaned = " ".join(str(value or "").strip().split())
    return bool(cleaned and _RAW_COHORT_RE.fullmatch(cleaned))


def has_insufficient_product_info(text: str | None) -> bool:
    return bool(text and _INSUFFICIENT_PRODUCT_INFO_RE.search(str(text)))


def is_platform_or_social_url(url: str | None) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    if not host:
        return False
    return any(host == item or host.endswith("." + item) for item in PLATFORM_AGGREGATOR_HOSTS)


def _is_valid_http_or_domain_url(raw: str | None) -> bool:
    s = str(raw or "").strip()
    if not s or s.startswith("@") or " " in s:
        return False
    low = s.lower()
    if low in {"n/a", "na", "none", "null", "-", "unknown", "tbd"}:
        return False
    if re.match(r"^(?:mailto|tel|javascript|data|tg):", low):
        return False
    if "://" in s and not re.match(r"^https?://", low):
        return False
    parsed = urlparse(s if "://" in s else f"https://{s}")
    host = (parsed.hostname or "").lower().rstrip(".")
    return bool(host and "." in host and not host.startswith(".") and not host.endswith("."))


def pick_best_product_url(record: Mapping[str, Any]) -> str:
    """Choose the first real product URL over aggregator/shortener URLs across project_url/website/site/url."""
    candidates = [
        str(record.get(key) or "").strip()
        for key in ("project_url", "website", "site", "url")
    ]
    valid_urls = [u for u in candidates if _is_valid_http_or_domain_url(u)]
    for candidate in valid_urls:
        if not is_platform_or_social_url(candidate):
            return candidate
    return valid_urls[0] if valid_urls else ""


def is_invalid_product_name(name: str | None) -> bool:
    cleaned = " ".join(str(name or "").strip().split())
    if not cleaned:
        return True
    low = cleaned.lower().strip(".-_@/ ")
    if not low or len(low) < 2:
        return True
    if low in {"none", "null", "n/a", "na", "unknown", "your product", "stealth"}:
        return True
    if low in PLATFORM_GARBAGE_COMPANY_NAMES:
        return True
    if is_raw_cohort_tag(cleaned):
        return True
    if has_insufficient_product_info(cleaned):
        return True
    return False


def is_truncated_or_bad_pitch(pitch: str | None, *, min_len: int = 40) -> bool:
    cleaned = str(pitch or "").strip()
    if len(cleaned) < min_len:
        return True
    if is_raw_cohort_tag(cleaned):
        return True
    if has_insufficient_product_info(cleaned):
        return True
    return False


_HN_LAUNCH_PREFIX_RE = re.compile(r"^(?:show|ask|launch|tell)\s+hn\s*:\s*", re.I)
_LEADING_BRACKET_RE = re.compile(r"^(?:\[[^\]]*\]\s*)+")
_LEADING_NUMBER_RE = re.compile(r"^\d+[\.\)]\s*")
_URL_IN_TEXT_RE = re.compile(r"(?:https?://\S+|www\.\S+|t\.me/\S+)", re.I)
_PAREN_HANDLE_RE = re.compile(r"\s*\(@?[A-Za-z0-9_.\-]{2,64}\)\s*")
_CYRILLIC_CHAR_RE = re.compile(r"[А-Яа-яЁё]")
_CYRILLIC_BUSINESS_RE = re.compile(
    r"\b(?:студия|агентство|группа|проект|сервис|биржа|банк|канал|школа|клуб|маркет|лаб|тех|софт|плюс|про)\b",
    re.I,
)
_BRAND_WORD_RE = re.compile(
    r"\b(?:"
    r"labs?|studios?|group|capital|network|exchange|pay|wallet|chain|protocol|finance|fintech|stable|"
    r"marketing|partnership|community|media|tech|coin|token|dao|ai|io|xyz|app|apps|bot|soft|crm|"
    r"team|agency|global|ventures|digital|club|hub|game|games|gaming|sports|play|store|shop|cloud|data|"
    r"science|agents?|analytics|pulse|board|flow|orbit|radar|clip|clips|video|voice|note|notes|fit|fitness|"
    r"skin|glow|serum|health|care|quest|swap|dex|defi|trade|trading|funded|peak|astro|coach|learn|"
    r"sync|stack|grid|node|core|box|base|link|web|net|dev|code|pixel|cyber|meta|hyper|super|ultra|"
    r"smart|fast|open|free|true|real|live|next|omega|alpha|beta|infinity|shiba|piggy|whales"
    r")\b",
    re.I,
)
_COMMON_PERSON_FIRST_NAMES = frozenset(
    {
        "aaron", "adam", "aditya", "alan", "albert", "alex", "alexander", "alexey", "alice",
        "alim", "amanda", "amy", "andrea", "andrew", "andrey", "angela", "ann", "anna",
        "anne", "anthony", "anton", "artem", "arthur", "ashley", "austin", "barbara", "ben",
        "benjamin", "betty", "billy", "bob", "bobby", "brandon", "brenda", "brian", "bruce",
        "bryan", "carl", "carlos", "carol", "caroline", "catherine", "charles", "charlie",
        "chloe", "chris", "christian", "christina", "christine", "christopher", "claire",
        "cynthia", "dan", "daniel", "danny", "david", "deborah", "debra", "denis", "dennis",
        "diana", "diane", "dima", "dmitry", "donald", "donna", "dorothy", "dylan", "edward",
        "elena", "elijah", "elizabeth", "emily", "emma", "eric", "ethan", "eugene", "eva",
        "evgeny", "felix", "frank", "gabriel", "gary", "george", "gerald", "grace", "greg",
        "gregory", "hannah", "harold", "harry", "heather", "helen", "henry", "hugo", "igor",
        "ilya", "irene", "ivan", "jack", "jacob", "jake", "james", "jamie", "jan", "jane",
        "janet", "jason", "jean", "jeff", "jeffrey", "jennifer", "jeremy", "jerry", "jesse",
        "jessica", "jim", "jimmy", "joan", "joe", "john", "johnny", "jonathan", "jordan",
        "jose", "joseph", "josh", "joshua", "joyce", "juan", "judith", "judy", "julia",
        "julie", "justin", "karen", "kate", "katherine", "kathleen", "kathryn", "katya",
        "kayla", "keith", "kelly", "ken", "kenneth", "kevin", "kim", "kimberly", "kirill",
        "kyle", "larry", "laura", "lauren", "lawrence", "leah", "leo", "liam", "linda",
        "lisa", "logan", "lori", "louis", "luca", "lucas", "lucy", "luke", "madison",
        "maksim", "manish", "marco", "margaret", "maria", "marie", "marilyn", "mark",
        "martha", "martin", "mary", "mason", "mateo", "matt", "matthew", "max", "maxim",
        "megan", "melissa", "michael", "michelle", "mike", "misha", "molly", "nadav",
        "nancy", "natalia", "natalie", "nathan", "nicholas", "nick", "nicole", "nikita",
        "nina", "noah", "oleg", "olga", "olivia", "olya", "pamela", "pasha", "patricia",
        "patrick", "paul", "pavel", "peter", "philip", "purav", "rachel", "rahul", "ralph",
        "randy", "raymond", "rebecca", "richard", "rob", "robert", "roger", "roman",
        "ronald", "rose", "roy", "russell", "ruth", "ryan", "sam", "samantha", "sammy",
        "samuel", "sandra", "sara", "sarah", "sasha", "scott", "sean", "sergey", "sharon",
        "shirley", "shubham", "sid", "simon", "sofia", "sophia", "stanislav", "stephanie",
        "stephen", "steve", "steven", "susan", "teresa", "terry", "theo", "theresa",
        "thomas", "tiffany", "tim", "timmy", "timofei", "timothy", "tom", "tommy", "tyler",
        "valeria", "victor", "victoria", "vincent", "virginia", "vishal", "vlad", "vladimir",
        "walter", "wanda", "wayne", "will", "william", "willie", "yuri", "zachary", "zoe",
    }
)
_COMMON_PERSON_LAST_NAMES = frozenset(
    {
        "adams", "allen", "anderson", "baker", "bozina", "brown", "carter", "chen", "clark",
        "cohen", "collins", "cook", "cooper", "cox", "davis", "diaz", "edwards", "evans",
        "flores", "foster", "garcia", "gonzalez", "gray", "green", "gupta", "hall", "harris",
        "hernandez", "hill", "howard", "hughes", "jackson", "james", "jenkins", "johnson",
        "jones", "kelly", "kim", "king", "kumar", "lee", "lewis", "li", "liu", "lopez",
        "martin", "martinez", "miller", "mitchell", "moore", "morales", "morgan", "morris",
        "murphy", "myers", "nelson", "nguyen", "ortiz", "park", "parker", "patel", "perez",
        "perry", "peterson", "phillips", "powell", "price", "ramirez", "reed", "reyes",
        "richardson", "rivera", "roberts", "robinson", "rodriguez", "rogers", "ross",
        "russell", "sanchez", "sanders", "scott", "shah", "sharma", "singh", "smith",
        "sterling", "stewart", "stone", "taylor", "thomas", "thompson", "torres", "turner",
        "vance", "walker", "wang", "ward", "watson", "white", "williams", "wilson", "wood",
        "wright", "yang", "young", "zhang",
    }
)


_WHALE_HIGH_SCALE_REV_RE = re.compile(
    r"(?:\$\s*(?:[2-9]\d\s*k|\d{3,}\s*k|[1-9](?:\.\d+)?\s*m|[2-9]\d,\d{3}|\d{3,},\d{3})\b|"
    r"\b(?:series\s+[a-d]|arr\s*\$?\s*[1-9]\d*m|\d+\+?\s*(?:employees|team\s+members))\b)",
    re.I,
)
_WHALE_ZERO_OR_NO_REV_RE = re.compile(
    r"(?:"
    r"\b(?:no\s+revenue|without\s+revenue|zero\s+revenue|0\s+revenue|pre[- ]?revenue|"
    r"unmonetized|no\s+paying\s+(?:users|customers)|no\s+marketing\s+budget|zero\s+budget)\b"
    r"|\$\s*0(?:\.0+)?\s*(?:mrr|arr|revenue|rev|sales)\b"
    r"|без\s+выручки|нет\s+выручки|нулев\w+\s+выручк\w*|без\s+монетизации|без\s+бюджета"
    r")",
    re.I,
)
_HARD_PLATFORM_GAMING_BAN_RE = re.compile(
    r"(?:"
    r"\broblox\b|\brobux\b|\bdevforum\.roblox\b|\bbloxburg\b|\bobby\s+game\b"
    r"|\bfortnite\b|\buefn\b|\bfortnite\s+creative\b|\bmap\s+code\b"
    r"|\bfivem\b|\bcfx\.re\b|\bgta\s*(?:rp|roleplay|5|v|6)\b|\broleplay\s+server\b|\bgame\s+server\b"
    r"|\bminecraft\s+(?:server|mod|mods|plugin|plugins|smp|realm)\b"
    r"|роблокс\w*|фортнайт\w*|файвм\w*|игровой\s+сервер\w*|рп[- ]сервер\w*"
    r")",
    re.I,
)
_HARD_PLATFORM_GAMING_URL_RE = re.compile(
    r"(?:roblox\.com|devforum\.roblox\.com|fivem\.net|fivem-server\.org|cfx\.re|"
    r"fortnite\.com|epicgames\.com/fn)",
    re.I,
)
_WHALE_GENERIC_GAMING_BAN_RE = re.compile(
    r"(?:"
    r"\blow[- ]?cpm(?:\s+(?:gam\w*|studio\w*|niche\w*|traffic))?\b"
    r"|\b(?:mobile|pc|console|indie|hyper[- ]?casual|casual|free|browser|web3|p2e|play[- ]?to[- ]?earn|rpg|arcade|puzzle|shooter)\s+(?:[\w\.]+\s+){0,3}gam(?:e|es|ing)\b"
    r"|\b(?:space\s+shooter|multiplayer\s+shooter|browser\s+game|\.io\s+game)\b"
    r"|\b(?:gam(?:e|ing)|gamedev|game[- ]?dev)\s+(?:studio|studios|publisher|company|developer)s?\b"
    r"|\b(?:gamefi|play[- ]?to[- ]?earn|mmorpg|roguelike)\b"
    r"|игров\w*\s+студи\w*|геймдев\w*(?:\s+студи\w*)?"
    r"|мобильн\w*\s+игр\w*|пк[- ]игр\w*|инди[- ]игр\w*"
    r")",
    re.I,
)
_WHALE_GAMING_URL_RE = re.compile(
    r"(?:roblox\.com|devforum\.roblox\.com|fivem\.net|fivem-server\.org|cfx\.re|"
    r"store\.steampowered\.com|fortnite\.com|epicgames\.com/fn)",
    re.I,
)
_WHALE_SOLOPRENEUR_BAN_RE = re.compile(
    r"(?:"
    r"\bsolopreneurs?\b|солопрен[её]р\w*|соло[- ]?предпринимател\w*"
    r"|\b(?:hobby|weekend|pet)\s+(?:project|app|saas|tool|site|product|indie|startup)s?\b"
    r"|\bhobby\s+indie\b|\bindie\s+hobby\b|\bhobbyist\b"
    r"|хобби[- ]?проект\w*|пет[- ]?проект\w*"
    r")",
    re.I,
)
_WHALE_INDIE_UNSCALED_RE = re.compile(
    r"(?:"
    r"\bindie\s*hackers?\b|\bindie\s+(?:maker|dev|developer|builder)s?\b"
    r"|\bsolo\s+(?:founder|dev|developer|maker|builder)s?\b"
    r"|\bbuild(?:ing)?\s+in\s+public\b|#buildinpublic\b|\bside\s+projects?\b"
    r"|инди[- ]?хакер\w*|инди[- ]?разработчик\w*|соло[- ]?фаундер\w*"
    r")",
    re.I,
)
_WHALE_LOW_MARGIN_OR_ARBITRAGE_RE = re.compile(
    r"(?:"
    r"\bmicro[- ]?arbitrage\b|\btraffic\s+arbitrage\b|\bad\s+arbitrage\b"
    r"|мелк\w*\s+арбитраж\w*|арбитраж\s+трафик\w*|\bp2p\s+арбитраж\w*"
    r"|\blow[- ]?margin\s+(?:e-?com\w*|dtc|d2c|goods|products?|store|shop|brand|retail|merch|gadgets?|items?)\b"
    r"|\bcheap\s+(?:e-?com\w*|goods|products?|merch|gadgets?|dropship\w*|trinkets|accessories|items?|stuff|phone\s+cases?)\b"
    r"|\b(?:dropship|dropshipping|dropshipper|ali-?express\s+(?:store|shop|resell\w*|gadgets?)|temu\s+(?:resell\w*|store|goods))\b"
    r"|\b(?:one[- ]?product|1[- ]?product|single[- ]?product)\s+(?:store|shop|shopify|dropship\w*)\b"
    r"|\b(?:low[- ]?ltv|ltv\s*(?:under|below|<|<=)\s*\$?\s*(?:[1-4]?\d)\b|aov\s*(?:under|below|<|<=)\s*\$?\s*(?:1\d|[1-9])\b)"
    r"|\$\s*[1-9](?:\.\d{1,2})?\s+(?:gadgets?|phone\s+cases?|keychains?|stickers?|trinkets?|accessories|socks)\b"
    r"|деш[её]в\w*\s+(?:товар\w*|еком|e-?com|дропшип\w*|безделушк\w*|гаджет\w*)"
    r"|низкомаржинальн\w*|дропшиппинг\w*|товарка\s+с\s+(?:садовода|али|1688|таобао)"
    r")",
    re.I,
)

_ROW_TEXT_KEYS = (
    "name",
    "username",
    "company",
    "project",
    "bio",
    "sample",
    "text",
    "title",
    "excerpt",
    "description",
    "who_is_summary",
    "personal_channel",
    "personal_channel_text",
    "lead_niche",
    "note",
    "ad_title",
    "ad_text",
    "what_they_do",
    "their_angle",
    "our_angle",
)


def _extract_row_blob_and_category(
    text_or_row: str | Mapping[str, Any] | None,
    *,
    category: str | None = None,
) -> tuple[str, str, Mapping[str, Any] | None]:
    if isinstance(text_or_row, Mapping):
        cat = category if category is not None else str(
            text_or_row.get("category") or text_or_row.get("niche") or ""
        )
        parts = [
            val.strip()
            for key in _ROW_TEXT_KEYS
            for val in (text_or_row.get(key),)
            if isinstance(val, str) and val.strip()
        ]
        return "\n".join(parts), cat, text_or_row
    return str(text_or_row or ""), str(category or ""), None


def _hard_platform_gaming_reject_reason(
    blob: str,
    cat: str,
    row: Mapping[str, Any] | None,
) -> str:
    if row is not None:
        for url_key in ("project_url", "website", "site", "url", "source_url"):
            u_val = str(row.get(url_key) or "").strip()
            if u_val:
                um = _HARD_PLATFORM_GAMING_URL_RE.search(u_val)
                if um:
                    return f"hard_gaming_url:{um.group(0)}"
    if is_rejected_buyer_category(cat):
        return f"rejected_category:{cat}"
    hm = _HARD_PLATFORM_GAMING_BAN_RE.search(blob)
    if hm:
        return f"hard_gaming:{hm.group(0)}"
    return ""


def _b2b_or_ofm_blob_text(
    text_or_row: str | Mapping[str, Any] | None,
    *,
    company: str = "",
    category: str = "",
    text: str = "",
    niche: str = "",
    source: str = "",
) -> tuple[str, str, str, str]:
    if isinstance(text_or_row, Mapping):
        comp = company or str(text_or_row.get("company") or text_or_row.get("project") or text_or_row.get("name") or "")
        cat = category or str(text_or_row.get("category") or "")
        nch = niche or str(text_or_row.get("niche") or "")
        src = source or str(text_or_row.get("lead_source") or text_or_row.get("source") or "")
        body_parts = [
            str(text_or_row.get(k) or "").strip()
            for k in _ROW_TEXT_KEYS
            if isinstance(text_or_row.get(k), str) and str(text_or_row.get(k)).strip()
        ]
        if text:
            body_parts.append(text)
        return comp, cat or nch, src, "\n".join(p for p in (comp, cat, nch, *body_parts) if p)
    joined = "\n".join(p for p in (company, category, niche, text, str(text_or_row or "")) if p)
    return company, category or niche, source, joined


_OFM_STRICT_RE = re.compile(
    r"(?:"
    r"\bofm\b|onlyfans|fanvue|\bonly\s*fans\b|adult\s+(?:agency|creator|model)|"
    r"chatter\s+agency|ofm\s+(?:agency|manager|chatter|model)|nsfw\s+agency"
    r")",
    re.I,
)

_B2B_OR_AGENCY_STRICT_RE = re.compile(
    r"(?:"
    r"\bb2b\b|\bb2b\s+saas\b|"
    r"\benterprise\s+(?:software|saas|platform|crm|erp|security|compliance|observability|data|infra|infrastructure|cloud)\b|"
    r"\bdeveloper\s+tools?\b|\bdevtools?\b|\bdevops\b|\bci/cd\b|\bkubernetes\b|"
    r"\b(?:erp|itsm|siem|soc\s*2)\b|"
    r"\b(?:b2b\s+crm|sales\s+engagement|cold\s+email\s+(?:platform|tool|software)|outbound\s+(?:agency|tool|platform|automation))\b|"
    r"\blead\s+gen(?:eration)?\s+(?:agency|tool|platform|service|company)\b|"
    r"\b(?:marketing|smm|seo|pr|growth|creative|digital|recruiting|staffing|talent|performance|ugc|gtm|branding|full[- ]?cycle)\s+agenc(?:y|ies)\b|"
    r"\bconsulting\s+(?:firm|company|agency|practice|services?)\b|"
    r"\bsoftware\s+(?:house|consultancy|outsourcing|agency)\b|"
    r"\b(?:payroll|procurement|accounting|invoicing)\s+(?:software|platform|saas)\b|"
    r"\bfreelancer\b|\bfor\s+hire\b|"
    # Marketing / SEO / PR / GTM / Fractional CMO / Web studios / Relocation
    r"\b(?:fractional|внештатн\w*|приходящ\w*)\s+cmo\b|\bcmo\s+consult\w*\b|"
    r"\b(?:seo|smm|gtm|pr)\s+(?:consultant|specialist|expert)s?\b|"
    r"(?:частн\w+\s+)?seo[- ]?специалист\w*|seo[- ]?консультант\w*|маркетинг[- ]?консультант\w*|консультант\w*\s+по\s+маркетингу|"
    r"стратегическ\w+\s+(?:и\s+продуктов\w+\s+)?маркетинг\w*|развиваю\s+бренды(?:\s*,\s*|\s+и\s+)маркетингов\w*\s+команд\w*|"
    r"строю\s+автоворонк\w*|привожу\s+трафик(?:\s+из\s+(?:reels|рилс|tiktok|тикток|shorts|тг|telegram))?|"
    r"\bweb\s+(?:studio|dev(?:elopment)?\s+studio)\b|веб[- ]?студи\w*|сайты?\s+под\s+ключ|создани\w+\s+сайтов(?:\s+под\s+ключ)?|"
    r"лендинг\w*\s+под\s+ключ|виза\s+талантов|\btalent\s+visa\b|\bstartup\s+visa\b|"
    r"\brelocation\s+(?:agency|consultant|consultancy|services?)\b|"
    # Competitors / AI content factories / Mass TG outreach / Trend trackers / Ad slots
    r"контент[- ]?завод\w*|kontent[-_ ]?zavod(?!ai\b)\w*|\bcontent\s+factory\b|"
    r"t\.me/apergrex\b|\bai_technology_avto\b|"
    r"\bавтопостинг\w*\b|\bauto[- ]?posting\s+(?:tool|service|bot|platform|saas)\b|"
    r"\b\d+\s+вирусн\w+\s+ролик\w+\s+из\s+одного\b|"
    r"\brepurpose\s+videos?\s+into\s+(?:\d+\s+)?(?:viral\s+)?(?:clips|reels|shorts)\b|"
    r"\b(?:viral\s+)?(?:reels|tiktok|shorts)\s+trend\s+tracker\b|"
    r"массов\w*\s+(?:тг|tg|telegram)[- ]?аутрич\w*|\bmass\s+(?:tg|telegram|cold)\s+(?:outreach|dm)\b|"
    r"инвайтинг\w*\s+в\s+(?:тг|tg|telegram)|рассылк\w+\s+в\s+(?:тг|tg|telegram)\s+под\s+ключ|"
    r"@salesgeeks_bot|продаж\w+\s+реклам\w+\s+в\s+(?:тг|tg|telegram|каналах)|"
    # B2B Automation / AI employees / 1C / CRM / Highload / Dev consulting / API resellers
    r"ии[- ]?сотрудник\w*|ai[- ]?сотрудник\w*|ии[- ]?агент\w*\s+для\s+бизнеса|ai[- ]?ассистент\w*\s+для\s+бизнеса|"
    r"\bai\s+(?:support\s+)?agents?\s+for\s+(?:business|businesses|support|customer\s+support|teams|sales|enterprise)\b|"
    r"\bb2b\s+support\s+ai\b|\bteam(?:mate)?\s+copilot\b|"
    r"(?:воркшоп|курс|обучение)\s+по\s+(?:ии|ai)[- ]?автоматизаци\w*|"
    r"\bai\s+automation\s+(?:society|community|agency|course|workshop)\b|"
    r"\bn8n\b|\blow[- ]?code\s+automation\b|\bmake\.com\s+automation\b|"
    r"(?<![a-z0-9а-яё$])1[cс](?:[- ]?(?:битрикс|бухгалтер\w*|предприяти\w*|интеграц\w*|crm|erp))?(?![a-z0-9а-яё])|"
    r"\b(?:amocrm|bitrix24|битрикс24|hubspot|salesforce)\s+(?:интеграц\w*|внедрен\w*|настройк\w*|consult\w*|agenc\w*|crm)\b|"
    r"внедрени\w+\s+(?:crm|rag)|настройк\w+\s+crm|\bcrm\s+(?:for\s+(?:b2b|sales|teams)|implementation|integration)\b|"
    r"\bhighload\s+(?:systems?\s+)?architect\b|\b(?:systems?|software)\s+architect\b|"
    r"\b(?:devops|dev)\s+consult\w*\b|\b(?:it|ит)[- ]?аутсорс\w*\b|\boutsource\s+(?:dev|development|studio|team|it)\b|"
    r"\bbusiness\s+messaging\s*(?:&|and)\s*automation\b|\bwhatsapp\s+business\s+(?:api|platfor\w*)\b|api[- ]?коннектор\w*\s+для\s+(?:ai|ии)[- ]?агент\w*|"
    r"\bsocial\s+api\s+connector\b|\bapi\s+key\s+resell\w*\b|"
    r"\b(?:claude\s+code|agentic\s+engineering)\b|\brag\s+(?:pipeline|for\s+business|for\s+enterprise)\b|"
    # B2B SaaS / Merchant tools / B2B Payments / Acquiring / Chargeback / Company incorporation
    r"\bchargeback\s+(?:prevention|protection|management|recovery)\b|"
    r"\b(?:merchant|high[- ]?risk)\s+acquiring\b|эквайринг\w*|"
    r"\bcompany\s+(?:registration|incorporation|formation)\b|"
    r"регистраци\w+\s+(?:компани\w*|юр[\.\s]*лиц\w*|ооо|бизнеса)|открыти\w+\s+(?:компани\w*|юр[\.\s]*лиц\w*|ооо|счетов\s+для\s+бизнеса)|"
    r"\bb2b\s+(?:international\s+)?payments?\b|международн\w+\s+платеж\w*\s+для\s+бизнеса|при[её]м\s+платежей\s+для\s+бизнеса|"
    r"\bpayment\s+(?:gateway|processing)\s+for\s+(?:merchants|businesses|b2b)\b|"
    r"\bvideo\s+hosting\s+(?:and\s+)?streaming\s+platform\b|\bvideo\s+hosting\s+for\s+business\b|"
    r"\bad\s+platform\s+for\s+(?:ai\s+)?apps\b|\bfor\s+(?:e-?commerce|b2b|marketing|sales|growth|ops|engineering|support)\s+teams\b|"
    r"\bevent\s+ticketing\s+(?:saas|platform|software)\b|независим\w+\s+оценк\w*\s+(?:бизнеса|активов|недвижимости)|"
    # Corporate merch / B2B mentors / Business schools / VC warming / Local offline
    r"корпоративн\w+\s+(?:мерч\w*|подарк\w*|сувенир\w*)|\bcorporate\s+(?:merch|merchandise|swag|gifting)\b|"
    r"(?:наставник|ментор|трекер)\s+(?:для\s+)?(?:предпринимател\w*|бизнес\w*|фаундер\w*|управленц\w*|топ[- ]?менеджер\w*|ceo)|"
    r"курс\w*\s+для\s+(?:управленц\w*|руководител\w*|предпринимател\w*|топ[- ]?менеджер\w*)|"
    r"\bbusiness\s+(?:mentor|mentoring|school)\b|бизнес[- ]?(?:наставник\w*|ментор\w*|трекер\w*|школ\w*)|"
    r"\b(?:gtm|sales)\s+community\b|\bwarming\s+vc\b|\bvc\s+fundraising\s+(?:consult\w*|advisor\w*|agency)\b|"
    r"прачечн\w*|химчистк\w*|\blaundry\s+(?:service|delivery)\b|\bmusic\s+conference\b|концертно[- ]?фестивальн\w*|шоу[- ]?продюсер\w*|директор\w*\s+(?:музыкальн\w+\s+)?коллектив\w*|"
    # iGaming / Gambling / Betting affiliate recruiters (not SoftUGC UGC buyers)
    r"@sohoglobal(?:ru)?\b|\bftds?\s+cooker\b|"
    r"\b(?:igaming|gambling|betting|casino)\s+(?:affiliate|affiliates|media\s+buy\w*|traffic|offers?)\b|"
    r"\b(?:affiliate|affiliates|media\s+buyers?)\b[\s\S]{0,60}\b(?:gambling|betting|igaming|casino|ftd)\b|"
    r"\b(?:gambling|betting|igaming|casino|ftd)\b[\s\S]{0,60}\b(?:affiliate|affiliates|media\s+buyers?|cpa\s+offers?)\b|"
    r"(?:ищем|нужны|требуются)\s+(?:медиабайер\w*|арбитражник\w*|аффилиат\w*)|"
    r"(?:трафик|ль[её]м|оффер\w*)\s+(?:на|под)\s+(?:гемблинг\w*|беттинг\w*|казино|ftd)|"
    # Existing RU B2B & agencies
    r"б2б|b2b[- ]сервис|аутсорс\w*|разработка\s+на\s+заказ|рекрутинг\w*\s+агентств\w*|"
    r"маркетинг\w*\s+агентств\w*|smm[- ]?агентств\w*|seo[- ]?агентств\w*|"
    r"(?:pr|gtm|реклам\w*|креативн\w*|брендинг\w*|digital)[- ]?агентств\w*"
    r")",
    re.I,
)

_B2B_CATEGORY_RE = re.compile(
    r"\b(?:b2b|enterprise|dev\s*tools?|devops|ofm|onlyfans|agency|consulting|recruiting|staffing|infra(?:structure)?|"
    r"acquiring|chargeback|merch|igaming\s+affiliate)\b|"
    r"(?:агентств\w*|консалтинг\w*|аутсорс\w*|б2б|эквайринг\w*|корпоративн\w*|бизнес[- ]автоматизац\w*)",
    re.I,
)

_B2B_AND_COMPETITOR_LEAK_DOMAINS = frozenset(
    {
        "tecai.ru",
        "reels-boss.io",
        "trndwtch.com",
        "ev.agency",
        "soltyk.ru",
        "ur66.ru",
        "softwarelead.pro",
        "luishaberlin.com",
        "meraveli.com",
        "astreya.io",
        "melioralab.io",
        "proaibot.ru",
        "petr-targonskiy.com",
        "norma-assistant.ru",
        "evahelp.ai",
        "aiautomationsociety.ai",
        "publora.com",
        "apikey.im",
        "unicore.one",
        "neocenka.ru",
        "mnogo-reels.ru",
        "kinescope.com",
        "kontezza.com",
        "pooblika.ru",
        "tocheno.ru",
        "my-mentor.ru",
        "skillslab.center",
        "ikigai-community.com",
        "lotti.es",
    }
)


def _extract_b2b_leak_domain(record_or_text: str | Mapping[str, Any] | None, blob: str) -> str:
    hosts: set[str] = set()
    if isinstance(record_or_text, Mapping):
        for key in ("project_url", "website", "site", "url", "source_url", "domain", "email", "work_email"):
            raw = str(record_or_text.get(key) or "").strip()
            if raw:
                host = _norm_host_token(raw)
                if host:
                    hosts.add(host)
    for host in hosts:
        for dom in _B2B_AND_COMPETITOR_LEAK_DOMAINS:
            if host == dom or host.endswith("." + dom):
                return dom
    blob_low = blob.casefold()
    for dom in _B2B_AND_COMPETITOR_LEAK_DOMAINS:
        if re.search(rf"(?<![a-z0-9\-]){re.escape(dom)}(?![a-z0-9\-])", blob_low):
            return dom
    return ""


def b2b_or_ofm_reject_reason(
    record_or_text: str | Mapping[str, Any] | None,
    *,
    company: str = "",
    category: str = "",
    text: str = "",
    niche: str = "",
    source: str = "",
) -> str:
    """Reject OFM, B2B SaaS/enterprise/devtools, agencies, consulting, recruiting, and freelancers."""
    if isinstance(record_or_text, Mapping):
        seg = str(record_or_text.get("segment") or "").strip().lower()
        if seg == "ofm":
            return "ofm_reject:segment"
    _comp, cat_or_niche, src, blob = _b2b_or_ofm_blob_text(
        record_or_text,
        company=company,
        category=category,
        text=text,
        niche=niche,
        source=source,
    )
    src_low = src.strip().lower()
    if src_low in {"ofm_tg", "ofm_groups", "ru_experts", "hh_vacancies", "hh_ru", "linkedin_jobs", "profi_ru", "kwork", "upwork"}:
        return f"excluded_source:{src_low}"
    om = _OFM_STRICT_RE.search(blob)
    if om:
        return f"ofm_reject:{om.group(0)}"
    cat_fields = [cat_or_niche]
    if isinstance(record_or_text, Mapping):
        for extra_k in ("category", "niche", "lead_niche"):
            val = str(record_or_text.get(extra_k) or "").strip()
            if val and val not in cat_fields:
                cat_fields.append(val)
    for field_val in cat_fields:
        if not field_val:
            continue
        if is_rejected_buyer_category(field_val):
            return f"b2b_category:{field_val}"
        cm = _B2B_CATEGORY_RE.search(field_val)
        if cm:
            return f"b2b_category:{cm.group(0)}"
    bm = _B2B_OR_AGENCY_STRICT_RE.search(blob)
    if bm:
        return f"b2b_reject:{bm.group(0)}"
    leak_dom = _extract_b2b_leak_domain(record_or_text, blob)
    if leak_dom:
        return f"b2b_domain:{leak_dom}"
    return ""


def whale_icp_reject_reason(
    text_or_row: str | Mapping[str, Any] | None,
    *,
    category: str | None = None,
) -> str:
    """Return a non-empty reject reason when a lead violates Whale B2C ICP exclusions."""
    b2b_ofm_reason = b2b_or_ofm_reject_reason(text_or_row, category=category or "")
    if b2b_ofm_reason:
        return b2b_ofm_reason
    blob, cat, row = _extract_row_blob_and_category(text_or_row, category=category)
    if row is not None:
        seg = str(row.get("segment") or "").strip().lower()
        if seg in NON_WHALE_SEGMENTS:
            return ""
        raw_ltv = row.get("ltv_usd")
        if raw_ltv is not None and str(raw_ltv).strip() != "":
            try:
                ltv_val: float | None = float(raw_ltv)
            except (TypeError, ValueError):
                ltv_val = None
            if ltv_val is not None and 0 < ltv_val < 50:
                return f"whale_reject:low_ltv_usd:{ltv_val:g}"
        for url_key in ("project_url", "website", "site", "url", "source_url"):
            u_val = str(row.get(url_key) or "").strip()
            if u_val:
                um = _WHALE_GAMING_URL_RE.search(u_val)
                if um:
                    return f"whale_reject:gaming_url:{um.group(0)}"

    if is_whale_rejected_category(cat):
        return f"whale_reject:category:{cat}"

    cat_low = " ".join(cat.strip().lower().split())
    mon_low = str((row or {}).get("monetization") or "").strip().lower()
    blob_no_legacy_cat = re.sub(r"\bgaming\s*/\s*ai\b", " ", blob, flags=re.I)
    if cat_low == "gaming / ai" and (
        mon_low == "iap" or re.search(r"\b(?:game|games|gaming)\b", blob_no_legacy_cat, re.I)
    ):
        return "whale_reject:gaming_category:Gaming / AI"

    hm = _HARD_PLATFORM_GAMING_BAN_RE.search(blob)
    if hm:
        return f"whale_reject:gaming:{hm.group(0)}"

    gm = _WHALE_GENERIC_GAMING_BAN_RE.search(blob)
    if gm:
        return f"whale_reject:gaming:{gm.group(0)}"

    zrev = _WHALE_ZERO_OR_NO_REV_RE.search(blob)
    if zrev:
        return f"whale_reject:no_revenue:{zrev.group(0)}"

    sm = _WHALE_SOLOPRENEUR_BAN_RE.search(blob)
    if sm:
        return f"whale_reject:solopreneur:{sm.group(0)}"

    im = _WHALE_INDIE_UNSCALED_RE.search(blob)
    if im and not _WHALE_HIGH_SCALE_REV_RE.search(blob):
        return f"whale_reject:unscaled_indie:{im.group(0)}"

    lm = _WHALE_LOW_MARGIN_OR_ARBITRAGE_RE.search(blob)
    if lm:
        return f"whale_reject:low_margin_or_arbitrage:{lm.group(0)}"

    return ""


def sniper_reject_reason(
    text_or_row: str | Mapping[str, Any] | None,
    *,
    category: str | None = None,
) -> str:
    """Return a non-empty reject reason for agencies, PR, dev-only OSS, hosting, or hard gaming bans.

    Generic gaming/solo/low-margin Whale exclusions live in ``whale_icp_reject_reason`` so
    legacy manual CSV campaigns (e.g. ``category="Gaming"``) are not blocked by generic checks.
    Vacancy and ``social_manual`` segments relax benign phrasing (e.g. ``freelancer``,
    ``portfolio``, ``marketing agency``, ``open-source``, Russian ``Ищем UGC creator``)
    while still blocking job-seeker spam and hard platform gaming bans.
    """
    blob, cat, row = _extract_row_blob_and_category(text_or_row, category=category)
    seg_norm = str(row.get("segment") or "").strip().lower() if row is not None else ""
    b2b_ofm_reason = b2b_or_ofm_reject_reason(text_or_row, category=cat)
    if b2b_ofm_reason:
        return b2b_ofm_reason

    if seg_norm in ("vacancy", "vacancy_assisted", "client_reels"):
        if is_rejected_buyer_category(cat):
            return f"rejected_category:{cat}"
        for_hire_m = _VACANCY_FOR_HIRE_SPAM_RE.search(blob)
        if for_hire_m:
            return for_hire_m.group(0)
        hr = _hard_platform_gaming_reject_reason(blob, cat, row)
        if hr:
            return hr
        return ""

    if row is not None:
        if is_rejected_buyer_category(cat):
            return f"rejected_category:{cat}"
        role_val = str(row.get("role") or "").strip()
        if role_val and role_val in NON_BUYER_ROLES:
            return f"non_buyer_role:{role_val}"
        raw_roles = row.get("roles")
        if isinstance(raw_roles, (list, tuple, set)):
            roles_set = {str(x).strip() for x in raw_roles if str(x or "").strip()}
            if roles_set and not (roles_set & {"Founder", "Marketing"}) and (roles_set & NON_BUYER_ROLES):
                return f"non_buyer_role:{sorted(roles_set & NON_BUYER_ROLES)[0]}"
    elif category is not None and is_rejected_buyer_category(category):
        return f"rejected_category:{category}"

    if seg_norm == "social_manual":
        explicit_m = _EXPLICIT_AGENCY_OR_FOR_HIRE_RE.search(blob)
        if explicit_m:
            return explicit_m.group(0)
        ugc_m = _UGC_CREATOR_RE.search(blob)
        if ugc_m and not _BUYING_UGC_CREATOR_RE.search(blob):
            return ugc_m.group(0)
        hr = _hard_platform_gaming_reject_reason(blob, cat, row)
        if hr:
            return hr
        return ""

    sr = supply_reason(blob)
    if sr:
        return sr
    hr = _hard_platform_gaming_reject_reason(blob, cat, row)
    if hr:
        return hr
    return ""


def classify_whale_segment(
    row: Mapping[str, Any],
    *,
    min_icp_score: int = 80,
    require_qualified: bool = False,
) -> str:
    """Return 'whale' when row passes Whale ICP gates, preserving explicit non-whale segments."""
    if not isinstance(row, Mapping):
        return ""
    existing = str(row.get("segment") or "").strip().lower()
    if existing in NON_WHALE_SEGMENTS:
        return existing
    if require_qualified and row.get("qualified") is not True:
        return ""
    if row.get("qualified") is False:
        return ""
    mon = str(row.get("monetization") or "").strip().lower()
    if mon == "none":
        return ""
    raw_score = row.get("icp_score")
    if raw_score is not None:
        try:
            score = int(round(float(raw_score)))
        except (TypeError, ValueError):
            return ""
        if score < min_icp_score:
            return ""
    if sniper_reject_reason(row) or whale_icp_reject_reason(row):
        return ""
    return WHALE_SEGMENT


def tag_whale_lead(
    row: Mapping[str, Any],
    *,
    min_icp_score: int = 80,
    require_qualified: bool = False,
) -> dict[str, Any]:
    """Return a copy of row annotated with segment='whale' when eligible."""
    out = dict(row)
    seg = classify_whale_segment(
        out,
        min_icp_score=min_icp_score,
        require_qualified=require_qualified,
    )
    if seg:
        out["segment"] = seg
    return out


def _is_human_person_name(value: str, *, person_hint: str = "") -> bool:
    s = " ".join((value or "").split()).strip()
    if not s:
        return False
    if any(ch.isdigit() for ch in s) or any(ch in s for ch in ("/", "@", "_", ".com", ".io", ".ai", ".app", ".dev")):
        return False
    if _CYRILLIC_CHAR_RE.search(s):
        if _CYRILLIC_BUSINESS_RE.search(s):
            return False
        words_ru = s.split()
        if 1 <= len(words_ru) <= 3 and all(re.fullmatch(r"[А-ЯЁа-яё\-]{2,24}", w) for w in words_ru):
            return True
        return False
    if _BRAND_WORD_RE.search(s):
        return False
    words = s.split()
    # CamelCase or ALLCAPS inside token -> likely a brand (e.g., PulseBoard, MADFRIGHT)
    for w in words:
        clean_w = w.rstrip(".")
        if len(clean_w) >= 2 and clean_w[1:] != clean_w[1:].lower():
            return False
    if len(words) == 1:
        return words[0].lower() in _COMMON_PERSON_FIRST_NAMES
    if len(words) == 2 and all(re.fullmatch(r"[A-Z][a-z]{1,16}\.?", w) for w in words):
        first_low = words[0].rstrip(".").lower()
        last_low = words[1].rstrip(".").lower()
        if (
            first_low in _COMMON_PERSON_FIRST_NAMES
            or last_low in _COMMON_PERSON_LAST_NAMES
            or len(last_low) == 1
            or (person_hint and s.casefold() == person_hint.casefold())
        ):
            return True
    if (
        len(words) == 3
        and re.fullmatch(r"[A-Z][a-z]{1,14}", words[0])
        and re.fullmatch(r"[A-Z]\.?", words[1])
        and re.fullmatch(r"[A-Z][a-z]{1,16}", words[2])
    ):
        return True
    return False


def _clean_domain_brand(site: str | None, bio: str | None = None) -> str:
    raw = str(site or "").strip()
    if not raw or is_platform_or_social_url(raw):
        return ""
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    if not host or "." not in host or host.endswith((".ru", ".рф", ".su", ".xn--p1ai")):
        return ""
    parts = [p for p in host.split(".") if p]
    if not parts:
        return ""
    base = (
        parts[-2]
        if len(parts) >= 3 and parts[0] in {"app", "get", "try", "use", "go", "my", "hey", "docs", "join"}
        else parts[0]
    )
    if not base or len(base) < 2 or base in PLATFORM_GARBAGE_COMPANY_NAMES:
        return ""
    norm = re.sub(r"[^a-z0-9]", "", base.lower())
    if bio and norm:
        for m in re.finditer(r"\b([A-Z0-9][A-Za-z0-9\.\-]{1,30})\b", str(bio)[:300]):
            cand = m.group(1).strip(".-")
            if re.sub(r"[^a-z0-9]", "", cand.lower()) == norm:
                return cand
    if "-" in base or "_" in base:
        tokens = [t for t in re.split(r"[\-_]+", base) if t]
        return " ".join(t.upper() if t in {"ai", "io", "ui", "ux", "os", "api"} else t.capitalize() for t in tokens)
    return base[:1].upper() + base[1:]


def _strip_noise_tokens(raw: str | None, *, strip_subtitle: bool) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    had_hn = bool(_HN_LAUNCH_PREFIX_RE.search(s))
    had_bracket = bool(_LEADING_BRACKET_RE.search(s))
    s = _LEADING_BRACKET_RE.sub("", s).strip()
    s = _HN_LAUNCH_PREFIX_RE.sub("", s).strip()
    s = _LEADING_NUMBER_RE.sub("", s).strip()
    s = _URL_IN_TEXT_RE.sub(" ", s)
    s = _PAREN_HANDLE_RE.sub(" ", s)
    s = re.sub(r"(?:^|\s)@[A-Za-z0-9_]{2,64}\b", " ", s)
    if strip_subtitle or had_hn or had_bracket:
        s = re.split(r"\s+[—–:]\s+|\s+-\s+", s, maxsplit=1)[0].strip()
    s = " ".join(s.split()).strip(" -–—|/,;:")
    return s


def sanitize_person_and_company(
    name: str | None,
    company: str | None,
    site: str | None = None,
    bio: str | None = None,
) -> tuple[str, str]:
    """Clean HN/numbered/[OPEN]/URL/(@handle) noise and replace person-as-company with domain brand or ''."""
    raw_name_had_num = bool(_LEADING_NUMBER_RE.search(str(name or "").strip()))
    clean_name = _strip_noise_tokens(name, strip_subtitle=False)
    if raw_name_had_num and clean_name and clean_name == clean_name.lower() and " " not in clean_name:
        clean_name = clean_name[:1].upper() + clean_name[1:]

    clean_comp = _strip_noise_tokens(company, strip_subtitle=True)
    if clean_comp and clean_comp == clean_comp.lower() and " " not in clean_comp:
        norm = re.sub(r"[^a-z0-9]", "", clean_comp)
        matched_case = ""
        if bio and norm:
            for m in re.finditer(r"\b([A-Z0-9][A-Za-z0-9\.\-]{1,30})\b", str(bio)[:300]):
                cand = m.group(1).strip(".-")
                if re.sub(r"[^a-z0-9]", "", cand.lower()) == norm:
                    matched_case = cand
                    break
        clean_comp = matched_case or (clean_comp[:1].upper() + clean_comp[1:])

    if (
        not clean_comp
        or is_invalid_product_name(clean_comp)
        or _is_human_person_name(clean_comp, person_hint=clean_name)
    ):
        clean_comp = _clean_domain_brand(site, bio=bio)

    return clean_name, clean_comp


_NON_ICP_OFM_RE = re.compile(
    r"(?:\bofm\b|\bonlyfans\b|\bfanvue\b|\bfansly\b|"
    r"\badult\s+(?:model|creator|agenc\w*|management|chatter)\b|"
    r"\bofm_tg\b|\bofm_groups\b)",
    re.I,
)
_NON_ICP_AGENCY_COMPANIES = frozenset(
    {
        "razorfish",
        "publicis",
        "publicis groupe",
        "ogilvy",
        "wpp",
        "vaynermedia",
        "vayner",
        "translation",
        "translation llc",
        "brand knew",
        "prowess consulting",
        "7seventy",
        "7seventy recruiting",
        "times10",
        "dentsu",
        "havas",
        "omnicom",
        "interpublic",
        "accenture",
        "deloitte",
        "kpmg",
        "pwc",
        "mckinsey",
        "bain",
        "bcg",
        "starter story",
        "setters",
        "ev.agency",
        "crossoveragency",
        "reels-boss",
        "trndwtch",
        "outcharge",
        "evahelp",
    }
)
_NON_ICP_AGENCY_DOMAINS = frozenset(
    {
        "publicis.com",
        "razorfish.com",
        "ogilvy.com",
        "wpp.com",
        "vaynermedia.com",
        "dentsu.com",
        "havas.com",
        "omnicomgroup.com",
        "accenture.com",
        "deloitte.com",
        "kpmg.com",
        "pwc.com",
        "mckinsey.com",
        "setters.media",
        "starterstory.com",
        "ev.agency",
        "soltyk.ru",
        "ur66.ru",
        "softwarelead.pro",
        "luishaberlin.com",
        "meraveli.com",
        "astreya.io",
        "melioralab.io",
    }
)
_NON_ICP_AGENCY_COMPANY_RE = re.compile(
    r"(?:\brecruiting\b|\bstaffing\b|\btalent\s+(?:acquisition|agency|partners?)\b|"
    r"\bheadhunt\w*\b|\bconsulting\b|\bconsultanc\w*\b|"
    r"\b(?:ad|advertising|creative|marketing|media|pr|digital|branding|social\s+media|ugc|influencer|growth|performance)\s+"
    r"(?:agenc(?:y|ies)|consultanc(?:y|ies)|consultants?|partners?)\b)",
    re.I,
)
_NON_ICP_MEGACORP_COMPANIES = frozenset(
    {
        "google",
        "bbc",
        "meta",
        "facebook",
        "instagram",
        "amazon",
        "apple",
        "microsoft",
        "netflix",
        "disney",
        "nike",
        "adidas",
        "walmart",
        "target",
        "victoria's secret",
        "victorias secret",
        "glade",
        "sc johnson",
        "unilever",
        "l'oreal",
        "loreal",
        "metamask",
        "okx",
        "trust wallet",
        "procter & gamble",
        "procter and gamble",
        "nestle",
        "coca-cola",
        "coca cola",
        "pepsico",
        "pepsi",
        "samsung",
        "sony",
        "uber",
        "airbnb",
        "stripe",
        "shopify",
        "openai",
        "anthropic",
    }
)
_NON_ICP_MEGACORP_DOMAINS = frozenset(
    {
        "google.com",
        "bbc.com",
        "bbc.co.uk",
        "meta.com",
        "facebook.com",
        "amazon.com",
        "apple.com",
        "microsoft.com",
        "netflix.com",
        "disney.com",
        "nike.com",
        "adidas.com",
        "walmart.com",
        "target.com",
        "victoriassecret.com",
        "glade.com",
        "scjohnson.com",
        "unilever.com",
        "loreal.com",
        "metamask.io",
        "okx.com",
        "trustwallet.com",
        "pg.com",
        "nestle.com",
        "coca-cola.com",
        "pepsico.com",
        "samsung.com",
        "sony.com",
        "uber.com",
        "airbnb.com",
        "stripe.com",
        "shopify.com",
        "openai.com",
        "anthropic.com",
    }
)
_NON_ICP_COMPETITOR_COMPANIES = frozenset(
    {
        "lightricks",
        "arcads",
        "creatify",
        "heygen",
        "synthesia",
        "makeugc",
        "billo",
        "insense",
        "argil",
    }
)
_NON_ICP_COMPETITOR_DOMAINS = frozenset(
    {
        "lightricks.com",
        "arcads.ai",
        "creatify.ai",
        "heygen.com",
        "synthesia.io",
        "makeugc.ai",
        "captions.ai",
        "billo.app",
        "insense.pro",
        "argil.ai",
        "tecai.ru",
        "reels-boss.io",
        "trndwtch.com",
    }
)


def _norm_host_token(raw_url_or_dom: str) -> str:
    raw = str(raw_url_or_dom or "").strip()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        raw = raw.split("@", 1)[1].strip()
    if "://" not in raw and "/" not in raw and " " not in raw:
        return raw.lower().removeprefix("www.").rstrip("/")
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        return (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def is_non_icp_agency_or_megacorp(
    *,
    company: str = "",
    domain: str = "",
    url: str = "",
    email: str = "",
    text: str = "",
    source: str = "",
) -> str:
    """Return a non-empty reject reason when a lead is OFM/adult, agency/recruiter, megacorp, or AI-UGC competitor."""
    comp_clean = " ".join(re.sub(r"@[A-Za-z0-9_]+", " ", str(company or "")).split()).strip()
    comp_low = comp_clean.casefold()
    text_clean = " ".join(re.sub(r"@[A-Za-z0-9_]+", " ", str(text or "")).split()).strip()

    hosts = {
        h
        for h in (
            _norm_host_token(domain),
            _norm_host_token(url),
            _norm_host_token(email),
        )
        if h
    }

    blob_no_handles = "\n".join(p for p in (comp_clean, text_clean, str(source or "").strip()) if p)
    if blob_no_handles and _NON_ICP_OFM_RE.search(blob_no_handles):
        return "ofm_or_adult"

    for h in hosts:
        if any(h == d or h.endswith("." + d) for d in _NON_ICP_COMPETITOR_DOMAINS):
            return f"ai_ugc_competitor:{h}"
        if any(h == d or h.endswith("." + d) for d in _NON_ICP_AGENCY_DOMAINS):
            return f"agency_or_recruiter:{h}"
        if any(h == d or h.endswith("." + d) for d in _NON_ICP_MEGACORP_DOMAINS):
            return f"megacorp:{h}"

    if comp_low:
        if comp_low in _NON_ICP_COMPETITOR_COMPANIES:
            return f"ai_ugc_competitor:{comp_clean}"
        if comp_low in _NON_ICP_AGENCY_COMPANIES or _NON_ICP_AGENCY_COMPANY_RE.search(comp_clean):
            return f"agency_or_recruiter:{comp_clean}"
        if comp_low in _NON_ICP_MEGACORP_COMPANIES:
            return f"megacorp:{comp_clean}"

    if text_clean and _NON_ICP_AGENCY_COMPANY_RE.search(text_clean):
        return "agency_or_recruiter:text"

    return ""


