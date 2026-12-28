#!/usr/bin/env python3
"""
Турбо-мониторинг игровых ПК на Bazoš (CZ/SK) с архитектурой Recall-First,
отслеживанием снижения цен, 3 уровнями приоритетов Telegram и защитой 24/7 для GitHub Actions.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
import random
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

try:
    from dotenv import load_dotenv
except ImportError:  # Резерв, если python-dotenv не установлен в окружении
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False


# ---------------------------------------------------------------------------
# Переключатели поведения и глобальные константы
# ---------------------------------------------------------------------------

WAKE_ON_TOP = True       # Tier 1 (🚨 ТОП-ЛОТ) всегда со звуком, даже ночью
SILENT_LOW_TIER = True   # Tier 3 (🟡 ПРОВЕРЬ) всегда без звука (disable_notification=True)
EUR_TO_CZK_RATE = 25     # Примерный курс пересчёта: 1 € ≈ 25 Kč

PRAGUE_TZ = ZoneInfo("Europe/Prague")

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SEEN_IDS_PATH = BASE_DIR / "seen_ids.json"
LEGACY_SEEN_PATH = BASE_DIR / "seen.json"
DEFAULT_META_PATH = BASE_DIR / "meta.json"

MAX_SEEN_IDS = 5000
MAX_PHOTOS_PER_AD = 3
CAPTION_UTF16_LIMIT = 940  # Строгий потолок UTF-16 ДО html.escape() (лимит Telegram = 1024)
MAX_SEND_FAIL_RETRIES = 3

# Тайминги турбо-цикла и антибана
TURBO_BASE_SLEEP_SEC = 55.0
TURBO_JITTER_RANGE = (-7.0, 10.0)   # Итого ~48–65 сек между кругами
POLITE_DELAY_RANGE = (0.8, 2.0)     # Пауза между запросами к страницам и карточкам Bazoš
REQUEST_TIMEOUT = (10, 20)
BACKOFF_STEPS_SEC = (30, 60, 120)
MIN_HTML_BYTES = 2000

# Health-алерт в Telegram
HEALTH_ALERT_FAIL_STREAK = 4
HEALTH_ALERT_COOLDOWN_SEC = 3 * 3600  # Не чаще 1 раза в 3 часа

# Свежесть объявлений
NEW_AD_MAX_AGE_DAYS = 1
PRICE_DROP_MAX_AGE_DAYS = 7

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_2) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]


@dataclass(frozen=True)
class MarketConfig:
    code: str          # "CZ" | "SK"
    badge: str         # "CZ 🇨🇿" | "SK 🇸🇰"
    currency: str      # "Kč" | "€"
    base_url: str
    feed_url: str
    hlokalita: str
    humkreis: str
    min_price: int
    max_price: int
    drop_threshold: int


MARKETS: tuple[MarketConfig, ...] = (
    MarketConfig(
        code="CZ",
        badge="CZ 🇨🇿",
        currency="Kč",
        base_url="https://pc.bazos.cz",
        feed_url="https://pc.bazos.cz/pc/?hledat=&hlokalita=11000&humkreis=35&cenaod=&cenado=&Submit=Hledat&kitx=ano",
        hlokalita="11000",
        humkreis="35",
        min_price=12000,
        max_price=28500,
        drop_threshold=1500,
    ),
    MarketConfig(
        code="SK",
        badge="SK 🇸🇰",
        currency="€",
        base_url="https://pc.bazos.sk",
        feed_url="https://pc.bazos.sk/pc/?hledat=&hlokalita=81101&humkreis=35&cenaod=&cenado=&Submit=Hledat&kitx=ano",
        hlokalita="81101",
        humkreis="35",
        min_price=480,
        max_price=1150,
        drop_threshold=50,
    ),
)

MARKET_BY_CODE: dict[str, MarketConfig] = {m.code: m for m in MARKETS}


# ---------------------------------------------------------------------------
# Структуры данных
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedPrice:
    raw: str
    amount: Optional[int]
    is_negotiable: bool


@dataclass(frozen=True)
class ParsedDate:
    display: str
    age_days: Optional[int]
    unparsed: bool


@dataclass
class ListingCard:
    market: MarketConfig
    ad_id: str
    title: str
    url: str
    price: ParsedPrice
    city: str
    date: ParsedDate
    views: Optional[int] = None
    is_top: bool = False
    snippet: str = ""
    thumb_url: Optional[str] = None

    @property
    def unique_key(self) -> str:
        return f"{self.market.code}:{self.ad_id}"


@dataclass
class AnalysisResult:
    keep: bool
    drop_reason: Optional[str] = None
    tier: int = 2
    tier_label: str = "🟢 НОВЫЙ ПК"
    signals: list[str] = field(default_factory=list)
    nuances: list[str] = field(default_factory=list)
    is_reseller: bool = False
    is_low_info: bool = False
    is_maybe_part: bool = False
    has_top_hardware: bool = False


@dataclass
class ListingCandidate:
    card: ListingCard
    trigger: str  # "new" | "retry" | "into_budget" | "price_drop"
    old_price: Optional[int] = None
    new_price: Optional[int] = None


@dataclass
class ListingDetail:
    card: ListingCard
    description: str
    photos: list[str] = field(default_factory=list)
    analysis: AnalysisResult = field(default_factory=lambda: AnalysisResult(keep=True))
    trigger: str = "new"
    old_price: Optional[int] = None
    new_price: Optional[int] = None


# ---------------------------------------------------------------------------
# Логирование и сигналы завершения
# ---------------------------------------------------------------------------

logger = logging.getLogger("bazos_monitor")
_STOP_REQUESTED = False


def _handle_stop_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    logger.info("Получен сигнал завершения (%s) — корректно завершаем текущий шаг и сохраняем состояние.", signum)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def load_local_env(env_path: Path) -> None:
    """Загружает .env через python-dotenv или встроенный парсер."""
    if load_dotenv(env_path):
        return
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception as exc:
        logger.warning("Не удалось прочитать .env (%s): %s", env_path, exc)


# ---------------------------------------------------------------------------
# Атомарное хранилище meta.json и seen_ids.json (с миграцией seen.json)
# ---------------------------------------------------------------------------


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)


class MetaStore:
    def __init__(self, path: Path = DEFAULT_META_PATH) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "last_health_alert_ts": 0,
            "fail_streaks": {"CZ": 0, "SK": 0},
            "migrated_seen_json": False,
        }
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                if not isinstance(self.data.get("fail_streaks"), dict):
                    self.data["fail_streaks"] = {"CZ": 0, "SK": 0}
        except Exception as exc:
            logger.warning("Ошибка чтения %s (%s) — используем значения по умолчанию.", self.path, exc)

    def save(self) -> None:
        atomic_write_json(self.path, self.data)

    def get_fail_streak(self, market_code: str) -> int:
        return int(self.data.setdefault("fail_streaks", {}).get(market_code.upper(), 0))

    def set_fail_streak(self, market_code: str, value: int, save: bool = True) -> None:
        self.data.setdefault("fail_streaks", {})[market_code.upper()] = max(0, int(value))
        if save:
            self.save()

    @property
    def last_health_alert_ts(self) -> int:
        return int(self.data.get("last_health_alert_ts", 0) or 0)

    def set_last_health_alert_ts(self, ts: int, save: bool = True) -> None:
        self.data["last_health_alert_ts"] = int(ts)
        if save:
            self.save()


def normalize_state_key(raw_key: str) -> str:
    key = str(raw_key).strip()
    if ":" in key:
        prefix, rest = key.split(":", 1)
        if prefix.upper() in ("CZ", "SK"):
            return f"{prefix.upper()}:{rest.strip()}"
    return key


class SeenStore:
    """
    Хранит словарь просмотренных объявлений в seen_ids.json (до 5 000 свежих по last_seen).
    Автоматически мигрирует старый список seen.json при первом запуске.
    """

    def __init__(
        self,
        path: Path = DEFAULT_SEEN_IDS_PATH,
        legacy_path: Optional[Path] = LEGACY_SEEN_PATH,
        meta: Optional[MetaStore] = None,
        max_items: int = MAX_SEEN_IDS,
        persist_migration: bool = True,
    ) -> None:
        self.path = path
        self.legacy_path = legacy_path
        self.meta = meta
        self.max_items = max_items
        self._records: dict[str, dict[str, Any]] = {}
        self.load(persist_migration=persist_migration)

    @staticmethod
    def _coerce_record(val: Any, fallback_ts: int) -> dict[str, Any]:
        if not isinstance(val, dict):
            return {
                "last_price": None,
                "sent": True,
                "sent_price": None,
                "fail_count": 0,
                "first_seen": fallback_ts,
                "last_seen": fallback_ts,
            }
        first_seen = int(val.get("first_seen") or fallback_ts)
        last_seen = int(val.get("last_seen") or first_seen)
        last_price = val.get("last_price")
        sent_price = val.get("sent_price")
        return {
            "last_price": int(last_price) if isinstance(last_price, (int, float)) else None,
            "sent": bool(val.get("sent", False)),
            "sent_price": int(sent_price) if isinstance(sent_price, (int, float)) else None,
            "fail_count": int(val.get("fail_count", 0) or 0),
            "first_seen": first_seen,
            "last_seen": last_seen,
        }

    def load(self, persist_migration: bool = True) -> None:
        now_ts = int(time.time())
        self._records = {}

        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        nk = normalize_state_key(k)
                        if nk:
                            self._records[nk] = self._coerce_record(v, now_ts)
                elif isinstance(raw, list):
                    for item in raw:
                        nk = normalize_state_key(str(item))
                        if nk:
                            self._records[nk] = self._coerce_record(None, now_ts)
            except Exception as exc:
                logger.error("Не удалось прочитать %s (%s) — база в памяти не перезаписана.", self.path, exc)

        # Бесшовная миграция старого seen.json
        already_migrated = bool(self.meta and self.meta.data.get("migrated_seen_json"))
        should_check_legacy = (
            self.legacy_path is not None
            and self.legacy_path.exists()
            and (not already_migrated or not self._records)
        )
        if should_check_legacy and self.legacy_path is not None:
            migrated_count = self.migrate_legacy_file(self.legacy_path, now_ts=now_ts, save=persist_migration)
            if self.meta and persist_migration:
                self.meta.data["migrated_seen_json"] = True
                self.meta.save()
            if migrated_count > 0:
                logger.info(
                    "Мигрировано %d ID из старого %s в %s (sent=true).",
                    migrated_count,
                    self.legacy_path.name,
                    self.path.name,
                )

    def migrate_legacy_file(self, legacy_path: Path, now_ts: Optional[int] = None, save: bool = True) -> int:
        ts = int(now_ts if now_ts is not None else time.time())
        try:
            raw = json.loads(legacy_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Не удалось прочитать старый %s для миграции: %s", legacy_path, exc)
            return 0

        added = 0
        items: list[str] = []
        if isinstance(raw, list):
            items = [str(x) for x in raw]
        elif isinstance(raw, dict):
            items = [str(k) for k in raw.keys()]

        for idx, raw_id in enumerate(items):
            nk = normalize_state_key(raw_id)
            if not nk:
                continue
            bare = nk.split(":", 1)[1] if ":" in nk else nk
            if nk in self._records or bare in self._records:
                continue
            # Сохраняем относительный порядок при обрезке по last_seen
            item_ts = ts - (len(items) - idx)
            self._records[nk] = {
                "last_price": None,
                "sent": True,
                "sent_price": None,
                "fail_count": 0,
                "first_seen": item_ts,
                "last_seen": item_ts,
            }
            added += 1

        self._trim()
        if added > 0 and save:
            self.save()
        return added

    def __len__(self) -> int:
        return len(self._records)

    def _find_existing_key(self, market_code: str, ad_id: str) -> Optional[str]:
        m_up = market_code.upper()
        m_lo = market_code.lower()
        candidates = (f"{m_up}:{ad_id}", f"{m_lo}:{ad_id}", str(ad_id))
        for cand in candidates:
            if cand in self._records:
                return cand
        return None

    def get(self, market_code: str, ad_id: str) -> Optional[dict[str, Any]]:
        found_key = self._find_existing_key(market_code, ad_id)
        if found_key is None:
            return None
        canonical = f"{market_code.upper()}:{ad_id}"
        rec = self._records[found_key]
        if found_key != canonical:
            del self._records[found_key]
            self._records[canonical] = rec
        return rec

    def upsert(
        self,
        market_code: str,
        ad_id: str,
        *,
        last_price: Optional[int],
        sent: bool,
        sent_price: Optional[int],
        fail_count: int = 0,
        now_ts: Optional[int] = None,
        save: bool = False,
    ) -> dict[str, Any]:
        ts = int(now_ts if now_ts is not None else time.time())
        existing = self.get(market_code, ad_id)
        first_seen = int(existing["first_seen"]) if existing else ts
        canonical = f"{market_code.upper()}:{ad_id}"
        rec = {
            "last_price": last_price,
            "sent": bool(sent),
            "sent_price": sent_price,
            "fail_count": int(fail_count),
            "first_seen": first_seen,
            "last_seen": ts,
        }
        self._records[canonical] = rec
        self._trim()
        if save:
            self.save()
        return rec

    def touch(
        self,
        market_code: str,
        ad_id: str,
        *,
        last_price: Optional[int] = None,
        update_price: bool = False,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        rec = self.get(market_code, ad_id)
        if rec is None:
            return None
        rec["last_seen"] = int(now_ts if now_ts is not None else time.time())
        if update_price:
            rec["last_price"] = last_price
        return rec

    def _trim(self) -> None:
        if len(self._records) <= self.max_items:
            return
        sorted_items = sorted(
            self._records.items(),
            key=lambda kv: (int(kv[1].get("last_seen", 0)), kv[0]),
            reverse=True,
        )
        self._records = dict(sorted_items[: self.max_items])

    def save(self) -> None:
        self._trim()
        atomic_write_json(self.path, self._records)


# ---------------------------------------------------------------------------
# Парсинг цен, дат и просмотров
# ---------------------------------------------------------------------------

_WHITESPACE_RE = re.compile(r"[\xa0\u200b\u2009\u202f\t ]+")

_NEGOTIABLE_WORDS = (
    "dohodou",
    "nabídněte",
    "nabidnete",
    "ponúknite",
    "ponuknite",
    "v textu",
    "v texte",
    "zdarma",
)

_PLACEHOLDER_EXACT_PRICES = frozenset({111, 123, 222, 1111, 1234})


def normalize_inline(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def parse_price(raw_price: str, market_code: Optional[str] = None) -> ParsedPrice:
    """
    Умный парсер цен Bazoš CZ/SK:
    - Различает разделители тысяч (24.500 Kč, 1 050 €) и копейки (799,99 €).
    - Понимает чешскую/словацкую запись 19 990,- Kč.
    - Заглушки строго разделены по валютам:
        * CZ (Kč): <= 50 Kč и шаблонные 111/123/222/1111/1234
        * SK (€):  <= 5 €  и шаблонные 111/123/222/1111/1234 (10 €, 15 €, 50 €, 100 € — реальные дешёвые товары!)
    """
    clean_raw = normalize_inline(raw_price or "")
    if not clean_raw:
        return ParsedPrice(raw="Dohodou", amount=None, is_negotiable=True)

    lower = clean_raw.lower()
    if any(word in lower for word in _NEGOTIABLE_WORDS):
        return ParsedPrice(raw=clean_raw, amount=None, is_negotiable=True)

    # Убираем валюту и хвост ",-"
    stripped = re.sub(r"(?:kč|kc|czk|eur|€)", " ", lower, flags=re.IGNORECASE)
    stripped = re.sub(r"[.,]\s*[-–—]+\s*$", "", stripped.strip())
    stripped = stripped.strip()

    num_match = re.search(r"\d[\d\s.,]*", stripped)
    if not num_match:
        return ParsedPrice(raw=clean_raw, amount=None, is_negotiable=True)

    token = re.sub(r"\s+", "", num_match.group(0)).strip(".,")
    if not token:
        return ParsedPrice(raw=clean_raw, amount=None, is_negotiable=True)

    # Если в конце [.,] и ровно 1–2 цифры (например 799,99 или 1.050,50) — это дробная часть
    dec_match = re.search(r"^(.*)[.,](\d{1,2})$", token)
    try:
        if dec_match:
            int_part = re.sub(r"[.,]", "", dec_match.group(1)) or "0"
            dec_part = dec_match.group(2)
            value = int(round(float(f"{int_part}.{dec_part}")))
        else:
            digits_only = re.sub(r"[.,]", "", token)
            value = int(digits_only)
    except ValueError:
        return ParsedPrice(raw=clean_raw, amount=None, is_negotiable=True)

    is_sk = (market_code is not None and market_code.upper() == "SK") or bool(
        re.search(r"(?:eur|€)", lower, flags=re.IGNORECASE)
    )
    max_small_placeholder = 5 if is_sk else 50
    if value <= max_small_placeholder or value in _PLACEHOLDER_EXACT_PRICES:
        return ParsedPrice(raw=clean_raw, amount=None, is_negotiable=True)

    return ParsedPrice(raw=clean_raw, amount=value, is_negotiable=False)


def format_price_with_conversion(price: ParsedPrice, market: MarketConfig) -> str:
    if price.is_negotiable or price.amount is None:
        return price.raw or "Dohodou"

    if market.code == "CZ":
        approx_eur = int(round(price.amount / EUR_TO_CZK_RATE))
        eur_fmt = f"{approx_eur:,}".replace(",", " ")
        return f"{price.raw} (~{eur_fmt} €)"
    else:
        approx_czk = int(round(price.amount * EUR_TO_CZK_RATE / 100.0) * 100)
        czk_fmt = f"{approx_czk:,}".replace(",", " ")
        return f"{price.raw} (~{czk_fmt} Kč)"


def format_amount_currency(amount: int, market: MarketConfig) -> str:
    grouped = f"{amount:,}".replace(",", " ")
    return f"{grouped} {market.currency}"


def parse_listing_date(raw_meta: str, now_prague: Optional[dt.datetime] = None) -> ParsedDate:
    """
    Парсит дату объявления ([DD.MM. YYYY], dnes, včera) по часовому поясу Europe/Prague.
    При нераспознанной дате НЕ отбрасывает объявление, а возвращает unparsed=True.
    """
    ref_dt = now_prague.astimezone(PRAGUE_TZ) if now_prague else dt.datetime.now(PRAGUE_TZ)
    today = ref_dt.date()
    clean = normalize_inline(raw_meta or "")
    lower = clean.lower()

    if "dnes" in lower:
        return ParsedDate(display=today.strftime("%d.%m.%Y"), age_days=0, unparsed=False)
    if "včera" in lower or "vcera" in lower:
        yest = today - dt.timedelta(days=1)
        return ParsedDate(display=yest.strftime("%d.%m.%Y"), age_days=1, unparsed=False)

    # Стандартный формат Bazoš: - TOP - [28.12. 2026] или [5.1. 2027]
    bracket_match = re.search(r"\[([^\]]+)\]", clean)
    candidate = bracket_match.group(1) if bracket_match else clean

    d_match = re.search(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", candidate)
    if d_match:
        day, month, year = int(d_match.group(1)), int(d_match.group(2)), int(d_match.group(3))
        try:
            parsed_d = dt.date(year, month, day)
            age = max(0, (today - parsed_d).days)
            return ParsedDate(display=f"{day:02d}.{month:02d}.{year}", age_days=age, unparsed=False)
        except ValueError:
            pass

    fallback_label = clean.strip(" -") or "неизвестно"
    return ParsedDate(display=fallback_label, age_days=None, unparsed=True)


def parse_views(raw_views: str) -> Optional[int]:
    if not raw_views:
        return None
    cleaned = normalize_inline(raw_views)
    m = re.search(r"(\d[\d\s]*)", cleaned)
    if not m:
        return None
    digits = re.sub(r"\s+", "", m.group(1))
    return int(digits) if digits.isdigit() else None


# ---------------------------------------------------------------------------
# Фильтрация Recall-First, умные сигналы и 3 уровня приоритетов
# ---------------------------------------------------------------------------

# 4.1 Скупка / поиск (только заголовок, если нет prodám / predám)
_WANTED_TITLE_RE = re.compile(
    r"\b(?:koup[íi]m|k[úu]pim|sh[áa]n[íi]m|hled[áa]m|hľad[áa]m|hlad[áa]m|popt[áa]v[áa]m)\b",
    re.IGNORECASE,
)
_SELLING_TITLE_RE = re.compile(r"\b(?:prod[áa]m|pred[áa]m)\b", re.IGNORECASE)

# 4.2 Явный не-ПК в заголовке
_NON_PC_TITLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("notebook", re.compile(r"\b(?:notebook\w*|laptop\w*)\b", re.IGNORECASE)),
    ("macbook", re.compile(r"\bmac\s*book\w*\b", re.IGNORECASE)),
    ("imac", re.compile(r"\bimac\w*\b", re.IGNORECASE)),
    ("mac mini", re.compile(r"\bmac\s+mini\b", re.IGNORECASE)),
    ("mac studio", re.compile(r"\bmac\s+studio\b", re.IGNORECASE)),
    ("ps5", re.compile(r"\bps\s*5\b", re.IGNORECASE)),
    ("ps4", re.compile(r"\bps\s*4\b", re.IGNORECASE)),
    ("xbox", re.compile(r"\bxbox\w*\b", re.IGNORECASE)),
    ("nintendo", re.compile(r"\bnintendo\w*\b", re.IGNORECASE)),
    ("steam deck", re.compile(r"\bsteam\s*deck\w*\b", re.IGNORECASE)),
    ("steam frame", re.compile(r"\bsteam\s*frame\w*\b", re.IGNORECASE)),
    ("meta quest", re.compile(r"\bmeta\s*quest\w*\b", re.IGNORECASE)),
    ("oculus", re.compile(r"\boculus\w*\b", re.IGNORECASE)),
    ("vr headset", re.compile(r"\bvr\s*(?:headset\w*|br[ýy]le|okuliare)\b", re.IGNORECASE)),
    ("valve index", re.compile(r"\bvalve\s*index\b", re.IGNORECASE)),
    ("pico 4", re.compile(r"\bpico\s*4\b", re.IGNORECASE)),
    ("htc vive", re.compile(r"\bhtc\s*vive\b", re.IGNORECASE)),
    ("пустой корпус", re.compile(r"\b(?:pouze|jen|pr[áa]zdn[áa]|iba|pr[áa]zdna)\s+(?:pc\s+)?(?:skř[íi][ňn]|skrinka)\b", re.IGNORECASE)),
    ("all-in-one", re.compile(r"\b(?:all[\s\-]+in[\s\-]+one|vše\s+v\s+jednom)\b", re.IGNORECASE)),
    ("intel nuc", re.compile(r"\b(?:intel\s+nuc|nuc)\b", re.IGNORECASE)),
    ("mini pc", re.compile(r"\bmini[\s\-]*pc\b", re.IGNORECASE)),
    ("rack", re.compile(r"\brack\w*\b", re.IGNORECASE)),
    ("server", re.compile(r"\bserver\w*\b", re.IGNORECASE)),
    (
        "термопаста/мелочёвка",
        re.compile(
            r"(?:"
            r"thermal\s+compound"
            r"|thermal\s+paste"
            r"|\bteplovodiv\w*"
            r"|\bpast[auy]\b"
            r"|\bmx[\s\-]*[46]\b"
            r"|\bchladi[čc]\w*\b"
            r"|\bventil[áa]tor\w*\b"
            r"|\bv[ěe]tr[áa]k\w*\b"
            r"|\bk[áa]bel\w*\b"
            r"|\badapt[ée]r\w*\b"
            r"|\bredukc(?:[eií]\w*|i[au])\b"
            r"|\bpodložk[auy]\b"
            r"|\bbrašn[auy]\b"
            r"|\bbatoh\w*\b"
            r"|\bst[ůuô]l\b"
            r"|\bžidl[eií]\b"
            r"|\bstoličk[auy]\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)

# Слова о настольном ПК / обмене, которые спасают заголовок от бана по не-ПК словам
_DESKTOP_RESCUE_TITLE_RE = re.compile(
    r"(?:"
    r"\bhern[íiýy]\s*pc\b"
    r"|\bgaming\s*pc\b"
    r"|\bpc\s+sestav\w*\b"
    r"|\bpc\s+zostav\w*\b"
    r"|\bpočítač\w*\b"
    r"|\bpocitac\w*\b"
    r"|\bdesktop\w*\b"
    r"|\bvym[ěe]n[íi]m\s+za\b"
    r"|\bv[ýy]m[ěe]na\s+za\b"
    r")",
    re.IGNORECASE,
)

# Обязательный контекст ПК для объявлений "❓ мало инфы" (когда нет карты из белого списка)
_EXPLICIT_PC_CONTEXT_RE = re.compile(
    r"(?:\bpc\b|alzapc|gamingpc|hern[íiýy]pc|\bpočítač\w*\b|\bpocitac\w*\b|\bsestav\w*\b|\bzostav\w*\b|\bdesktop\w*\b|\bhern[íiýy]\w*\b|\bgaming\w*\b)",
    re.IGNORECASE,
)

# Распродажа комплектующих россыпью (НЕ трогает "složeno z kvalitních komponent" / "postavený z kvalitních komponent")
_PARTS_LIQUIDATION_RE = re.compile(
    r"(?:"
    r"\b(?:prod[áa]m|pred[áa]m)\s+(?:(?:n[ěe]kolik|nieko[ľl]ko|p[áa]r|r[ůu]zn\w+|r[ôo]zn\w+|kvalitn\w+|starš\w+|zbyl\w+)\s+)*(?:pc\s+)?komponent\w*"
    r"|\brozprod[áa]m\b"
    r"|\brozpred[áa]m\b"
    r"|\brozprodej\b"
    r"|\brozpredaj\b"
    r"|\bna\s+n[áa]hradn[íié]\s+(?:d[íi]ly|diely)\b"
    r"|\bna\s+(?:d[íi]ly|diely)\b"
    r"|\b(?:prodej|predaj)\s+(?:pc\s+)?komponent\w*\b"
    r")",
    re.IGNORECASE,
)

# Для подсчёта нескольких отдельных цен в распродажах без карты из белого списка
_ORIG_OR_DISCOUNT_PRICE_STRIP_RE = re.compile(
    r"\b(?:p[ůu]vodn[íi]|p[ôo]vodn[áa]|pořizovac[íi]|n[áa]kupn[íi]|sleva|z[ľl]ava|doplatek|příplatek)\b[^.!?\n]{0,35}?\d[\d\s.,]*\s*(?:,-)?\s*(?:kč|kc|czk|€|eur)\b",
    re.IGNORECASE,
)
_PER_UNIT_PRICE_RE = re.compile(
    r"\b\d[\d\s.,]*\s*(?:,-)?\s*(?:kč|kc|czk|€|eur)\s*/\s*(?:ks|kus\w*)\b",
    re.IGNORECASE,
)
_PRICE_MENTION_RE = re.compile(
    r"\b\d{1,3}(?:[ .]\d{3}|\d{1,4})\s*(?:,-)?\s*(?:kč|kc|czk|€|eur)(?:\s*/\s*(?:ks|kus\w*))?(?!\w)",
    re.IGNORECASE,
)

# 4.3 Отдельная комплектующая в заголовке
_ANY_PC_WORD_TITLE_RE = re.compile(
    r"(?:\bpc\b|alzapc|gamingpc|hern[íiýy]pc|\bpočítač\w*\b|\bpocitac\w*\b|\bsestav\w*\b|\bzostav\w*\b|\bbedn[auy]\b)",
    re.IGNORECASE,
)
# Предлог перед PC ("RAM do PC", "Monitor k PC", "Zdroj pro PC") — повод пометить "возможно деталь", а не считать полноценным ПК без пометки
_PREPOSITION_PC_ONLY_RE = re.compile(
    r"\b(?:do|pro|pre|k|ku|na)\s+(?:stoln[íiý]ho?\s+)?(?:pc|počítač\w*|pocitac\w*)\b",
    re.IGNORECASE,
)

_PART_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("RAM", re.compile(r"(?:\bram\b|operačn[íi]\s+pam[ěe][ťt]|pam[äa][ťt]\s+ram|\bddr[345]\b|\bsodimm\b)", re.IGNORECASE)),
    ("SSD/HDD", re.compile(r"(?:\bssd\b|\bhdd\b|\bnvme\b|pevn[ýy]\s+disk)", re.IGNORECASE)),
    ("GPU", re.compile(r"(?:grafick[áaúu]\s+kart\w*|\bgpu\b)", re.IGNORECASE)),
    ("CPU", re.compile(r"(?:\bprocesor\w*\b)", re.IGNORECASE)),
    ("PSU", re.compile(r"(?:\bzdroj\b|\bpsu\b)", re.IGNORECASE)),
    ("Monitor", re.compile(r"(?:\bmonitor\w*\b)", re.IGNORECASE)),
    ("Motherboard", re.compile(r"(?:z[áa]kladn[íi]\s+desk\w*|matičn[áa]\s+dosk\w*|\bmotherboard\b|\bmainboard\b)", re.IGNORECASE)),
    ("Case", re.compile(r"(?:\bskř[íi][ňn]\w*\b|\bskrink[auy]\b)", re.IGNORECASE)),
    ("Peripherals", re.compile(r"(?:\bkl[áa]vesnic\w*\b|\bmyš\w*\b|\bsluch[áa]tk\w*\b|\bsl[úu]chadl\w*\b)", re.IGNORECASE)),
)

# Признаки полноценного набора железа в заголовке без слова "PC" (например "5600X / RTX 3070 / 32GB RAM / 1TB SSD")
_TITLE_HAS_CPU_MODEL_RE = re.compile(
    r"\b(?:ryzen|r[579]\s*\d{4}|i[3579][\s\-]*\d{4,5}|[3579]\d00x?(?:3d|f)?|ultra\s*[579])\b",
    re.IGNORECASE,
)
_TITLE_HAS_GPU_MODEL_RE = re.compile(
    r"\b(?:rtx[\s\-]*\d{4}|gtx[\s\-]*\d{3,4}|rx[\s\-]*\d{3,4}|arc[\s\-]*[ab]\d{3})\b",
    re.IGNORECASE,
)

# 4.4 Древний офисный хлам в заголовке (спасается наличием современного железа в title + desc)
_ANCIENT_TITLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DDR3", re.compile(r"\bddr3\w*\b", re.IGNORECASE)),
    ("Core 2", re.compile(r"\bcore\s*2\b", re.IGNORECASE)),
    ("OptiPlex", re.compile(r"\boptiplex\w*\b", re.IGNORECASE)),
    ("ThinkCentre", re.compile(r"\bthinkcentre\w*\b", re.IGNORECASE)),
    ("EliteDesk", re.compile(r"\belitedesk\w*\b", re.IGNORECASE)),
    ("ProDesk", re.compile(r"\bprodesk\w*\b", re.IGNORECASE)),
    ("Xeon", re.compile(r"\bxeon\w*\b", re.IGNORECASE)),
    ("старая GTX", re.compile(r"\bgtx[\s\-]*(?:[679]\d0|1050)(?:[\s\-]*ti)?\b", re.IGNORECASE)),
    ("старая RX", re.compile(r"\brx[\s\-]*(?:470|480|550|560|570)\b", re.IGNORECASE)),
)

_MODERN_RESCUE_RE = re.compile(
    r"(?:"
    r"\brtx(?:[\s\-]*[345]\d{3})?\b"
    r"|\brx[\s\-]*(?:6[789]\d0|7[789]00|90[67]0)\b"
    r"|\barc[\s\-]*[ab]?\d{3}\b"
    r"|\b(?:ddr5|am5|core\s+ultra|[579]\d00[\s\-]*x3d)\b"
    r"|\b(?:12400|12600|12700|12900|13400|13600|13700|13900|14400|14600|14700|14900)[fk]?\b"
    r"|(?<!i5-)(?<!i5 )(?<!i3-)(?<!i3 )(?<!i7-)(?<!i7 )\b(?:5600|5700|5800|7500|7600|7700|7800|9600|9700|9800)[fxg]?\b"
    r")",
    re.IGNORECASE,
)

# Вырезание только фраз про прошлое/сравнение перед проверкой слабых GPU ("dříve GTX 1060", "původně", "upgrade z")
_PAST_GPU_CLAUSE_RE = re.compile(
    r"(?:"
    r"\bdř[íi]ve\b"
    r"|\bpredt[ýy]m\b"
    r"|\bp[ůu]vodn[ěe]\b"
    r"|\bp[ôo]vodne\b"
    r"|\bupgrade\s+z\b"
    r"|\bupgradov[áa]n[oéy]?\s+z\b"
    r"|\bpřechod\s+z\b"
    r"|\bprechod\s+z\b"
    r"|\bm[íi]sto\s+star[ée]\b"
    r"|\bnamiesto\s+starej\b"
    r"|\bv[ýy]konn[ěe]jš[íi]\s+než\b"
    r"|\bv[ýy]konnejš\w+\s+ako\b"
    r")[^.!?\n;)]*",
    re.IGNORECASE,
)

# Вырезание фраз про будущий апгрейд ИЛИ прошлую комплектацию до конца предложения/скобки перед поиском 🔥 Сигналы и Whitelist
_UPGRADE_OR_PAST_CLAUSE_RE = re.compile(
    r"(?:"
    r"\bpodporuje\b"
    r"|\bupgrade\b"
    r"|\bupgradu\b"
    r"|\blze\s+osadit\b"
    r"|\bd[áa]\s+s[ea]\s+osadi[tť]\b"
    r"|\bmožnost\s+osadit\b"
    r"|\bmožnosť\s+osadiť\b"
    r"|\bmožnost\s+upgradu\b"
    r"|\bmožnosť\s+upgradu\b"
    r"|\bp[ůu]vodn[ěe]\b"
    r"|\bp[ôo]vodne\b"
    r"|\bdř[íi]ve\b"
    r"|\bpredt[ýy]m\b"
    r"|\bpřechod\s+z\b"
    r"|\bprechod\s+z\b"
    r")[^.!?\n;)]*",
    re.IGNORECASE,
)

# Белый список актуальных видеокарт (наличие любой из них защищает объявление от отсева по слабым/встроенным GPU)
_ALLOWED_GPU_WHITELIST_RE = re.compile(
    r"(?:"
    r"\b(?:rtx[\s\-]*)?3060[\s\-]*ti\b"
    r"|\b(?:rtx[\s\-]*)?30(?:70|80|90)(?:[\s\-]*ti)?\b(?![\s\-]*mhz\b)"
    r"|\b(?:rtx[\s\-]*)?40(?:60|70|80|90)(?:[\s\-]*(?:ti|s(?:uper)?))*\b(?![\s\-]*mhz\b)"
    r"|\b(?:rtx[\s\-]*)?50(?:60|70|80|90)(?:[\s\-]*(?:ti|s(?:uper)?))*\b(?![\s\-]*mhz\b)"
    r"|\b(?:rx[\s\-]*)?67[05]0[\s\-]*xt\b"
    r"|\b(?:rx[\s\-]*)?6800(?:[\s\-]*xt)?\b(?![\s\-]*(?:mhz|mt|k)\b)"
    r"|\b(?:rx[\s\-]*)?69[05]0(?:[\s\-]*xt)?\b"
    r"|\b(?:rx[\s\-]*)?7700[\s\-]*xt\b"
    r"|\b(?:rx[\s\-]*)?7800[\s\-]*xt\b"
    r"|\b(?:rx[\s\-]*7900(?:[\s\-]*(?:gre|xtx|xt))?|7900[\s\-]*(?:gre|xtx|xt))\b"
    r"|\b(?:rx[\s\-]*)?9060[\s\-]*xt\b"
    r"|\b(?:rx[\s\-]*)?9070(?:[\s\-]*xt)?\b"
    r")",
    re.IGNORECASE,
)

# Жёсткий отсев слабых/устаревших видеокарт, встроенной графики и древних офисных сборок
# (срабатывает ТОЛЬКО если в объявлении нет карты из белого списка)
_WEAK_OR_MISSING_GPU_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "GTX",
        re.compile(
            r"(?:\bgtx[\s\-]*\d{3,4}(?:[\s\-]*(?:ti|s(?:uper)?))?\b|\b(?:[456789]\d0|10\d0|16[356]0)[\s\-]*gtx\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "GT 710/730/1030",
        re.compile(r"\b(?:geforce[\s\-]+|nvidia[\s\-]+)?gt[\s\-]*(?:[67][1234]0|1030)\b", re.IGNORECASE),
    ),
    (
        "RTX 20xx",
        re.compile(
            r"\b(?:(?:rtx|geforce)[\s\-]*20[5678]0(?:[\s\-]*(?:ti|s(?:uper)?))?|20[678]0[\s\-]*(?:ti|super))\b",
            re.IGNORECASE,
        ),
    ),
    ("RTX 3050", re.compile(r"\b(?:rtx|geforce)[\s\-]*3050(?:[\s\-]*ti)?\b", re.IGNORECASE)),
    (
        "RTX 3060 (без Ti)",
        re.compile(r"\b(?:(?:rtx|geforce)[\s\-]*3060|3060[\s\-]*12\s*gb)\b(?![\s\-]*ti\b)", re.IGNORECASE),
    ),
    ("RTX 5050", re.compile(r"\b(?:rtx|geforce)[\s\-]*5050\b", re.IGNORECASE)),
    (
        "RX 4xx/5xx",
        re.compile(r"\b(?:radeon[\s\-]*)?rx[\s\-]*(?:4[6789]0|5[56789]0)(?:[\s\-]*xtx?)?\b", re.IGNORECASE),
    ),
    (
        "RX 5500/5600/5700",
        re.compile(r"\b(?:radeon[\s\-]*)?rx[\s\-]*5[567]00(?:[\s\-]*xt)?\b|\b5[567]00[\s\-]*xt\b", re.IGNORECASE),
    ),
    (
        "RX 6400-6650",
        re.compile(
            r"\b(?:radeon[\s\-]*)?rx[\s\-]*6(?:400|500|600|650)(?:[\s\-]*xt)?\b|\b6(?:500|600|650)[\s\-]*xt\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RX 7600",
        re.compile(
            r"\b(?:radeon[\s\-]*)?rx[\s\-]*7600(?:[\s\-]*xt)?\b|\bradeon[\s\-]+7600(?:[\s\-]*xt)?\b|\b7600[\s\-]*xt\b",
            re.IGNORECASE,
        ),
    ),
    (
        "старая Radeon HD/R9",
        re.compile(r"\b(?:radeon|ati)\s+(?:hd\s*\d{4}|r[579]\s*\d{3}\w*)\b", re.IGNORECASE),
    ),
    (
        "встроенная/отсутствующая GPU",
        re.compile(
            r"(?:"
            r"\bbez\s+(?:dedikovan[ée]j?\s+|samostatn[ée]j?\s+)?(?:grafick[ée]j?\s+karty|gpu|gk|grafik[yi]|grafi[cč]ky)\b"
            r"|\bintegrovan[áa]\b"
            r"|\bs\s+integrovanou\s+grafik\w*\b"
            r"|\bintel\s+(?:hd|uhd)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    (
        "древний офисный ПК/CPU/RAM",
        re.compile(
            r"(?:"
            r"\bintel\s+atom\b"
            r"|\batom\s+[xzncd]?\d"
            r"|\b(?:celeron|pentium|athlon|sempron|phenom)\w*\b"
            r"|\bkancel[áa][řr]sk[ýyéá]\b"
            r"|\b[24]\s*gb\s*(?:ddr\d\s*)?ram\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)

# Умные сигналы: (label, regex, is_tier1_hardware)
# Важно: RX 7600 и Ryzen 5 7600 строго разведены, а обычная RTX 4060 у частников идёт в Tier 2 (is_tier1_hardware=False)!
_GPU_SIGNAL_SPECS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("RTX 5090", re.compile(r"\b(?:rtx[\s\-]*)?5090\b(?![\s\-]*mhz\b)", re.IGNORECASE), True),
    ("RTX 5080", re.compile(r"\b(?:rtx[\s\-]*)?5080\b(?![\s\-]*mhz\b)", re.IGNORECASE), True),
    ("RTX 5070 Ti", re.compile(r"\b(?:rtx[\s\-]*)?5070[\s\-]*ti\b", re.IGNORECASE), True),
    ("RTX 5070", re.compile(r"\b(?:rtx[\s\-]*)?5070\b(?![\s\-]*(?:ti|mhz)\b)", re.IGNORECASE), True),
    ("RTX 5060 Ti", re.compile(r"\b(?:rtx[\s\-]*)?5060[\s\-]*ti\b", re.IGNORECASE), True),
    ("RTX 5060", re.compile(r"\b(?:rtx[\s\-]*)?5060\b(?![\s\-]*(?:ti|mhz)\b)", re.IGNORECASE), False),
    ("RTX 4090", re.compile(r"\b(?:rtx[\s\-]*)?4090\b(?![\s\-]*mhz\b)", re.IGNORECASE), True),
    ("RTX 4080", re.compile(r"\b(?:rtx[\s\-]*)?4080(?:[\s\-]*s(?:uper)?)?\b", re.IGNORECASE), True),
    ("RTX 4070 Ti", re.compile(r"\b(?:rtx[\s\-]*)?4070[\s\-]*ti(?:[\s\-]*s(?:uper)?)?\b", re.IGNORECASE), True),
    ("RTX 4070 Super", re.compile(r"\b(?:rtx[\s\-]*)?4070[\s\-]*s(?:uper)?\b", re.IGNORECASE), True),
    ("RTX 4070", re.compile(r"\b(?:rtx[\s\-]*)?4070\b(?![\s\-]*(?:ti|s(?:uper)?|mhz)\b)", re.IGNORECASE), True),
    ("RTX 4060 Ti", re.compile(r"\b(?:rtx[\s\-]*)?4060[\s\-]*ti\b", re.IGNORECASE), False),
    ("RTX 4060", re.compile(r"\b(?:rtx[\s\-]*)?4060\b(?![\s\-]*(?:ti|mhz)\b)", re.IGNORECASE), False),
    ("RTX 3090", re.compile(r"\b(?:rtx[\s\-]*)?3090(?:[\s\-]*ti)?\b", re.IGNORECASE), True),
    ("RTX 3080 Ti", re.compile(r"\b(?:rtx[\s\-]*)?3080[\s\-]*ti\b", re.IGNORECASE), True),
    ("RTX 3080", re.compile(r"\b(?:rtx[\s\-]*)?3080\b(?![\s\-]*(?:ti|mhz)\b)", re.IGNORECASE), True),
    ("RTX 3070 Ti", re.compile(r"\b(?:rtx[\s\-]*)?3070[\s\-]*ti\b", re.IGNORECASE), True),
    ("RTX 3070", re.compile(r"\b(?:rtx[\s\-]*)?3070\b(?![\s\-]*(?:ti|mhz)\b)", re.IGNORECASE), True),
    ("RTX 3060 Ti", re.compile(r"\b(?:rtx[\s\-]*)?3060[\s\-]*ti\b", re.IGNORECASE), False),
    ("RX 9070 XT", re.compile(r"\b(?:rx[\s\-]*)?9070[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 9070", re.compile(r"\b(?:rx[\s\-]*)?9070\b(?![\s\-]*xt\b)", re.IGNORECASE), True),
    ("RX 9060 XT", re.compile(r"\b(?:rx[\s\-]*)?9060[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 7900", re.compile(r"\b(?:rx[\s\-]*7900(?:[\s\-]*(?:xtx|xt|gre))?|7900[\s\-]*(?:xtx|xt|gre))\b", re.IGNORECASE), True),
    ("RX 7800 XT", re.compile(r"\b(?:rx[\s\-]*)?7800[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 7700 XT", re.compile(r"\b(?:rx[\s\-]*)?7700[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 6950 XT", re.compile(r"\b(?:rx[\s\-]*)?6950[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 6900 XT", re.compile(r"\b(?:rx[\s\-]*)?6900[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 6800 XT", re.compile(r"\b(?:rx[\s\-]*)?6800[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 6800", re.compile(r"\b(?:rx[\s\-]*)?6800\b(?![\s\-]*(?:xt|mhz|mt|k)\b)", re.IGNORECASE), True),
    ("RX 6750 XT", re.compile(r"\b(?:rx[\s\-]*)?6750[\s\-]*xt\b", re.IGNORECASE), True),
    ("RX 6700 XT", re.compile(r"\b(?:rx[\s\-]*)?6700[\s\-]*xt\b", re.IGNORECASE), True),
    ("Arc B580", re.compile(r"\barc[\s\-]*b580\b", re.IGNORECASE), False),
)

_CPU_PLATFORM_SIGNAL_SPECS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("AM5", re.compile(r"\bam5\b", re.IGNORECASE), True),
    ("DDR5", re.compile(r"\bddr5\b", re.IGNORECASE), True),
    ("9800X3D", re.compile(r"\b9800[\s\-]*x3d\b", re.IGNORECASE), True),
    ("7800X3D", re.compile(r"\b7800[\s\-]*x3d\b", re.IGNORECASE), True),
    ("5800X3D", re.compile(r"\b5800[\s\-]*x3d\b", re.IGNORECASE), True),
    ("5700X3D", re.compile(r"\b5700[\s\-]*x3d\b", re.IGNORECASE), True),
    ("9600X", re.compile(r"\b9600[\s\-]*x\b", re.IGNORECASE), True),
    ("7500F", re.compile(r"\b7500[\s\-]*f\b", re.IGNORECASE), True),
    (
        "Ryzen 5 7600",
        re.compile(
            r"(?:\b(?:ryzen[\s\-]*(?:5[\s\-]*)?|r5[\s\-]*)7600[\s\-]*x?\b(?![\s\-]*xt\b)|(?<!rx-)(?<!rx )\b7600x\b)",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "Ryzen 7 7700",
        re.compile(
            r"(?:\b(?:ryzen[\s\-]*(?:7[\s\-]*)?|r7[\s\-]*)7700[\s\-]*x?\b(?![\s\-]*xt\b)|(?<!rx-)(?<!rx )\b7700x\b)",
            re.IGNORECASE,
        ),
        True,
    ),
    ("Core Ultra", re.compile(r"\b(?:core[\s\-]+)?ultra[\s\-]*[579]\b", re.IGNORECASE), True),
    ("32GB", re.compile(r"(?:\b32[\s\-]*gb\b|\b2\s*[x×]\s*16[\s\-]*gb\b)", re.IGNORECASE), False),
    ("64GB", re.compile(r"(?:\b64[\s\-]*gb\b|\b2\s*[x×]\s*32[\s\-]*gb\b|\b4\s*[x×]\s*16[\s\-]*gb\b)", re.IGNORECASE), False),
    ("белый", re.compile(r"\b(?:bíl[ýáé]|biel[yae]|white)\b", re.IGNORECASE), False),
    ("Lian Li", re.compile(r"\blian[\s\-]*li\b", re.IGNORECASE), False),
    ("akvárko", re.compile(r"\bakv[aá]r(?:ko|i\w*|ium)\b", re.IGNORECASE), False),
)

# Распознавание наличия хотя бы какого-то CPU или GPU (чтобы понять, когда инфы мало)
_ANY_KNOWN_GPU_RE = re.compile(
    r"\b(?:rtx[\s\-]*\d{4}|gtx[\s\-]*\d{3,4}|rx[\s\-]*\d{3,4}|radeon[\s\-]+\w+|arc[\s\-]*[ab]\d{3}|geforce)\b",
    re.IGNORECASE,
)
_ANY_KNOWN_CPU_RE = re.compile(
    r"\b(?:ryzen|i[3579][\s\-]*\d{4,5}|core\s+i[3579]|core\s+ultra|ultra\s+[579]|pentium|celeron|athlon|fx[\s\-]*\d{4})\b",
    re.IGNORECASE,
)

# Перекуп / магазин / сборщик (не банить, а тихо помечать 🏪 и отправлять в Tier 3 без звука)
_RESELLER_RE = re.compile(
    r"(?:"
    r"uk[áa][zž]kou\s+hrate[lľ]nosti"
    r"|kupn[íi]\s+smlouv\w*"
    r"|k[úu]pn\w+\s+zmluv\w*"
    r"|před[áa]vac[íi]\w*\s+protokol\w*"
    r"|odovzd[áa]vac[íi]\w*\s+protokol\w*"
    r"|z[áa]ruk\w*\s+funkčnosti"
    r"|orientačn[íiýy]\s+(?:v[ýy]kon|fps)"
    r"|v[ýy]kon\s+v[eo]?\s+hr[áa]ch"
    r"|dalš[íi]\s+inzer[áa]ty"
    r"|ďalšie\s+inzer[áa]ty"
    r"|v[íi]ce\s+kus[ůu]"
    r"|viac\s+kusov"
    r"|\bposledn[íiýy]\s+kus\b"
    r"|nov[ěe]\s+(?:postaven\w*|sestaven\w*)"
    r"|novo\s+(?:postaven\w*|poskladan\w*)"
    r"|\bnov[ýyéá]\s+s[eo]\s+z[áa]rukou\b"
    r"|\bfakt[uú]r[auy]?\b"
    r"|\bda[ňn]ov[ýy]\s+doklad\b"
    r"|možnost[íi]?\s+odpočtu"
    r"|odpočet\s+dph"
    r"|\bdph\b"
    r"|\bz[áa]ruka\s*:?\s*(?:12|24|36)(?:\s*(?:m[ěe]s[íi]c\w*|mesiac\w*))?\b"
    r"|\bsklad(?:em|om)\b"
    r"|\bna\s+sklad[ěe]\b"
    r"|\bičo\b"
    r"|\bs\.\s*r\.\s*o\."
    r"|\bvystav[íi]m\s+doklad\b"
    r")",
    re.IGNORECASE,
)

# Нюансы и разделение 16GB VRAM vs 16GB RAM
_RTX_3060TI_RE = re.compile(r"\b3060[\s\-]*ti\b", re.IGNORECASE)
_RAM_32_OR_MORE_RE = re.compile(
    r"(?:\b(?:32|48|64|96|128)[\s\-]*gb\b|\b(?:2|4)\s*[x×]\s*(?:16|32)[\s\-]*gb\b)",
    re.IGNORECASE,
)
# Вырезаем упоминания 16GB видеопамяти перед поиском 16GB системной ОЗУ
_GPU_16GB_VRAM_STRIP_RE = re.compile(
    r"(?:"
    r"\b16[\s\-]*gb\s*(?:gddr\d\w*|vram)\b"
    r"|\b(?:4060[\s\-]*ti|5060[\s\-]*ti|4070[\s\-]*ti[\s\-]*s\w*|5070[\s\-]*ti|4080\w*|5080"
    r"|6800(?:[\s\-]*xt)?|69[05]0(?:[\s\-]*xt)?|7600[\s\-]*xt|7800[\s\-]*xt|7900[\s\-]*gre"
    r"|9060[\s\-]*xt|9070(?:[\s\-]*xt)?|a770)(?:[\s\-]+\w+){0,3}?[\s\-]+16[\s\-]*gb\b"
    r")",
    re.IGNORECASE,
)
_RAM_16GB_RE = re.compile(
    r"(?:(?:\b|1\s*[x×]\s*)16[\s\-]*gb\b|\b2\s*[x×]\s*8[\s\-]*gb\b)",
    re.IGNORECASE,
)

_BOARD_CPU_NUANCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("плата A520", re.compile(r"\ba520m?\b", re.IGNORECASE)),
    ("плата H610", re.compile(r"\bh610m?\b", re.IGNORECASE)),
    (
        "Ryzen 7 5700 (без X)",
        re.compile(r"\b(?:ryzen[\s\-]*7|r7)[\s\-]*5700(?![\s\-]*(?:x|x3d|g|ge|xt)\b)\b", re.IGNORECASE),
    ),
)


def check_title_pre_detail(title: str) -> tuple[bool, Optional[str], bool, Optional[str]]:
    """
    Быстрая Recall-First проверка строго по ЗАГОЛОВКУ до загрузки карточки объявления.
    Возвращает:
      (keep, drop_reason, maybe_part_warning, ancient_marker_requiring_detail_check)
    """
    norm_title = normalize_inline(title)

    # 1. Скупка / поиск (если нет prodám / predám)
    if _WANTED_TITLE_RE.search(norm_title) and not _SELLING_TITLE_RE.search(norm_title):
        return False, "скупка/поиск в заголовке", False, None

    # 2. Явный не-ПК / мелочёвка в заголовке (только если нет слов о настольном ПК или обмене)
    if not _DESKTOP_RESCUE_TITLE_RE.search(norm_title):
        for label, pattern in _NON_PC_TITLE_PATTERNS:
            if pattern.search(norm_title):
                return False, f"не-ПК в заголовке ({label})", False, None

    # 3. Отдельная комплектующая в заголовке
    matched_part_cats = [cat for cat, pat in _PART_CATEGORY_PATTERNS if pat.search(norm_title)]
    maybe_part = False
    if matched_part_cats:
        has_pc_word = bool(_ANY_PC_WORD_TITLE_RE.search(norm_title))
        if not has_pc_word:
            # Если в заголовке нет слова "PC", но перечислена целая сборка (CPU + GPU или 3+ типа железа) — НЕ баним!
            is_spec_list_build = (
                len(matched_part_cats) >= 3
                or (bool(_TITLE_HAS_CPU_MODEL_RE.search(norm_title)) and bool(_TITLE_HAS_GPU_MODEL_RE.search(norm_title)))
            )
            if is_spec_list_build:
                maybe_part = True
            else:
                return False, f"отдельная деталь ({', '.join(matched_part_cats)})", False, None
        else:
            # Если слово "PC" присутствует только в предложной форме ("RAM do PC", "Monitor k PC") — пропускаем с предупреждением
            stripped_prep_pc = _PREPOSITION_PC_ONLY_RE.sub(" ", norm_title)
            if not _ANY_PC_WORD_TITLE_RE.search(stripped_prep_pc):
                maybe_part = True

    # 4. Древний офисный хлам в заголовке — окончательно решаем только после проверки title + description!
    ancient_hit: Optional[str] = None
    for label, pattern in _ANCIENT_TITLE_PATTERNS:
        if pattern.search(norm_title):
            ancient_hit = label
            break

    return True, None, maybe_part, ancient_hit


def strip_past_gpu_clauses(text: str) -> str:
    return _PAST_GPU_CLAUSE_RE.sub(" ", text)


def strip_upgrade_clauses(text: str) -> str:
    return _UPGRADE_OR_PAST_CLAUSE_RE.sub(" ", text)


def has_multiple_item_prices(description: str) -> bool:
    """Детект прайс-листов россыпью (2+ отдельных цен или цена за штуку /ks, /kus)."""
    cleaned = _ORIG_OR_DISCOUNT_PRICE_STRIP_RE.sub(" ", description)
    if _PER_UNIT_PRICE_RE.search(cleaned):
        return True
    mentions = _PRICE_MENTION_RE.findall(cleaned)
    return len(mentions) >= 2


def analyze_listing(
    card: ListingCard,
    description: str,
    *,
    trigger: str = "new",
) -> AnalysisResult:
    """
    Полный анализ заголовка + описания:
    - Отсекает распродажи комплектующих россыпью и мелочёвку без контекста ПК.
    - Жёстко отсекает слабые/устаревшие видеокарты, встроенную графику и древние офисные CPU/RAM,
      ТОЛЬКО если нет актуальной карты из белого списка (от RTX 4060 / RTX 3060 Ti и выше).
    - Короткие объявления частников о продаже ПК без указания карты ("Predám herný PC, dohodou") пропускает с ❓ мало инфы.
    """
    norm_title = normalize_inline(card.title)
    norm_desc = normalize_inline(description)
    combined = f"{norm_title}\n{norm_desc}"

    keep, drop_reason, maybe_part, ancient_hit = check_title_pre_detail(norm_title)
    if not keep:
        return AnalysisResult(keep=False, drop_reason=drop_reason)

    # Распродажа запчастей россыпью ("Prodám několik kvalitních PC komponent...", "rozprodám", "na díly")
    if _PARTS_LIQUIDATION_RE.search(combined):
        return AnalysisResult(keep=False, drop_reason="распродажа комплектующих россыпью")

    if ancient_hit and not _MODERN_RESCUE_RE.search(combined):
        return AnalysisResult(keep=False, drop_reason=f"древний ПК в заголовке ({ancient_hit})")

    # Копия текста без фраз про будущий апгрейд ("podporuje 5800X3D") и прошлое ("dříve GTX 1060")
    active_specs_text = strip_upgrade_clauses(combined)
    # Копия текста без фраз про прошлое ("dříve GTX 1060", "upgrade z") для проверки слабых GPU
    current_gpu_text = strip_past_gpu_clauses(combined)

    has_whitelisted_gpu = bool(_ALLOWED_GPU_WHITELIST_RE.search(active_specs_text))
    if not has_whitelisted_gpu:
        # 1. Слабые/устаревшие GPU, встроенная графика, офисные Atom/Celeron/Pentium/2-4GB RAM
        for weak_label, weak_pattern in _WEAK_OR_MISSING_GPU_PATTERNS:
            if weak_pattern.search(current_gpu_text):
                return AnalysisResult(keep=False, drop_reason=f"слабое/офисное железо ({weak_label})")

        # 2. Несколько цен на разные позиции или цена за штуку (/ks, /kus) без карты из белого списка
        if has_multiple_item_prices(norm_desc):
            return AnalysisResult(keep=False, drop_reason="прайс-лист нескольких товаров без актуальной GPU")

        # 3. Обязательный контекст компьютера (чтобы не пролезала мелочёвка без слова PC/počítač/herní)
        if not _EXPLICIT_PC_CONTEXT_RE.search(combined):
            return AnalysisResult(keep=False, drop_reason="нет контекста ПК и нет актуальной GPU")

    signals: list[str] = []
    has_top_hw = False

    for label, pattern, is_top in _GPU_SIGNAL_SPECS:
        if pattern.search(active_specs_text) and label not in signals:
            signals.append(label)
            if is_top:
                has_top_hw = True

    for label, pattern, is_top in _CPU_PLATFORM_SIGNAL_SPECS:
        if pattern.search(active_specs_text) and label not in signals:
            signals.append(label)
            if is_top:
                has_top_hw = True

    # Перекуп / магазин / сборщик
    is_reseller = bool(_RESELLER_RE.search(combined))

    # Нюансы
    nuances: list[str] = []
    if card.date.unparsed:
        nuances.append("⚠️ дата не распознана")
    if maybe_part:
        nuances.append("⚠️ проверь: возможно деталь")
    if _RTX_3060TI_RE.search(active_specs_text):
        nuances.append("3060 Ti — проверь память (Samsung/Hynix)")

    for label, pattern in _BOARD_CPU_NUANCE_PATTERNS:
        if pattern.search(active_specs_text) and label not in nuances:
            nuances.append(label)

    # 16GB VRAM vs 16GB RAM
    if not _RAM_32_OR_MORE_RE.search(active_specs_text):
        ram_check_text = _GPU_16GB_VRAM_STRIP_RE.sub(" ", active_specs_text)
        if _RAM_16GB_RE.search(ram_check_text):
            nuances.append("16GB RAM")

    # Мало инфы (короткое объявление или не указаны ни CPU, ни GPU)
    has_any_gpu = bool(_ANY_KNOWN_GPU_RE.search(active_specs_text))
    has_any_cpu = bool(_ANY_KNOWN_CPU_RE.search(active_specs_text))
    is_low_info = (not has_any_gpu and not has_any_cpu) or (not has_any_gpu and len(norm_desc) < 70)

    # Классификация Tier 1 / Tier 2 / Tier 3 (обычная RTX 4060 у частников -> Tier 2!)
    if has_top_hw and not is_reseller and not maybe_part:
        tier = 1
        tier_label = "🚨 ТОП-ЛОТ"
    elif is_reseller or maybe_part:
        tier = 3
        tier_label = "🟡 ПРОВЕРЬ"
    else:
        tier = 2
        tier_label = "🟢 НОВЫЙ ПК"

    return AnalysisResult(
        keep=True,
        tier=tier,
        tier_label=tier_label,
        signals=signals,
        nuances=nuances,
        is_reseller=is_reseller,
        is_low_info=is_low_info,
        is_maybe_part=maybe_part,
        has_top_hardware=has_top_hw,
    )


# ---------------------------------------------------------------------------
# Логика оценки цены и снижения цены
# ---------------------------------------------------------------------------


def evaluate_card_for_processing(
    card: ListingCard,
    existing_rec: Optional[dict[str, Any]],
) -> tuple[Optional[ListingCandidate], str]:
    """
    Решает, нужно ли открывать карточку и отправлять объявление, либо просто обновить базу.
    Возвращает (ListingCandidate | None, status_code).
    """
    market = card.market
    price = card.price
    age = card.date.age_days

    # 1) Ранее не виденное объявление
    if existing_rec is None:
        if price.is_negotiable:
            if age is not None and age > NEW_AD_MAX_AGE_DAYS:
                return None, "old_unseen"
            return ListingCandidate(card=card, trigger="new"), "candidate_new_negotiable"

        assert price.amount is not None
        p = price.amount
        if p < market.min_price:
            return None, "below_min_price"
        if p > market.max_price:
            # Дороже потолка — запомним цену (sent=False), чтобы поймать снижение в бюджет!
            return None, "above_max_tracked"
        if age is not None and age > NEW_AD_MAX_AGE_DAYS:
            return None, "old_unseen"
        return ListingCandidate(card=card, trigger="new", new_price=p), "candidate_new"

    # 2) Уже есть в seen_ids.json
    was_sent = bool(existing_rec.get("sent", False))
    fail_count = int(existing_rec.get("fail_count", 0) or 0)
    prev_last_price = existing_rec.get("last_price")
    prev_sent_price = existing_rec.get("sent_price")

    # 2a) Повтор после временного сбоя отправки в Telegram (до 3 попыток)
    if not was_sent and 0 < fail_count < MAX_SEND_FAIL_RETRIES:
        in_range = price.is_negotiable or (
            price.amount is not None and market.min_price <= price.amount <= market.max_price
        )
        if in_range and (age is None or age <= NEW_AD_MAX_AGE_DAYS):
            return ListingCandidate(card=card, trigger="retry", new_price=price.amount), "candidate_retry"

    # 2b) Было дороже потолка (sent=False, last_price > max_price), а теперь опустилось в бюджет!
    if (
        not was_sent
        and isinstance(prev_last_price, int)
        and prev_last_price > market.max_price
    ):
        if not price.is_negotiable and price.amount is not None:
            p = price.amount
            if market.min_price <= p <= market.max_price:
                if age is None or age <= PRICE_DROP_MAX_AGE_DAYS:
                    return (
                        ListingCandidate(
                            card=card,
                            trigger="into_budget",
                            old_price=prev_last_price,
                            new_price=p,
                        ),
                        "candidate_into_budget",
                    )
                return None, "into_budget_too_old"
        elif price.is_negotiable and (age is None or age <= PRICE_DROP_MAX_AGE_DAYS):
            return (
                ListingCandidate(
                    card=card,
                    trigger="into_budget",
                    old_price=prev_last_price,
                    new_price=None,
                ),
                "candidate_into_budget_negotiable",
            )
        return None, "still_above_or_out"

    # 2c) Уже отправлялось (sent=True), проверяем существенное снижение цены (>= 1500 Kč / >= 50 €)
    if was_sent and not price.is_negotiable and price.amount is not None:
        ref_price = prev_sent_price if isinstance(prev_sent_price, int) else prev_last_price
        p = price.amount
        if (
            isinstance(ref_price, int)
            and market.min_price <= p <= market.max_price
            and (ref_price - p) >= market.drop_threshold
        ):
            if age is None or age <= PRICE_DROP_MAX_AGE_DAYS:
                return (
                    ListingCandidate(
                        card=card,
                        trigger="price_drop",
                        old_price=ref_price,
                        new_price=p,
                    ),
                    "candidate_price_drop",
                )
            return None, "price_drop_too_old"

    return None, "already_seen"


# ---------------------------------------------------------------------------
# HTTP-клиент Bazoš с защитой от мягких блокировок
# ---------------------------------------------------------------------------


class SoftBlockError(RuntimeError):
    """Сигнализирует о HTTP 403/429/503, капче, подозрительном редиректе или пустой выдаче стр. 1."""


_CAPTCHA_MARKERS_RE = re.compile(
    r"(?:g-recaptcha|cf-turnstile|hcaptcha|ov[ěe]řen[íi]\s+že\s+nejste\s+robot|verify\s+you\s+are\s+human)",
    re.IGNORECASE,
)


def decode_response_html(resp: requests.Response) -> str:
    """Надёжное декодирование HTML без поломки чешской/словацкой диакритики."""
    raw = resp.content
    ct = resp.headers.get("Content-Type", "")
    m = re.search(r"charset=([\w\-]+)", ct, re.IGNORECASE)
    if m:
        enc = m.group(1).strip().lower()
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


def ensure_location_params(url: str, market: MarketConfig) -> str:
    """Гарантирует сохранение hlokalita и humkreis при переходе на страницы пагинации."""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    changed = False
    if qs.get("hlokalita", [""])[0] != market.hlokalita:
        qs["hlokalita"] = [market.hlokalita]
        changed = True
    if qs.get("humkreis", [""])[0] != market.humkreis:
        qs["humkreis"] = [market.humkreis]
        changed = True
    if not changed:
        return url
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


class BazosScraper:
    def __init__(self, polite_delay: tuple[float, float] = POLITE_DELAY_RANGE) -> None:
        self.polite_delay = polite_delay
        self._last_req_mono: float = 0.0
        self.session: requests.Session = self._create_session()

    @staticmethod
    def _create_session() -> requests.Session:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": random.choice(USER_AGENTS),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "cs-CZ,cs;q=0.9,sk;q=0.8,en;q=0.5",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
                "Upgrade-Insecure-Requests": "1",
                "Connection": "keep-alive",
            }
        )
        return sess

    def reset_session(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
        self.session = self._create_session()

    def _sleep_politely(self) -> None:
        if self._last_req_mono > 0:
            elapsed = time.monotonic() - self._last_req_mono
            target = random.uniform(*self.polite_delay)
            if elapsed < target:
                time.sleep(target - elapsed)

    def fetch_page(
        self,
        url: str,
        market: MarketConfig,
        *,
        allow_404: bool = False,
    ) -> Optional[tuple[str, str]]:
        """
        Возвращает (html_text, final_url).
        Бросает SoftBlockError при сетевом сбое, 403/429/5xx, капче, чужом редиректе или HTML < 2000 байт.
        """
        self._sleep_politely()
        try:
            resp = self.session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        except requests.RequestException as exc:
            self._last_req_mono = time.monotonic()
            raise SoftBlockError(f"сетевая ошибка: {exc}") from exc

        self._last_req_mono = time.monotonic()

        if allow_404 and resp.status_code == 404:
            return None

        if resp.status_code in (403, 429, 500, 502, 503, 504) or resp.status_code >= 400:
            raise SoftBlockError(f"HTTP {resp.status_code} на {url}")

        expected_domain = f"bazos.{market.code.lower()}"
        final_host = (urlparse(resp.url).hostname or "").lower()
        if expected_domain not in final_host:
            raise SoftBlockError(f"подозрительный редирект на {resp.url}")

        if len(resp.content) < MIN_HTML_BYTES:
            raise SoftBlockError(f"слишком короткий HTML ({len(resp.content)} байт) на {url}")

        html_text = decode_response_html(resp)
        if _CAPTCHA_MARKERS_RE.search(html_text):
            raise SoftBlockError(f"обнаружена капча/антибот на {url}")

        return html_text, resp.url

    @staticmethod
    def parse_feed_cards(
        html_text: str,
        market: MarketConfig,
        now_prague: Optional[dt.datetime] = None,
    ) -> tuple[list[ListingCard], Optional[str]]:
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
            raw_price = price_el.get_text(" ", strip=True) if price_el else ""
            parsed_price = parse_price(raw_price, market.code)

            lok_el = item.select_one(".inzeratylok")
            lok_lines = [normalize_inline(s) for s in lok_el.stripped_strings] if lok_el else []
            city = lok_lines[0] if lok_lines else market.code

            meta_el = item.select_one(".velikost10")
            raw_meta = meta_el.get_text(" ", strip=True) if meta_el else ""
            parsed_date = parse_listing_date(raw_meta, now_prague=now_prague)
            if parsed_date.unparsed:
                logger.warning("[%s] Не удалось распознать дату '%s' у ID %s", market.code, raw_meta, ad_id)

            is_top = item.select_one(".ztop") is not None

            views_el = item.select_one(".inzeratyview")
            views = parse_views(views_el.get_text(" ", strip=True)) if views_el else None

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
                    price=parsed_price,
                    city=city,
                    date=parsed_date,
                    views=views,
                    is_top=is_top,
                    snippet=snippet,
                    thumb_url=thumb_url,
                )
            )

        # Поиск ссылки «Další» / «Ďalšia» на следующую страницу
        next_url: Optional[str] = None
        pag = soup.select_one(".strankovani")
        if pag:
            for link in pag.select("a"):
                txt = normalize_inline(link.get_text(" ", strip=True)).lower()
                href = link.get("href", "").strip()
                if href and ("dalš" in txt or "ďalš" in txt):
                    next_url = ensure_location_params(urljoin(market.base_url, href), market)
                    break

        return cards, next_url

    def fetch_market_pages(
        self,
        market: MarketConfig,
        *,
        force_three_pages: bool = False,
        now_prague: Optional[dt.datetime] = None,
    ) -> tuple[list[ListingCard], list[dict[str, Any]]]:
        """
        Загружает страницы 1–3 раздела /pc/:
        - Стр. 1 и Стр. 2 загружаются всегда (если есть ссылка Další/Ďalšia).
        - На Стр. 3 переходим, если на Стр. 2 ещё есть свежие не-TOP объявления (age_days <= 2 или дата не распознана),
          либо если на Стр. 2 вообще все карточки были TOP, либо при force_three_pages=True.
        """
        page_stats: list[dict[str, Any]] = []
        all_unique: list[ListingCard] = []
        seen_in_pass: set[str] = set()

        cur_url: Optional[str] = market.feed_url
        for page_num in (1, 2, 3):
            if not cur_url or _STOP_REQUESTED:
                break

            fetched = self.fetch_page(cur_url, market, allow_404=(page_num > 1))
            if fetched is None:
                break

            html_text, final_url = fetched
            page_cards, next_url = self.parse_feed_cards(html_text, market, now_prague=now_prague)

            if page_num == 1 and len(page_cards) == 0:
                raise SoftBlockError(f"0 карточек на странице 1 ({final_url})")

            new_on_page = 0
            for c in page_cards:
                if c.ad_id not in seen_in_pass:
                    seen_in_pass.add(c.ad_id)
                    all_unique.append(c)
                    new_on_page += 1

            non_top_cards = [c for c in page_cards if not c.is_top]
            fresh_non_top = [
                c for c in non_top_cards if c.date.age_days is None or c.date.age_days <= NEW_AD_MAX_AGE_DAYS
            ]

            page_stats.append(
                {
                    "page": page_num,
                    "url": final_url,
                    "total": len(page_cards),
                    "new_unique": new_on_page,
                    "top": len(page_cards) - len(non_top_cards),
                    "fresh_non_top": len(fresh_non_top),
                    "next_url": next_url,
                }
            )

            if page_num == 2 and not force_three_pages:
                # Идём на 3-ю страницу, если на 2-й ещё есть свежие не-TOP объявления (или вся 2-я страница забита TOP)
                should_go_page3 = len(fresh_non_top) > 0 or len(non_top_cards) == 0
                if not should_go_page3:
                    break

            cur_url = next_url

        logger.info(
            "[%s] Лента: страниц=%d | уникальных=%d | детали=%s",
            market.code,
            len(page_stats),
            len(all_unique),
            ", ".join(f"p{s['page']}:{s['total']}(new={s['new_unique']},fresh={s['fresh_non_top']})" for s in page_stats),
        )
        return all_unique, page_stats

    @staticmethod
    def _clean_description(popis_el: Optional[BeautifulSoup]) -> str:
        if popis_el is None:
            return ""
        for br in popis_el.find_all("br"):
            br.replace_with("\n")
        raw = popis_el.get_text().replace("\r\n", "\n").replace("\r", "\n")
        lines = [clean_ln for ln in raw.split("\n") if (clean_ln := normalize_inline(ln))]
        return "\n".join(lines)

    @staticmethod
    def _extract_photos(soup: BeautifulSoup, card: ListingCard) -> list[str]:
        photos: list[str] = []
        for img in soup.select("img.carousel-cell-image"):
            candidate = (img.get("data-flickity-lazyload") or img.get("src") or "").strip()
            if not candidate or "empty.gif" in candidate or "bazos.svg" in candidate:
                continue
            full_img = urljoin(card.market.base_url, candidate)
            if full_img not in photos:
                photos.append(full_img)
            if len(photos) >= MAX_PHOTOS_PER_AD:
                return photos

        if not photos:
            og = soup.select_one('meta[property="og:image"]')
            content = og.get("content", "").strip() if og else ""
            if content and "/img/" in content and "empty.gif" not in content:
                photos.append(urljoin(card.market.base_url, content))

        if not photos and card.thumb_url:
            photos.append(card.thumb_url.replace("/img/1t/", "/img/1/"))

        return photos[:MAX_PHOTOS_PER_AD]

    def fetch_detail(self, candidate: ListingCandidate) -> Optional[ListingDetail]:
        card = candidate.card
        fetched = self.fetch_page(card.url, card.market, allow_404=True)
        if fetched is None:
            logger.info("[%s] Объявление %s уже удалено (404).", card.market.code, card.ad_id)
            return None

        html_text, _ = fetched
        soup = BeautifulSoup(html_text, "html.parser")

        h1 = soup.select_one("h1.nadpisdetail")
        if h1:
            full_title = normalize_inline(h1.get_text(" ", strip=True))
            if full_title:
                card.title = full_title

        # Если на выдаче не было просмотров, пробуем достать из таблицы карточки
        if card.views is None:
            left_td = soup.select_one("td.listadvlevo")
            if left_td:
                td_txt = left_td.get_text(" ", strip=True)
                vm = re.search(r"Vid[ěe]lo:\s*(\d[\d\s]*)", td_txt, re.IGNORECASE)
                if vm:
                    card.views = parse_views(vm.group(1))

        popis_el = soup.select_one(".popisdetail")
        description = self._clean_description(popis_el) or card.snippet
        photos = self._extract_photos(soup, card)

        return ListingDetail(
            card=card,
            description=description,
            photos=photos,
            trigger=candidate.trigger,
            old_price=candidate.old_price,
            new_price=candidate.new_price,
        )


# ---------------------------------------------------------------------------
# Форматирование сообщений (UTF-16 <= 940 ДО html.escape) и отправка в Telegram
# ---------------------------------------------------------------------------


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate_plain_utf16(text: str, budget_utf16: int) -> str:
    if budget_utf16 <= 0 or not text:
        return ""
    if utf16_len(text) <= budget_utf16:
        return text

    ellipsis = "..."
    limit = max(1, budget_utf16 - utf16_len(ellipsis))
    lo, hi = 0, min(len(text), limit)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if utf16_len(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1

    cut = text[:lo].rstrip()
    last_break = max(cut.rfind(" "), cut.rfind("\n"))
    if last_break >= int(len(cut) * 0.72):
        cut = cut[:last_break].rstrip(" ,;:-•*")
    return cut + ellipsis


def should_disable_notification(tier: int, now_prague: Optional[dt.datetime] = None) -> bool:
    if tier == 1:
        return not WAKE_ON_TOP
    if tier == 3 and SILENT_LOW_TIER:
        return True
    ref_dt = now_prague.astimezone(PRAGUE_TZ) if now_prague else dt.datetime.now(PRAGUE_TZ)
    # Ночные часы 00:00–08:00 по Праге — тихо для Tier 2
    return 0 <= ref_dt.hour < 8


def build_listing_messages(detail: ListingDetail) -> tuple[str, str]:
    """
    Возвращает (html_caption, plain_text_fallback).
    Строгая обрезка по UTF-16 длине <= 940 выполняется ДО html.escape().
    """
    card = detail.card
    market = card.market
    res = detail.analysis

    header_plain = f"{res.tier_label} [{market.badge}] {card.title}"

    price_drop_plain: Optional[str] = None
    if detail.trigger == "into_budget" and detail.old_price is not None:
        old_s = format_amount_currency(detail.old_price, market)
        new_s = format_amount_currency(detail.new_price, market) if detail.new_price is not None else card.price.raw
        price_drop_plain = f"📉 ЦЕНА В БЮДЖЕТ (было {old_s} → стало {new_s})"
    elif detail.trigger == "price_drop" and detail.old_price is not None and detail.new_price is not None:
        old_s = format_amount_currency(detail.old_price, market)
        new_s = format_amount_currency(detail.new_price, market)
        price_drop_plain = f"📉 СНИЖЕНИЕ ЦЕНЫ (было {old_s} → стало {new_s})"

    price_disp = format_price_with_conversion(card.price, market)
    meta_parts = [f"💰 {price_disp}", f"📍 {card.city}", f"📅 {card.date.display}"]
    if card.views is not None:
        meta_parts.append(f"👀 {card.views}")
    meta_plain = " | ".join(meta_parts)

    link_text = "Открыть объявление на Bazoš"
    link_plain = f"🔗 {link_text}"

    tag_lines_plain: list[str] = []
    if res.signals:
        tag_lines_plain.append(f"🔥 Сигналы: {', '.join(res.signals)}")
    if res.nuances:
        clean_nuances = [n.removeprefix("⚠️ ").strip() for n in res.nuances]
        tag_lines_plain.append(f"⚠️ Нюансы: {', '.join(clean_nuances)}")
    if res.is_low_info:
        tag_lines_plain.append("❓ мало инфы — проверь фото/звони")
    if res.is_reseller:
        tag_lines_plain.append("🏪 Похоже на перекупа / сборщика")

    # Считаем точный бюджет UTF-16 видимого текста ДО html.escape()
    fixed_lines = [header_plain]
    if price_drop_plain:
        fixed_lines.append(price_drop_plain)
    fixed_lines.append(meta_plain)
    fixed_lines.append(link_plain)
    fixed_lines.extend(tag_lines_plain)
    fixed_lines.append(link_plain)

    # Учитываем переносы строк между секциями (\n\n перед описанием и \n\n перед нижней ссылкой)
    fixed_utf16 = utf16_len("\n".join(fixed_lines)) + 6
    desc_budget = max(0, CAPTION_UTF16_LIMIT - fixed_utf16)
    trimmed_desc_plain = truncate_plain_utf16(detail.description, desc_budget)

    # Теперь безопасно собираем HTML (html.escape ПОСЛЕ обрезки!)
    safe_url = html.escape(card.url, quote=True)
    link_html = f'🔗 <a href="{safe_url}">{html.escape(link_text)}</a>'

    meta_html_parts = [
        f"💰 <b>{html.escape(price_disp)}</b>",
        f"📍 {html.escape(card.city)}",
        f"📅 {html.escape(card.date.display)}",
    ]
    if card.views is not None:
        meta_html_parts.append(f"👀 {card.views}")

    top_html_lines = [f"<b>{html.escape(header_plain)}</b>"]
    if price_drop_plain:
        top_html_lines.append(f"<b>{html.escape(price_drop_plain)}</b>")
    top_html_lines.append(" | ".join(meta_html_parts))
    top_html_lines.append(link_html)
    for tl in tag_lines_plain:
        top_html_lines.append(html.escape(tl))

    top_block_html = "\n".join(top_html_lines)
    if trimmed_desc_plain:
        html_caption = f"{top_block_html}\n\n{html.escape(trimmed_desc_plain)}\n\n{link_html}"
    else:
        html_caption = f"{top_block_html}\n\n{link_html}"

    # Plain-text фолбэк (на случай если HTML отклонится на стороне Telegram)
    plain_lines = [header_plain]
    if price_drop_plain:
        plain_lines.append(price_drop_plain)
    plain_lines.append(meta_plain)
    plain_lines.append(f"🔗 {card.url}")
    plain_lines.extend(tag_lines_plain)
    plain_top = "\n".join(plain_lines)
    if trimmed_desc_plain:
        plain_fallback = f"{plain_top}\n\n{trimmed_desc_plain}\n\n🔗 {card.url}"
    else:
        plain_fallback = f"{plain_top}\n\n🔗 {card.url}"

    return html_caption, plain_fallback


class TelegramSender:
    def __init__(self, bot_token: str, chat_id: str, dry_run: bool = False) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = chat_id.strip()
        self.dry_run = dry_run
        self.session = requests.Session()

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _call_api(self, method: str, payload: dict[str, Any]) -> bool:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        for attempt in range(1, 4):
            try:
                resp = self.session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                    except Exception:
                        pass
                    logger.warning("Telegram 429 Too Many Requests — ждём %d сек...", retry_after)
                    time.sleep(retry_after + 1)
                    continue

                if resp.ok:
                    body = resp.json()
                    if body.get("ok") is True:
                        return True

                logger.warning(
                    "Telegram %s ошибка HTTP %d: %s",
                    method,
                    resp.status_code,
                    resp.text[:300],
                )
                if 400 <= resp.status_code < 500:
                    return False
            except requests.RequestException as exc:
                logger.warning("Сетевая ошибка Telegram %s (попытка %d/3): %s", method, attempt, exc)

            if attempt < 3:
                time.sleep(1.5 * attempt)
        return False

    def send_listing(self, detail: ListingDetail, now_prague: Optional[dt.datetime] = None) -> bool:
        html_caption, plain_text = build_listing_messages(detail)
        photos = detail.photos[:MAX_PHOTOS_PER_AD]
        silent = should_disable_notification(detail.analysis.tier, now_prague=now_prague)

        if self.dry_run:
            visible_len = utf16_len(BeautifulSoup(html_caption, "html.parser").get_text())
            method = "sendMediaGroup" if len(photos) >= 2 else ("sendPhoto" if len(photos) == 1 else "sendMessage")
            logger.info(
                "[DRY-RUN] %s | Tier=%d (%s) | silent=%s | %s | фото=%d | UTF-16=%d",
                detail.card.unique_key,
                detail.analysis.tier,
                detail.analysis.tier_label,
                silent,
                method,
                len(photos),
                visible_len,
            )
            print("-" * 76)
            print(f"KEY: {detail.card.unique_key} | METHOD: {method} | SILENT: {silent} | UTF-16: {visible_len}")
            print(f"PHOTOS ({len(photos)}): {photos}")
            print(html_caption)
            print("-" * 76)
            return True

        if not self.is_configured:
            logger.error("BOT_TOKEN или CHAT_ID не заданы — отправка невозможна.")
            return False

        # 1) sendMediaGroup (2–3 фото)
        if len(photos) >= 2:
            media = []
            for idx, p_url in enumerate(photos):
                item: dict[str, Any] = {"type": "photo", "media": p_url}
                if idx == 0:
                    item["caption"] = html_caption
                    item["parse_mode"] = "HTML"
                media.append(item)
            if self._call_api(
                "sendMediaGroup",
                {"chat_id": self.chat_id, "media": media, "disable_notification": silent},
            ):
                return True
            logger.info("Фолбэк sendMediaGroup -> sendPhoto для %s", detail.card.unique_key)

        # 2) sendPhoto (1 фото)
        if len(photos) >= 1:
            if self._call_api(
                "sendPhoto",
                {
                    "chat_id": self.chat_id,
                    "photo": photos[0],
                    "caption": html_caption,
                    "parse_mode": "HTML",
                    "disable_notification": silent,
                },
            ):
                return True
            logger.info("Фолбэк sendPhoto -> sendMessage(HTML) для %s", detail.card.unique_key)

        # 3) sendMessage (HTML)
        if self._call_api(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": html_caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
                "disable_notification": silent,
            },
        ):
            return True

        # 4) Железобетонный фолбэк: sendMessage (plain text без parse_mode)
        logger.info("Фолбэк sendMessage(HTML) -> sendMessage(plain) для %s", detail.card.unique_key)
        return self._call_api(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": plain_text,
                "disable_web_page_preview": False,
                "disable_notification": silent,
            },
        )

    def send_health_alert(self, market_code: str, streak: int, reason: str) -> bool:
        msg = (
            f"⚠️ [Bazoš Monitor Health] Площадка {market_code} недоступна или блокирует парсер "
            f"{streak} прохода подряд ({reason}). Сессия пересоздана, мониторинг продолжается."
        )
        if self.dry_run:
            logger.warning("[DRY-RUN HEALTH ALERT] %s", msg)
            return True
        if not self.is_configured:
            return False
        return self._call_api(
            "sendMessage",
            {"chat_id": self.chat_id, "text": msg, "disable_notification": False},
        )


# ---------------------------------------------------------------------------
# Основной цикл обработки площадок
# ---------------------------------------------------------------------------


def maybe_trigger_health_alert(
    market: MarketConfig,
    reason: str,
    meta: MetaStore,
    sender: TelegramSender,
    *,
    dry_run: bool = False,
) -> int:
    streak = meta.get_fail_streak(market.code) + 1
    meta.set_fail_streak(market.code, streak, save=not dry_run)

    now_ts = int(time.time())
    if streak >= HEALTH_ALERT_FAIL_STREAK and (now_ts - meta.last_health_alert_ts) >= HEALTH_ALERT_COOLDOWN_SEC:
        if sender.send_health_alert(market.code, streak, reason):
            meta.set_last_health_alert_ts(now_ts, save=not dry_run)
            logger.warning("[%s] Отправлен health-алерт в Telegram (streak=%d).", market.code, streak)
    return streak


def sleep_interruptible(seconds: float, deadline_mono: Optional[float] = None) -> None:
    end = time.monotonic() + max(0.0, seconds)
    if deadline_mono is not None:
        end = min(end, deadline_mono)
    while not _STOP_REQUESTED:
        rem = end - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(1.0, rem))


def run_single_pass(
    scraper: BazosScraper,
    store: SeenStore,
    meta: MetaStore,
    sender: TelegramSender,
    *,
    deadline_mono: Optional[float] = None,
) -> dict[str, int]:
    stats = {
        "scanned": 0,
        "candidates": 0,
        "dropped_title": 0,
        "dropped_detail": 0,
        "tracked_high": 0,
        "sent": 0,
        "errors": 0,
    }

    now_prague = dt.datetime.now(PRAGUE_TZ)
    store_dirty = False

    for market in MARKETS:
        if _STOP_REQUESTED:
            break
        if deadline_mono is not None and (deadline_mono - time.monotonic()) < 8.0:
            logger.info("До конца окна осталось < 8 сек — завершаем проход перед %s.", market.code)
            break

        try:
            cards, _ = scraper.fetch_market_pages(market, now_prague=now_prague)
            if meta.get_fail_streak(market.code) > 0:
                meta.set_fail_streak(market.code, 0, save=not sender.dry_run)
        except SoftBlockError as exc:
            stats["errors"] += 1
            streak = maybe_trigger_health_alert(market, str(exc), meta, sender, dry_run=sender.dry_run)
            backoff_sec = BACKOFF_STEPS_SEC[min(streak - 1, len(BACKOFF_STEPS_SEC) - 1)]
            logger.warning(
                "[%s] Блокировка/сбой #%d (%s). Пересоздаём Session и делаем бэкофф %d сек...",
                market.code,
                streak,
                exc,
                backoff_sec,
            )
            scraper.reset_session()
            sleep_interruptible(backoff_sec, deadline_mono=deadline_mono)
            continue

        stats["scanned"] += len(cards)
        now_ts = int(time.time())
        candidates_to_open: list[ListingCandidate] = []

        # Оцениваем карточки ленты (идем от старых к свежим, чтобы самые новые приходили последними)
        for card in reversed(cards):
            existing = store.get(market.code, card.ad_id)
            candidate, reason_code = evaluate_card_for_processing(card, existing)

            if candidate is None:
                if not sender.dry_run:
                    if existing is None:
                        if reason_code == "above_max_tracked":
                            stats["tracked_high"] += 1
                        store.upsert(
                            market.code,
                            card.ad_id,
                            last_price=card.price.amount,
                            sent=False,
                            sent_price=None,
                            fail_count=0,
                            now_ts=now_ts,
                            save=False,
                        )
                        store_dirty = True
                    else:
                        # Обновляем last_seen (и last_price, если лот ещё не отправлен или изменился)
                        should_upd_price = (not existing.get("sent")) and (card.price.amount is not None)
                        store.touch(
                            market.code,
                            card.ad_id,
                            last_price=card.price.amount,
                            update_price=should_upd_price,
                            now_ts=now_ts,
                        )
                        store_dirty = True
                continue

            # Первичный быстрый фильтр по заголовку ДО HTTP-запроса к карточке
            keep_title, title_drop_reason, _, _ = check_title_pre_detail(card.title)
            if not keep_title:
                stats["dropped_title"] += 1
                logger.info("[%s] Отсев по заголовку (%s): %s", market.code, title_drop_reason, card.title)
                if not sender.dry_run:
                    store.upsert(
                        market.code,
                        card.ad_id,
                        last_price=None,
                        sent=False,
                        sent_price=None,
                        fail_count=0,
                        now_ts=now_ts,
                        save=False,
                    )
                    store_dirty = True
                continue

            candidates_to_open.append(candidate)

        stats["candidates"] += len(candidates_to_open)

        for cand in candidates_to_open:
            if _STOP_REQUESTED:
                break
            if deadline_mono is not None and (deadline_mono - time.monotonic()) < 5.0:
                logger.info("Окно времени истекает — откладываем оставшиеся карточки на следующий запуск.")
                break

            try:
                detail = scraper.fetch_detail(cand)
            except SoftBlockError as exc:
                stats["errors"] += 1
                logger.warning("[%s] Сбой загрузки карточки %s (%s) — повторим позже.", market.code, cand.card.url, exc)
                scraper.reset_session()
                break

            if detail is None:
                # 404 — объявление удалено продавцом
                if not sender.dry_run:
                    store.upsert(
                        market.code,
                        cand.card.ad_id,
                        last_price=cand.card.price.amount,
                        sent=False,
                        sent_price=None,
                        fail_count=MAX_SEND_FAIL_RETRIES,
                        now_ts=int(time.time()),
                        save=False,
                    )
                    store_dirty = True
                continue

            analysis = analyze_listing(detail.card, detail.description, trigger=detail.trigger)
            detail.analysis = analysis

            if not analysis.keep:
                stats["dropped_detail"] += 1
                logger.info("[%s] Отсев (%s): %s", market.code, analysis.drop_reason, detail.card.title)
                if not sender.dry_run:
                    store.upsert(
                        market.code,
                        detail.card.ad_id,
                        last_price=None,
                        sent=False,
                        sent_price=None,
                        fail_count=0,
                        now_ts=int(time.time()),
                        save=False,
                    )
                    store_dirty = True
                continue

            if sender.send_listing(detail, now_prague=dt.datetime.now(PRAGUE_TZ)):
                stats["sent"] += 1
                logger.info(
                    "[%s] Отправлено (%s | %s): %s — %s",
                    market.code,
                    detail.analysis.tier_label,
                    detail.trigger,
                    detail.card.title,
                    detail.card.price.raw,
                )
                if not sender.dry_run:
                    # Сразу атомарно сохраняем seen_ids.json после каждого успешного ответа ok: true
                    store.upsert(
                        market.code,
                        detail.card.ad_id,
                        last_price=detail.card.price.amount,
                        sent=True,
                        sent_price=detail.card.price.amount,
                        fail_count=0,
                        now_ts=int(time.time()),
                        save=True,
                    )
                    store_dirty = False
                    time.sleep(random.uniform(0.6, 1.2))
            else:
                prev = store.get(market.code, detail.card.ad_id)
                prev_fails = int(prev.get("fail_count", 0) or 0) if prev else 0
                was_already_sent = bool(prev.get("sent", False)) if prev else False
                new_fails = prev_fails + 1
                logger.error(
                    "[%s] Ошибка отправки %s в Telegram (fail_count=%d/%d).",
                    market.code,
                    detail.card.unique_key,
                    new_fails,
                    MAX_SEND_FAIL_RETRIES,
                )
                if not sender.dry_run:
                    store.upsert(
                        market.code,
                        detail.card.ad_id,
                        last_price=prev.get("last_price") if (prev and was_already_sent) else detail.card.price.amount,
                        sent=was_already_sent,
                        sent_price=prev.get("sent_price") if prev else None,
                        fail_count=new_fails,
                        now_ts=int(time.time()),
                        save=True,
                    )
                    store_dirty = False

    if store_dirty and not sender.dry_run:
        store.save()

    logger.info(
        "Круг завершён: просмотрено=%d | кандидатов=%d | отсев_загол=%d | отсев_дет=%d | сверх_бюджета=%d | отправлено=%d | база=%d",
        stats["scanned"],
        stats["candidates"],
        stats["dropped_title"],
        stats["dropped_detail"],
        stats["tracked_high"],
        stats["sent"],
        len(store),
    )
    return stats


# ---------------------------------------------------------------------------
# Дополнительные CLI-режимы: --init, --dry-run витрина, --minutes, --loop
# ---------------------------------------------------------------------------


def run_init_mode(scraper: BazosScraper, store: SeenStore) -> int:
    """Тихий снимок текущих объявлений (в бюджете -> sent=True, выше потолка -> sent=False для отслеживания скидок)."""
    now_prague = dt.datetime.now(PRAGUE_TZ)
    now_ts = int(time.time())
    added = 0

    for market in MARKETS:
        cards, _ = scraper.fetch_market_pages(market, force_three_pages=True, now_prague=now_prague)
        for card in cards:
            if store.get(market.code, card.ad_id) is not None:
                continue
            is_above = (not card.price.is_negotiable) and (card.price.amount is not None) and (card.price.amount > market.max_price)
            store.upsert(
                market.code,
                card.ad_id,
                last_price=card.price.amount,
                sent=not is_above,
                sent_price=card.price.amount if not is_above else None,
                fail_count=0,
                now_ts=now_ts,
                save=False,
            )
            added += 1

    store.save()
    logger.info("Инициализация (--init) завершена: добавлено %d записей, всего в seen_ids.json: %d.", added, len(store))
    return 0


def run_live_showcase(scraper: BazosScraper, sender: TelegramSender, per_market: int = 3) -> int:
    """
    Живая проверка страниц 1–3 на CZ и SK с выводом/отправкой по `per_market` реальных карточек
    БЕЗ изменения seen_ids.json.
    """
    now_prague = dt.datetime.now(PRAGUE_TZ)
    total_shown = 0

    for market in MARKETS:
        cards, page_stats = scraper.fetch_market_pages(market, force_three_pages=True, now_prague=now_prague)
        for st in page_stats:
            logger.info(
                "[%s] Стр.%d: URL=%s | карточек=%d | новых_ID=%d | TOP=%d | свежих_не_TOP=%d",
                market.code,
                st["page"],
                st["url"],
                st["total"],
                st["new_unique"],
                st["top"],
                st["fresh_non_top"],
            )

        # Предпочитаем свежие не-TOP карточки в бюджете/договорные для наглядной демонстрации
        ordered = [c for c in cards if not c.is_top] + [c for c in cards if c.is_top]
        shown_for_market = 0

        for card in ordered:
            if shown_for_market >= per_market:
                break
            if not card.price.is_negotiable and card.price.amount is not None:
                if not (market.min_price <= card.price.amount <= market.max_price):
                    continue
            if card.date.age_days is not None and card.date.age_days > NEW_AD_MAX_AGE_DAYS:
                continue

            keep_t, _, _, _ = check_title_pre_detail(card.title)
            if not keep_t:
                continue

            detail = scraper.fetch_detail(ListingCandidate(card=card, trigger="new", new_price=card.price.amount))
            if detail is None:
                continue

            detail.analysis = analyze_listing(detail.card, detail.description, trigger="new")
            if not detail.analysis.keep:
                continue

            if sender.send_listing(detail, now_prague=now_prague):
                shown_for_market += 1
                total_shown += 1

        logger.info("[%s] Показано примеров подходящих ПК: %d/%d", market.code, shown_for_market, per_market)

    return 0 if total_shown > 0 else 1


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recall-First турбо-мониторинг игровых ПК на Bazoš (CZ/SK) с отправкой в Telegram."
    )
    mode = parser.add_mutually_exclusive_group(required=False)
    mode.add_argument(
        "--minutes",
        type=float,
        default=None,
        help="Работать в турбо-цикле указанное число минут (например, --minutes 13 для GitHub Actions).",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Выполнить ровно один проход по CZ и SK и завершиться.",
    )
    mode.add_argument(
        "--loop",
        action="store_true",
        help="Бесконечный турбо-цикл (~48–65 сек между проходами).",
    )
    mode.add_argument(
        "--init",
        action="store_true",
        help="Тихая инициализация seen_ids.json текущими объявлениями без отправки в Telegram.",
    )
    mode.add_argument(
        "--test",
        action="store_true",
        help="Проверить живую выдачу (стр. 1–3) и отправить/показать примеры карточек без записи в базу.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Сухой прогон на живом Bazoš без отправки в Telegram и без модификации seen_ids.json.",
    )
    parser.add_argument(
        "--showcase-count",
        type=int,
        default=3,
        help="Количество примеров карточек с каждой площадки в режиме --test / --dry-run витрины (по умолчанию 3).",
    )
    parser.add_argument(
        "--seen-file",
        type=Path,
        default=DEFAULT_SEEN_IDS_PATH,
        help=f"Путь к файлу базы (по умолчанию {DEFAULT_SEEN_IDS_PATH.name}).",
    )
    parser.add_argument(
        "--meta-file",
        type=Path,
        default=DEFAULT_META_PATH,
        help=f"Путь к файлу метаданных (по умолчанию {DEFAULT_META_PATH.name}).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    setup_logging()
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    load_local_env(BASE_DIR / ".env")
    args = parse_args(argv)

    bot_token = os.getenv("BOT_TOKEN", "")
    chat_id = os.getenv("CHAT_ID", "")

    scraper = BazosScraper()
    sender = TelegramSender(bot_token=bot_token, chat_id=chat_id, dry_run=args.dry_run)

    # Если вызван просто --dry-run (без --once/--minutes/--loop/--init) или --test — запускаем живую проверку стр. 1-3 + витрину
    if args.test or (args.dry_run and not args.once and args.minutes is None and not args.loop and not args.init):
        return run_live_showcase(scraper, sender, per_market=max(1, args.showcase_count))

    meta = MetaStore(path=args.meta_file)
    store = SeenStore(
        path=args.seen_file,
        legacy_path=LEGACY_SEEN_PATH if args.seen_file == DEFAULT_SEEN_IDS_PATH else None,
        meta=meta,
        persist_migration=not args.dry_run,
    )

    if args.init:
        return run_init_mode(scraper, store)

    if not sender.dry_run and not sender.is_configured:
        logger.error("Не заданы BOT_TOKEN и/или CHAT_ID! Проверьте GitHub Secrets или .env файл.")
        return 1

    # Режим --once (по умолчанию, если ничего не указано)
    if args.once or (args.minutes is None and not args.loop):
        run_single_pass(scraper, store, meta, sender)
        return 0

    # Режим --minutes N (основной для GitHub Actions) или --loop
    deadline_mono: Optional[float] = None
    if args.minutes is not None:
        deadline_mono = time.monotonic() + max(0.5, args.minutes) * 60.0
        logger.info("Запущен турбо-мониторинг на %.1f мин (интервал ~48–65 сек). База=%d ID.", args.minutes, len(store))
    else:
        logger.info("Запущен бесконечный турбо-мониторинг (--loop, интервал ~48–65 сек). База=%d ID.", len(store))

    cycle_no = 0
    while not _STOP_REQUESTED:
        if deadline_mono is not None and (deadline_mono - time.monotonic()) < 12.0:
            logger.info("Время окна истекло — завершаем турбо-цикл.")
            break

        cycle_no += 1
        logger.info("--- Турбо-круг #%d ---", cycle_no)
        try:
            run_single_pass(scraper, store, meta, sender, deadline_mono=deadline_mono)
        except Exception as exc:
            logger.exception("Непредвиденная ошибка в круге #%d (продолжаем работу): %s", cycle_no, exc)

        if _STOP_REQUESTED:
            break

        sleep_sec = TURBO_BASE_SLEEP_SEC + random.uniform(*TURBO_JITTER_RANGE)
        if deadline_mono is not None:
            remaining = deadline_mono - time.monotonic()
            # Если после сна не останется хотя бы 15 сек на новый круг — выходим заранее, чтобы спокойно закоммитить базу
            if remaining < sleep_sec + 15.0:
                logger.info(
                    "Осталось %.1f сек (меньше паузы %.1f сек + запаса на круг) — плавный выход для коммита состояния.",
                    remaining,
                    sleep_sec,
                )
                break

        logger.info("Пауза %.1f сек до следующего круга...", sleep_sec)
        sleep_interruptible(sleep_sec, deadline_mono=deadline_mono)

    logger.info("Мониторинг штатно завершён (кругов выполнено: %d, записей в seen_ids.json: %d).", cycle_no, len(store))
    return 0


if __name__ == "__main__":
    sys.exit(main())
