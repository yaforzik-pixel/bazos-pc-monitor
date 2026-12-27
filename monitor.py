#!/usr/bin/env python3
"""
Быстрый и отказоустойчивый мониторинг свежих игровых ПК на Bazoš (Прага и Братислава)
с локальной фильтрацией, умными тегами и отправкой альбомов фото в Telegram.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Константы и конфигурация площадок
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SEEN_PATH = BASE_DIR / "seen.json"
MAX_SEEN_IDS = 5000

TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_SAFE_UTF16_LIMIT = 1000  # Запас под суррогатные пары эмодзи и границы слов
MAX_PHOTOS_PER_AD = 3

REQUEST_TIMEOUT = (10, 20)  # (connect, read) сек
MAX_HTTP_RETRIES = 3
POLITE_DELAY_RANGE = (1.5, 3.0)  # Пауза между запросами к Bazoš (сек)
LOOP_INTERVAL_RANGE = (300, 480)  # 5–8 минут между циклами в --loop

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]


@dataclass(frozen=True)
class MarketConfig:
    code: str
    badge: str
    base_url: str
    category_path: str
    params: dict[str, str]


MARKETS: tuple[MarketConfig, ...] = (
    MarketConfig(
        code="cz",
        badge="CZ 🇨🇿",
        base_url="https://pc.bazos.cz",
        category_path="/pc/",
        params={
            "hlokalita": "11000",  # Прага
            "humkreis": "25",      # +25 км
            "cenaod": "13000",     # от 13 000 Kč
            "cenado": "24500",     # до 24 500 Kč
        },
    ),
    MarketConfig(
        code="sk",
        badge="SK 🇸🇰",
        base_url="https://pc.bazos.sk",
        category_path="/pc/",
        params={
            "hlokalita": "81101",  # Братислава
            "humkreis": "25",      # +25 км
            "cenaod": "550",       # от 550 €
            "cenado": "950",       # до 950 €
        },
    ),
)


@dataclass
class ListingCard:
    market: MarketConfig
    ad_id: str
    title: str
    url: str
    price: str
    city: str
    date: str
    is_top: bool = False
    snippet: str = ""
    thumb_url: Optional[str] = None

    @property
    def unique_key(self) -> str:
        return f"{self.market.code}:{self.ad_id}"


@dataclass
class ListingDetail:
    card: ListingCard
    description: str
    photos: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------

logger = logging.getLogger("bazos_monitor")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


# ---------------------------------------------------------------------------
# Хранилище обработанных ID (seen.json)
# ---------------------------------------------------------------------------


class SeenStore:
    """Хранит последние MAX_SEEN_IDS обработанных ID с атомарным сохранением на диск."""

    def __init__(self, path: Path = DEFAULT_SEEN_PATH, max_items: int = MAX_SEEN_IDS) -> None:
        self.path = path
        self.max_items = max_items
        self._items: list[str] = []
        self._set: set[str] = set()
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._items = []
            self._set = set()
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                deduped: list[str] = []
                seen_local: set[str] = set()
                for item in raw:
                    val = str(item).strip()
                    if val and val not in seen_local:
                        deduped.append(val)
                        seen_local.add(val)
                self._items = deduped[-self.max_items :]
                self._set = set(self._items)
            else:
                logger.warning("Файл %s имеет неожиданный формат, начинаем с пустого списка.", self.path)
                self._items = []
                self._set = set()
        except Exception as exc:
            logger.warning("Не удалось прочитать %s (%s), начинаем с пустого списка.", self.path, exc)
            self._items = []
            self._set = set()

    def __len__(self) -> int:
        return len(self._items)

    def is_seen(self, card: ListingCard) -> bool:
        return card.unique_key in self._set or card.ad_id in self._set

    def add(self, card: ListingCard, save: bool = True) -> bool:
        key = card.unique_key
        if self.is_seen(card):
            return False
        self._items.append(key)
        self._set.add(key)
        if len(self._items) > self.max_items:
            overflow = len(self._items) - self.max_items
            removed = self._items[:overflow]
            self._items = self._items[overflow:]
            for old_key in removed:
                self._set.discard(old_key)
        if save:
            self.save()
        return True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        payload = json.dumps(self._items[-self.max_items :], ensure_ascii=False, indent=2) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)


# ---------------------------------------------------------------------------
# Фильтрация мусора и умные теги (100% локально)
# ---------------------------------------------------------------------------

_WHITESPACE_RE = re.compile(r"[\xa0\u200b\t ]+")

# 1) Проверка ТОЛЬКО по заголовку (чтобы не банить системники с текстом «перехожу на MacBook» или «без монитора»)
_TITLE_BAN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("notebook", re.compile(r"\bnotebook\w*", re.IGNORECASE)),
    ("laptop", re.compile(r"\blaptop\w*", re.IGNORECASE)),
    ("macbook", re.compile(r"\bmac\s*book\w*", re.IGNORECASE)),
    ("imac", re.compile(r"\bimac\w*", re.IGNORECASE)),
    ("mac mini", re.compile(r"\bmac\s+mini\b", re.IGNORECASE)),
    ("mac studio", re.compile(r"\bmac\s+studio\b", re.IGNORECASE)),
    ("ps5", re.compile(r"\bps5\b", re.IGNORECASE)),
    ("ps4", re.compile(r"\bps4\b", re.IGNORECASE)),
    ("xbox", re.compile(r"\bxbox\w*", re.IGNORECASE)),
    ("steam deck", re.compile(r"\bsteam\s*deck\w*", re.IGNORECASE)),
    ("elitedesk", re.compile(r"\belitedesk\w*", re.IGNORECASE)),
    ("optiplex", re.compile(r"\boptiplex\w*", re.IGNORECASE)),
    ("thinkcentre", re.compile(r"\bthinkcentre\w*", re.IGNORECASE)),
    ("prodesk", re.compile(r"\bprodesk\w*", re.IGNORECASE)),
    ("workstation", re.compile(r"\bworkstation\w*", re.IGNORECASE)),
    ("server", re.compile(r"\bserver\w*", re.IGNORECASE)),
    ("pouze grafická", re.compile(r"\bpouze\s+grafick[áa]\b", re.IGNORECASE)),
    ("samostatně", re.compile(r"\bsamostatn[ěe]\b", re.IGNORECASE)),
    ("jen deska", re.compile(r"\bjen\s+deska\b", re.IGNORECASE)),
    ("prodám monitor", re.compile(r"\bprod[áa]m\s+monitor\b", re.IGNORECASE)),
    ("predám monitor", re.compile(r"\bpred[áa]m\s+monitor\b", re.IGNORECASE)),
    ("jen monitor", re.compile(r"\bjen\s+monitor\b", re.IGNORECASE)),
    ("pouze monitor", re.compile(r"\bpouze\s+monitor\b", re.IGNORECASE)),
    ("mini pc", re.compile(r"\bmini[\s\-]*pc\b", re.IGNORECASE)),
    ("rack", re.compile(r"\brack\w*\b", re.IGNORECASE)),
    ("1u", re.compile(r"\b1u\b", re.IGNORECASE)),
    ("nuc", re.compile(r"\bnuc\b", re.IGNORECASE)),
    ("thin client", re.compile(r"\bthin[\s\-]*client\w*\b", re.IGNORECASE)),
    ("atom", re.compile(r"\batom\b", re.IGNORECASE)),
    ("raspberry", re.compile(r"\braspberry\w*\b", re.IGNORECASE)),
)

_MONITOR_WORD_RE = re.compile(r"\bmonitor\w*", re.IGNORECASE)
_PC_IN_TITLE_RE = re.compile(
    r"(?:\bpc\b|alzapc|gamingpc|hern[iíý]pc|počítač|pocitac)",
    re.IGNORECASE,
)

# 2) Бронь, продано или продажа без видеокарты
_NEGATED_RESERVE_RE = re.compile(
    r"\b(?:žádn\w*|zadn\w*|žiadn\w*|ziadn\w*|bez|ne)\s+rezerv\w*",
    re.IGNORECASE,
)
_SOLD_OR_RESERVED_RE = re.compile(
    r"\b(?:"
    r"rezerv(?:[aá]c[eií]\w*|ovan\w*|ov[áa]n\w*|[ée])?"
    r"|zamluven\w*"
    r"|prod[áa]no"
    r"|predan[ée]"
    r")\b",
    re.IGNORECASE,
)
_NO_GPU_RE = re.compile(
    r"\bbez\s+(?:dedikovan[ée]j?\s+|samostatn[ée]j?\s+)?(?:"
    r"grafick[ée]j?\s+karty"
    r"|gpu"
    r"|gk"
    r"|grafik[yi]"
    r"|grafi[cč]ky"
    r")\b",
    re.IGNORECASE,
)

# 3) Откровенное старьё (CPU и GPU отдельно, чтобы защита по мощной GPU не пропускала Xeon)
_OLD_CPU_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Xeon", re.compile(r"\bxeon\w*\b", re.IGNORECASE)),
    ("Ryzen 5 2600", re.compile(r"\bryzen[\s\-]*5[\s\-]*2600\b", re.IGNORECASE)),
    ("Ryzen 5 3600", re.compile(r"\bryzen[\s\-]*5[\s\-]*3600\b", re.IGNORECASE)),
    ("Ryzen 5 5500", re.compile(r"\bryzen[\s\-]*5[\s\-]*5500\b", re.IGNORECASE)),
)

_OLD_GPU_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GTX 1050", re.compile(r"\bgtx[\s\-]*1050(?:[\s\-]*ti)?\b", re.IGNORECASE)),
    ("GTX 1060", re.compile(r"\bgtx[\s\-]*1060\b", re.IGNORECASE)),
    ("GTX 1070", re.compile(r"\bgtx[\s\-]*1070(?:[\s\-]*ti)?\b", re.IGNORECASE)),
    ("GTX 1080", re.compile(r"\bgtx[\s\-]*1080(?:[\s\-]*ti)?\b", re.IGNORECASE)),
    ("GTX 1650", re.compile(r"\bgtx[\s\-]*1650(?:[\s\-]*super)?\b", re.IGNORECASE)),
    ("GTX 1660", re.compile(r"\bgtx[\s\-]*1660(?:[\s\-]*(?:ti|super))?\b", re.IGNORECASE)),
    ("RTX 2060", re.compile(r"\brtx[\s\-]*2060(?:[\s\-]*super)?\b", re.IGNORECASE)),
    ("RTX 3050", re.compile(r"\brtx[\s\-]*3050\b", re.IGNORECASE)),
    ("RX 570", re.compile(r"\brx[\s\-]*570\b", re.IGNORECASE)),
    ("RX 580", re.compile(r"\brx[\s\-]*580\b", re.IGNORECASE)),
    ("RX 590", re.compile(r"\brx[\s\-]*590\b", re.IGNORECASE)),
    ("RX 6500", re.compile(r"\brx[\s\-]*6500(?:[\s\-]*xt)?\b", re.IGNORECASE)),
)

# Актуальные мощные видеокарты для защиты от ложного срабатывания (например, «быстрее старой GTX 1080, стоит RTX 4060»)
_MODERN_GPU_RE = re.compile(
    r"\b(?:"
    r"rtx[\s\-]*(?:3070|3080|3090|4060|4070|4080|4090|5060|5070|5080)(?:[\s\-]*(?:ti|super))*"
    r"|rx[\s\-]*(?:6700|6750|6800|6900|7700|7800|7900|9060|9070)(?:[\s\-]*xtx?)?"
    r")\b",
    re.IGNORECASE,
)

# 4) Умные теги
_SIGNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AM5", re.compile(r"\bam5\b", re.IGNORECASE)),
    ("DDR5", re.compile(r"\bddr5\b", re.IGNORECASE)),
    ("7800X3D", re.compile(r"\b7800[\s\-]*x3d\b", re.IGNORECASE)),
    ("9600X", re.compile(r"\b9600[\s\-]*x\b", re.IGNORECASE)),
    ("7500F", re.compile(r"\b7500[\s\-]*f\b", re.IGNORECASE)),
    (
        "7600",
        re.compile(
            r"(?<!i5-)(?<!i5 )(?<!i7-)(?<!i7 )\b7600[\s\-]*x?\b(?![\s\-]*(?:xt|mhz|mt)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "7700",
        re.compile(
            r"(?<!i7-)(?<!i7 )(?<!rx )(?<!rx-)\b7700[\s\-]*x?\b(?![\s\-]*(?:xt|k|hq|mhz|mt)\b)",
            re.IGNORECASE,
        ),
    ),
    ("5800X3D", re.compile(r"\b5800[\s\-]*x3d\b", re.IGNORECASE)),
    ("5700X3D", re.compile(r"\b5700[\s\-]*x3d\b", re.IGNORECASE)),
    ("RTX 4070", re.compile(r"\b(?:rtx[\s\-]*)?4070(?:[\s\-]*(?:ti|super))*\b(?![\s\-]*mhz\b)", re.IGNORECASE)),
    ("RTX 4060 Ti", re.compile(r"\b(?:rtx[\s\-]*)?4060[\s\-]*ti\b", re.IGNORECASE)),
    ("RTX 3080", re.compile(r"\b(?:rtx[\s\-]*)?3080(?:[\s\-]*ti)?\b(?![\s\-]*mhz\b)", re.IGNORECASE)),
    ("RTX 3070", re.compile(r"\b(?:rtx[\s\-]*)?3070(?:[\s\-]*ti)?\b(?![\s\-]*mhz\b)", re.IGNORECASE)),
    ("RX 7800 XT", re.compile(r"\b(?:rx[\s\-]*)?7800[\s\-]*xt\b", re.IGNORECASE)),
    ("RX 7700 XT", re.compile(r"\b(?:rx[\s\-]*)?7700[\s\-]*xt\b", re.IGNORECASE)),
    ("RX 6800", re.compile(r"\b(?:rx[\s\-]*)?6800(?:[\s\-]*xt)?\b(?![\s\-]*(?:mhz|mt|k)\b)", re.IGNORECASE)),
    ("RX 6700 XT", re.compile(r"\b(?:rx[\s\-]*)?6700[\s\-]*xt\b", re.IGNORECASE)),
    ("32GB", re.compile(r"(?:\b32[\s\-]*gb\b|\b2\s*[x×]\s*16[\s\-]*gb\b)", re.IGNORECASE)),
    ("белый", re.compile(r"\b(?:bíl[ýáé]|biel[yae]|white)\b", re.IGNORECASE)),
    ("Lian Li", re.compile(r"\blian[\s\-]*li\b", re.IGNORECASE)),
    ("akvárko", re.compile(r"\bakv[aá]r(?:ko|i\w*|ium)\b", re.IGNORECASE)),
)

_RESELLER_RE = re.compile(
    r"(?:"
    r"\bfakt[uú]r[auy]?\b"
    r"|\bdph\b"
    r"|\bz[áa]ruka\s*(?:24|12)\b"
    r"|\borientačn[íé]\s*fps\b"
    r"|\bsklad(?:em|om)\b"
    r"|\bičo\b"
    r"|\bs\.\s*r\.\s*o\."
    r"|\bvystav[íi]m\s+doklad\b"
    r"|\b(?:v[íi]ce\s+kus[ůu]|viac\s+kusov)\b"
    r"|\b(?:dalš[íi]\s+inzer[áa]ty|ďalšie\s+inzer[áa]ty)\b"
    r")",
    re.IGNORECASE,
)

_RTX_3060TI_RE = re.compile(r"\b3060[\s\-]*ti\b", re.IGNORECASE)
_RAM_32_OR_MORE_RE = re.compile(
    r"(?:\b(?:32|48|64|128)[\s\-]*gb\b|\b(?:2|4)\s*[x×]\s*(?:16|32)[\s\-]*gb\b)",
    re.IGNORECASE,
)
_RAM_16GB_RE = re.compile(
    r"(?:(?:\b|1\s*[x×]\s*)16[\s\-]*gb\b|\b2\s*[x×]\s*8[\s\-]*gb\b)",
    re.IGNORECASE,
)

_NUANCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("A520", re.compile(r"\ba520m?\b", re.IGNORECASE)),
    ("H610", re.compile(r"\bh610m?\b", re.IGNORECASE)),
    (
        "Ryzen 7 5700 (без X)",
        re.compile(r"\b(?:ryzen[\s\-]*7|r7)[\s\-]*5700(?![\s\-]*(?:x|x3d|g|ge|xt)\b)\b", re.IGNORECASE),
    ),
)


def normalize_inline(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def has_sold_or_reserved(text: str) -> Optional[str]:
    cleaned = _NEGATED_RESERVE_RE.sub(" ", normalize_inline(text))
    match = _SOLD_OR_RESERVED_RE.search(cleaned)
    return match.group(0) if match else None


def check_title_trash(title: str) -> Optional[str]:
    """Быстрая фильтрация по заголовку ДО захода на карточку объявления."""
    norm_title = normalize_inline(title)

    for label, pattern in _TITLE_BAN_PATTERNS:
        if pattern.search(norm_title):
            return f"заголовок ({label})"

    # Слово "monitor" баним только если в заголовке нет "pc" или "počítač"
    if _MONITOR_WORD_RE.search(norm_title) and not _PC_IN_TITLE_RE.search(norm_title):
        return "заголовок (monitor без PC)"

    sold_word = has_sold_or_reserved(norm_title)
    if sold_word:
        return f"бронь/продано в заголовке ({sold_word})"

    no_gpu_title = _NO_GPU_RE.search(norm_title)
    if no_gpu_title:
        return f"без видеокарты ({no_gpu_title.group(0)})"

    return None


def check_full_trash(title: str, description: str) -> Optional[str]:
    """Фильтрация по заголовку и полному тексту описания."""
    combined = f"{normalize_inline(title)}\n{normalize_inline(description)}"

    sold_word = has_sold_or_reserved(combined)
    if sold_word:
        return f"бронь/продано ({sold_word})"

    no_gpu_match = _NO_GPU_RE.search(combined)
    if no_gpu_match:
        return f"без видеокарты ({no_gpu_match.group(0)})"

    for label, pattern in _OLD_CPU_PATTERNS:
        if pattern.search(combined):
            return f"старый CPU ({label})"

    if not _MODERN_GPU_RE.search(combined):
        for label, pattern in _OLD_GPU_PATTERNS:
            if pattern.search(combined):
                return f"старая GPU ({label})"

    return None


def extract_smart_tags(title: str, description: str) -> list[str]:
    """Собирает неблокирующие умные теги по заголовку и описанию."""
    combined = f"{normalize_inline(title)}\n{normalize_inline(description)}"
    tags: list[str] = []

    signals: list[str] = []
    for label, pattern in _SIGNAL_PATTERNS:
        if pattern.search(combined) and label not in signals:
            signals.append(label)
    if signals:
        tags.append(f"🔥 Сигналы: {', '.join(signals)}")

    if _RESELLER_RE.search(combined):
        tags.append("🏪 Возможно перекуп")

    if _RTX_3060TI_RE.search(combined):
        tags.append("💡 3060 Ti — проверить память в GPU-Z (Samsung/Hynix)")

    nuances: list[str] = []
    for label, pattern in _NUANCE_PATTERNS:
        if pattern.search(combined) and label not in nuances:
            nuances.append(label)
    if _RAM_16GB_RE.search(combined) and not _RAM_32_OR_MORE_RE.search(combined):
        nuances.append("16GB")
    if nuances:
        tags.append(f"⚠️ Нюансы: {', '.join(nuances)}")

    return tags


# ---------------------------------------------------------------------------
# HTTP-клиент и парсер Bazoš
# ---------------------------------------------------------------------------


class BazosScraper:
    def __init__(self, polite_delay: tuple[float, float] = POLITE_DELAY_RANGE) -> None:
        self.polite_delay = polite_delay
        self._last_request_ts: float = 0.0
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "cs-CZ,cs;q=0.9,sk-SK;q=0.8,sk;q=0.7,en-US;q=0.6,en;q=0.5",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            }
        )

    def _wait_politely(self) -> None:
        if self._last_request_ts > 0:
            elapsed = time.monotonic() - self._last_request_ts
            target = random.uniform(*self.polite_delay)
            if elapsed < target:
                time.sleep(target - elapsed)

    def fetch_html(self, url: str, params: Optional[dict[str, str]] = None) -> Optional[str]:
        for attempt in range(1, MAX_HTTP_RETRIES + 1):
            self._wait_politely()
            try:
                resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                self._last_request_ts = time.monotonic()

                if resp.status_code == 404:
                    logger.debug("Страница не найдена (404): %s", resp.url)
                    return None

                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)

                resp.raise_for_status()
                resp.encoding = "utf-8"
                return resp.text
            except requests.RequestException as exc:
                self._last_request_ts = time.monotonic()
                if attempt < MAX_HTTP_RETRIES:
                    backoff = 2.0 * attempt + random.uniform(0.4, 1.2)
                    logger.warning(
                        "Ошибка запроса %s (попытка %d/%d: %s). Повтор через %.1f сек...",
                        url,
                        attempt,
                        MAX_HTTP_RETRIES,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                else:
                    logger.error("Не удалось загрузить %s после %d попыток: %s", url, MAX_HTTP_RETRIES, exc)
        return None

    @staticmethod
    def _parse_cards(html_text: str, market: MarketConfig) -> list[ListingCard]:
        soup = BeautifulSoup(html_text, "html.parser")
        cards: list[ListingCard] = []

        for item in soup.select(".inzeraty.inzeratyflex"):
            title_link = item.select_one("h2.nadpis a")
            if not title_link:
                continue

            href = title_link.get("href", "").strip()
            id_match = re.search(r"/inzerat/(\d+)/", href)
            if not id_match:
                continue

            ad_id = id_match.group(1)
            title = normalize_inline(title_link.get_text(" ", strip=True))
            full_url = urljoin(market.base_url, href)

            price_el = item.select_one(".inzeratycena")
            price = normalize_inline(price_el.get_text(" ", strip=True)) if price_el else "Dohodou"

            lok_el = item.select_one(".inzeratylok")
            lok_lines = [normalize_inline(s) for s in lok_el.stripped_strings] if lok_el else []
            city = lok_lines[0] if lok_lines else market.code.upper()

            meta_el = item.select_one(".velikost10")
            meta_text = meta_el.get_text(" ", strip=True) if meta_el else ""
            date_match = re.search(r"\[(.*?)\]", meta_text)
            raw_date = date_match.group(1).strip() if date_match else meta_text.strip(" -")
            clean_date = re.sub(r"\.\s+", ".", raw_date)

            is_top = item.select_one(".ztop") is not None

            popis_el = item.select_one(".popis")
            snippet = normalize_inline(popis_el.get_text(" ", strip=True)) if popis_el else ""

            thumb_el = item.select_one("img.obrazek")
            thumb_src = thumb_el.get("src", "").strip() if thumb_el else ""
            thumb_url = None
            if thumb_src and "empty.gif" not in thumb_src:
                thumb_url = urljoin(market.base_url, thumb_src)

            cards.append(
                ListingCard(
                    market=market,
                    ad_id=ad_id,
                    title=title,
                    url=full_url,
                    price=price,
                    city=city,
                    date=clean_date,
                    is_top=is_top,
                    snippet=snippet,
                    thumb_url=thumb_url,
                )
            )

        return cards

    @staticmethod
    def _find_second_page_url(html_text: str, market: MarketConfig, page1_count: int) -> Optional[str]:
        """
        Находит точный URL 2-й страницы из блока .strankovani.
        Примечание: сейчас Bazoš отдаёт по 40 объявлений на страницу (/pc/ -> 1..40, 2-я стр. -> /pc/40/),
        а если вернёт 20 на страницу — ссылка '2' укажет на /pc/20/. Если объявлений меньше 1 страницы,
        ссылки на 2-ю страницу нет (избегаем лишнего 404).
        """
        soup = BeautifulSoup(html_text, "html.parser")
        pag = soup.select_one(".strankovani")
        if not pag:
            return None

        for link in pag.select("a"):
            label = link.get_text(strip=True).lower()
            href = link.get("href", "").strip()
            if href and label in ("2", "další", "ďalšia"):
                return urljoin(market.base_url, href)

        # Резервный расчёт смещения (20 или 40), если блок пагинации нестандартный
        if page1_count >= 20:
            offset = 40 if page1_count >= 40 else 20
            query = "&".join(f"{k}={v}" for k, v in market.params.items())
            return f"{market.base_url}{market.category_path}{offset}/?{query}"

        return None

    def fetch_market_feed(self, market: MarketConfig) -> list[ListingCard]:
        """Забирает первые 2 страницы подраздела /pc/ (ровно 2 лёгких запроса на площадку)."""
        page1_url = f"{market.base_url}{market.category_path}"
        html1 = self.fetch_html(page1_url, params=market.params)
        if not html1:
            return []

        cards_p1 = self._parse_cards(html1, market)
        second_page_url = self._find_second_page_url(html1, market, len(cards_p1))

        cards_p2: list[ListingCard] = []
        if second_page_url:
            html2 = self.fetch_html(second_page_url)
            if html2:
                cards_p2 = self._parse_cards(html2, market)

        # Дедупликация по ID внутри одной площадки с сохранением порядка ленты
        unique_cards: list[ListingCard] = []
        seen_ids: set[str] = set()
        for card in (*cards_p1, *cards_p2):
            if card.ad_id not in seen_ids:
                seen_ids.add(card.ad_id)
                unique_cards.append(card)

        logger.info(
            "[%s] Загружено объявлений из ленты: стр.1=%d, стр.2=%d -> уникальных=%d",
            market.code.upper(),
            len(cards_p1),
            len(cards_p2),
            len(unique_cards),
        )
        return unique_cards

    @staticmethod
    def _clean_description(raw_popis_el: Optional[BeautifulSoup]) -> str:
        if raw_popis_el is None:
            return ""

        # Превращаем <br> в переносы строк перед извлечением текста
        for br in raw_popis_el.find_all("br"):
            br.replace_with("\n")

        raw_text = raw_popis_el.get_text()
        raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")

        cleaned_lines = [
            clean_line
            for line in raw_text.split("\n")
            if (clean_line := normalize_inline(line))
        ]
        return "\n".join(cleaned_lines)

    @staticmethod
    def _extract_photos(soup: BeautifulSoup, card: ListingCard) -> list[str]:
        photos: list[str] = []

        # 1. Полноразмерные изображения из карусели Flickity на странице объявления
        for img in soup.select("img.carousel-cell-image"):
            candidate = (img.get("data-flickity-lazyload") or img.get("src") or "").strip()
            if not candidate or "empty.gif" in candidate or "bazos.svg" in candidate:
                continue
            full_img_url = urljoin(card.market.base_url, candidate)
            if full_img_url not in photos:
                photos.append(full_img_url)
            if len(photos) >= MAX_PHOTOS_PER_AD:
                return photos

        # 2. Фоллбэк на og:image
        if not photos:
            og_img = soup.select_one('meta[property="og:image"]')
            content = og_img.get("content", "").strip() if og_img else ""
            if content and "/img/" in content and "empty.gif" not in content:
                photos.append(urljoin(card.market.base_url, content))

        # 3. Фоллбэк на превью с карточки (замена миниатюры /img/1t/ на полный размер /img/1/)
        if not photos and card.thumb_url:
            photos.append(card.thumb_url.replace("/img/1t/", "/img/1/"))

        return photos[:MAX_PHOTOS_PER_AD]

    def fetch_listing_detail(self, card: ListingCard) -> Optional[ListingDetail]:
        html_text = self.fetch_html(card.url)
        if not html_text:
            return None

        soup = BeautifulSoup(html_text, "html.parser")

        # Уточняем полный заголовок со страницы объявления (на карточке длинный заголовок иногда режется)
        h1 = soup.select_one("h1.nadpisdetail")
        if h1:
            full_title = normalize_inline(h1.get_text(" ", strip=True))
            if full_title:
                card.title = full_title

        popis_el = soup.select_one(".popisdetail")
        description = self._clean_description(popis_el) or card.snippet
        photos = self._extract_photos(soup, card)

        return ListingDetail(card=card, description=description, photos=photos)


# ---------------------------------------------------------------------------
# Форматирование и отправка в Telegram
# ---------------------------------------------------------------------------


def utf16_len(text: str) -> int:
    """Длина строки в UTF-16 code units (именно так Telegram считает лимит 1024 символа)."""
    return len(text.encode("utf-16-le")) // 2


def truncate_plain_text_utf16(text: str, max_utf16_units: int) -> str:
    if max_utf16_units <= 0 or not text:
        return ""
    if utf16_len(text) <= max_utf16_units:
        return text

    ellipsis = "..."
    budget = max(1, max_utf16_units - utf16_len(ellipsis))

    # Бинарный поиск максимального среза по символам Python, укладывающегося в UTF-16 бюджет
    lo, hi = 0, min(len(text), budget)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if utf16_len(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1

    cut = text[:lo].rstrip()
    # Аккуратно обрезаем по последнему пробелу/переносу, чтобы не рвать слово посередине
    last_space = max(cut.rfind(" "), cut.rfind("\n"))
    if last_space >= int(len(cut) * 0.75):
        cut = cut[:last_space].rstrip(" ,;:-•*")

    return cut + ellipsis


def build_telegram_caption(detail: ListingDetail) -> str:
    """
    Формирует безопасную HTML-подпись до 1024 символов (UTF-16).
    Обрезка описания выполняется ДО html.escape(), поэтому HTML-теги и сущности никогда не ломаются.
    """
    card = detail.card
    title_plain = f"[{card.market.badge}] {card.title}"
    meta_plain = f"💰 {card.price} | 📍 {card.city} | 📅 {card.date}"
    tags_plain = "\n".join(detail.tags)
    link_label = "Открыть объявление на Bazoš"
    footer_plain = f"🔗 {link_label}"

    header_html_lines = [
        f"<b>[{card.market.badge}] {html.escape(card.title)}</b>",
        f"💰 <b>{html.escape(card.price)}</b> | 📍 {html.escape(card.city)} | 📅 {html.escape(card.date)}",
    ]
    for tag in detail.tags:
        header_html_lines.append(html.escape(tag))
    header_html = "\n".join(header_html_lines)

    safe_url = html.escape(card.url, quote=True)
    footer_html = f'🔗 <a href="{safe_url}">{html.escape(link_label)}</a>'

    fixed_plain_parts = [title_plain, meta_plain]
    if tags_plain:
        fixed_plain_parts.append(tags_plain)
    fixed_plain = "\n".join(fixed_plain_parts) + "\n\n\n\n" + footer_plain

    available_for_desc = TELEGRAM_SAFE_UTF16_LIMIT - utf16_len(fixed_plain)
    desc_trimmed = truncate_plain_text_utf16(detail.description, max(80, available_for_desc))

    if desc_trimmed:
        return f"{header_html}\n\n{html.escape(desc_trimmed)}\n\n{footer_html}"
    return f"{header_html}\n\n{footer_html}"


class TelegramSender:
    def __init__(self, bot_token: str, chat_id: str, dry_run: bool = False) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = chat_id.strip()
        self.dry_run = dry_run
        self.session = requests.Session()

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _post(self, method: str, payload: dict) -> bool:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        for attempt in range(1, MAX_HTTP_RETRIES + 1):
            try:
                resp = self.session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                    except Exception:
                        pass
                    logger.warning("Telegram rate limit (429), ждём %d сек...", retry_after)
                    time.sleep(retry_after + 1)
                    continue

                if resp.ok:
                    data = resp.json()
                    if data.get("ok"):
                        return True

                logger.warning(
                    "Telegram %s вернул ошибку HTTP %d: %s",
                    method,
                    resp.status_code,
                    resp.text[:300],
                )
                # При клиентской ошибке 400 (например, битый URL картинки на стороне Bazoš) сразу идём в фоллбэк
                if 400 <= resp.status_code < 500:
                    return False
            except requests.RequestException as exc:
                logger.warning("Сетевая ошибка Telegram %s (попытка %d/%d): %s", method, attempt, MAX_HTTP_RETRIES, exc)

            if attempt < MAX_HTTP_RETRIES:
                time.sleep(2.0 * attempt)
        return False

    def send_listing(self, detail: ListingDetail) -> bool:
        caption = build_telegram_caption(detail)
        photos = detail.photos[:MAX_PHOTOS_PER_AD]

        if self.dry_run:
            method_preview = (
                "sendMediaGroup" if len(photos) >= 2 else ("sendPhoto" if len(photos) == 1 else "sendMessage")
            )
            logger.info(
                "[DRY-RUN] %s | %s | фото=%d | длина_подписи=%d UTF-16",
                detail.card.unique_key,
                method_preview,
                len(photos),
                utf16_len(BeautifulSoup(caption, "html.parser").get_text()),
            )
            print("-" * 72)
            print(f"METHOD: {method_preview}")
            print(f"PHOTOS ({len(photos)}): {photos}")
            print("CAPTION HTML:")
            print(caption)
            print("-" * 72)
            return True

        # 1) Если 2–3 фото — отправляем альбомом через sendMediaGroup
        if len(photos) >= 2:
            media = []
            for idx, photo_url in enumerate(photos):
                item: dict[str, str] = {"type": "photo", "media": photo_url}
                if idx == 0:
                    item["caption"] = caption
                    item["parse_mode"] = "HTML"
                media.append(item)
            if self._post("sendMediaGroup", {"chat_id": self.chat_id, "media": media}):
                return True
            logger.info("Фоллбэк с sendMediaGroup на sendPhoto для %s...", detail.card.unique_key)

        # 2) Если 1 фото (или не прошёл альбом из-за битого 2/3-го фото) — sendPhoto с главным фото
        if len(photos) >= 1:
            if self._post(
                "sendPhoto",
                {
                    "chat_id": self.chat_id,
                    "photo": photos[0],
                    "caption": caption,
                    "parse_mode": "HTML",
                },
            ):
                return True
            logger.info("Фоллбэк с sendPhoto на sendMessage для %s...", detail.card.unique_key)

        # 3) Если фото нет или отправка фото не удалась — надёжный фоллбэк на sendMessage
        return self._post(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
        )


# ---------------------------------------------------------------------------
# Режимы работы: --init, --test, --once, --loop
# ---------------------------------------------------------------------------


def run_init(scraper: BazosScraper, store: SeenStore) -> int:
    """Тихий первый прогон: записывает все текущие ID в seen.json без отправки в Telegram."""
    before_count = len(store)
    total_found = 0
    newly_added = 0

    for market in MARKETS:
        cards = scraper.fetch_market_feed(market)
        total_found += len(cards)
        market_added = 0
        for card in cards:
            if store.add(card, save=False):
                newly_added += 1
                market_added += 1
        logger.info(
            "[%s] Инициализация: найдено в ленте=%d, новых добавлено=%d",
            market.code.upper(),
            len(cards),
            market_added,
        )

    store.save()
    logger.info(
        "Готово (--init)! Проверено объявлений: %d | Добавлено новых ID: %d | Всего в seen.json: %d (было %d).",
        total_found,
        newly_added,
        len(store),
        before_count,
    )
    return 0


def run_test(scraper: BazosScraper, sender: TelegramSender) -> int:
    """Берёт по 1 свежему подходящему объявлению с CZ и SK и отправляет в Telegram БЕЗ записи в seen.json."""
    if not sender.dry_run and not sender.is_configured:
        logger.error("Не заданы BOT_TOKEN и/или CHAT_ID! Заполните .env (см. .env.example) или используйте --dry-run.")
        return 1

    sent_count = 0
    for market in MARKETS:
        cards = scraper.fetch_market_feed(market)
        # Сначала пробуем свежие обычные объявления от частников (не TOP), затем TOP как резерв
        ordered_cards = [c for c in cards if not c.is_top] + [c for c in cards if c.is_top]

        picked_detail: Optional[ListingDetail] = None
        for card in ordered_cards:
            title_reason = check_title_trash(card.title)
            if title_reason:
                continue

            detail = scraper.fetch_listing_detail(card)
            if not detail:
                continue

            full_reason = check_full_trash(detail.card.title, detail.description)
            if full_reason:
                logger.info("[%s] Пропуск в --test (%s): %s", market.code.upper(), full_reason, detail.card.title)
                continue

            detail.tags = extract_smart_tags(detail.card.title, detail.description)
            picked_detail = detail
            break

        if not picked_detail:
            logger.warning("[%s] Не удалось найти подходящее объявление для теста.", market.code.upper())
            continue

        logger.info(
            "[%s] Отправка тестового объявления (без записи в seen.json): %s (%s)",
            market.code.upper(),
            picked_detail.card.title,
            picked_detail.card.url,
        )
        if sender.send_listing(picked_detail):
            sent_count += 1
        else:
            logger.error("[%s] Ошибка отправки тестового объявления в Telegram.", market.code.upper())

    logger.info("Тест (--test) завершён: успешно отправлено %d объявлений. Файл seen.json не изменялся.", sent_count)
    return 0 if sent_count > 0 else 1


def run_cycle(scraper: BazosScraper, store: SeenStore, sender: TelegramSender) -> None:
    """Один рабочий цикл мониторинга по CZ и SK."""
    if not sender.dry_run and not sender.is_configured:
        raise RuntimeError("Не заданы BOT_TOKEN и/или CHAT_ID в окружении или .env файле.")

    total_scanned = 0
    skipped_seen = 0
    filtered_title = 0
    filtered_detail = 0
    sent_ok = 0

    for market in MARKETS:
        cards = scraper.fetch_market_feed(market)
        total_scanned += len(cards)

        # Собираем только новые карточки; идём от более старых к самым свежим, чтобы новейшие были внизу чата
        unseen_cards = [c for c in cards if not store.is_seen(c)]
        skipped_seen += len(cards) - len(unseen_cards)

        for card in reversed(unseen_cards):
            title_reason = check_title_trash(card.title)
            if title_reason:
                filtered_title += 1
                logger.info("[%s] Отсеяно по заголовку [%s]: %s", market.code.upper(), title_reason, card.title)
                if not sender.dry_run:
                    store.add(card, save=True)
                continue

            detail = scraper.fetch_listing_detail(card)
            if not detail:
                logger.warning("[%s] Не удалось загрузить карточку %s, повторим в следующем цикле.", market.code.upper(), card.url)
                continue

            # Повторно проверяем полный заголовок со страницы карточки + полный текст
            recheck_title = check_title_trash(detail.card.title)
            full_reason = recheck_title or check_full_trash(detail.card.title, detail.description)
            if full_reason:
                filtered_detail += 1
                logger.info("[%s] Отсеяно фильтром [%s]: %s", market.code.upper(), full_reason, detail.card.title)
                if not sender.dry_run:
                    store.add(detail.card, save=True)
                continue

            detail.tags = extract_smart_tags(detail.card.title, detail.description)
            if sender.send_listing(detail):
                sent_ok += 1
                logger.info(
                    "[%s] Отправлено в Telegram: %s | %s | фото=%d",
                    market.code.upper(),
                    detail.card.title,
                    detail.card.price,
                    len(detail.photos),
                )
                if not sender.dry_run:
                    store.add(detail.card, save=True)
                    time.sleep(random.uniform(0.8, 1.5))  # Мягкая пауза между сообщениями в Telegram
            else:
                logger.error(
                    "[%s] Не удалось отправить %s в Telegram — ID НЕ записан в seen.json (будет повтор).",
                    market.code.upper(),
                    detail.card.unique_key,
                )

    logger.info(
        "Итог прохода: в ленте=%d | уже в seen=%d | отсев(заголовок)=%d | отсев(текст)=%d | отправлено=%d | seen.json=%d",
        total_scanned,
        skipped_seen,
        filtered_title,
        filtered_detail,
        sent_ok,
        len(store),
    )


# ---------------------------------------------------------------------------
# CLI точка входа
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Мониторинг свежих игровых ПК на Bazoš.cz (Прага) и Bazoš.sk (Братислава) с отправкой в Telegram."
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--init",
        action="store_true",
        help="Тихий первый прогон: собрать все текущие объявления в seen.json без отправки в Telegram.",
    )
    mode_group.add_argument(
        "--test",
        action="store_true",
        help="Отправить 2 реальных свежих объявления (по 1 с CZ и SK) в Telegram без записи в seen.json.",
    )
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="Один полный проход по CZ и SK и выход (оптимально для GitHub Actions / cron).",
    )
    mode_group.add_argument(
        "--loop",
        action="store_true",
        help="Бесконечный локальный цикл с паузой 5–8 минут (300–480 сек).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Сухой прогон без реальных запросов к Telegram API и без изменения seen.json.",
    )
    parser.add_argument(
        "--seen-file",
        type=Path,
        default=DEFAULT_SEEN_PATH,
        help=f"Путь к файлу seen.json (по умолчанию: {DEFAULT_SEEN_PATH.name}).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    setup_logging()
    load_dotenv(BASE_DIR / ".env")
    args = parse_args(argv)

    bot_token = os.getenv("BOT_TOKEN", "")
    chat_id = os.getenv("CHAT_ID", "")

    scraper = BazosScraper()
    store = SeenStore(path=args.seen_file)
    sender = TelegramSender(bot_token=bot_token, chat_id=chat_id, dry_run=args.dry_run)

    if args.init:
        return run_init(scraper, store)

    if args.test:
        return run_test(scraper, sender)

    if args.once:
        try:
            run_cycle(scraper, store, sender)
            return 0
        except Exception as exc:
            logger.error("Критическая ошибка в режиме --once: %s", exc)
            return 1

    if args.loop:
        if not sender.dry_run and not sender.is_configured:
            logger.error("Не заданы BOT_TOKEN и/или CHAT_ID! Заполните .env перед запуском --loop.")
            return 1

        logger.info("Запущен бесконечный мониторинг (--loop). Пауза между циклами: 5–8 минут. Нажмите Ctrl+C для выхода.")
        try:
            while True:
                try:
                    run_cycle(scraper, store, sender)
                except Exception as exc:
                    logger.exception("Ошибка во время цикла мониторинга (продолжаем работу): %s", exc)

                sleep_sec = random.randint(*LOOP_INTERVAL_RANGE)
                mins, secs = divmod(sleep_sec, 60)
                logger.info("Следующая проверка через %d мин %02d сек (%d сек)...", mins, secs, sleep_sec)
                time.sleep(sleep_sec)
        except KeyboardInterrupt:
            logger.info("Мониторинг остановлен пользователем (Ctrl+C).")
            return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
