"""MarketAPI — источник рыночных данных для GiftTracker.

Две стратегии получения флоров и лотов:

* ``mock`` (по умолчанию) — автономный генератор со случайным блужданием
  флоров и потоком новых лотов. Позволяет запустить весь проект без
  внешних ключей и работает в Demo Mode Mini App.

* ``tonapi`` — попытка получить реальные флоры коллекций с tonapi.io
  (адреса коллекций задаются в ``TONAPI_COLLECTIONS``). При любой ошибке
  или отсутствии адреса — автоматический fallback на mock-генератор.

Результаты кэшируются в памяти на ``MARKET_CACHE_TTL_SEC`` секунд (5с),
чтобы десятки пользователей не создавали нагрузку на внешний API.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import random
import re
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

import httpx

from bot.config import Settings
from bot.services.getgems_api import GetgemsAPI

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Пресеты 8 подарков (ЧАСТЬ 2 ТЗ) на РЕАЛЬНЫХ ассетах подарков Telegram.
# Имена подарков — канонические из Telegram Gift Dataset (Genie Lamp,
# Ion Gem, ...); выдуманных «названий коллекций» здесь нет.
#   * image         — обложка коллекции (CDN Fragment, image/webp);
#   * address       — адрес коллекции в TON из метаданных TonAPI;
#   * fragment_slug — слаг для per-model рендеров
#                     https://nft.fragment.com/gift/{slug}-{номер}.webp —
#                     канонические картинки КАЖДОГО конкретного NFT с его
#                     узором/фоном (те же ассеты показывает Getgems);
#   * models_path   — цены флора по каждой модели (атрибут Model) из
#                     датасета: models/{short_name}/prices.json;
#   * supply        — проверенный диапазон существующих номеров.
# Все URL проверены запросами (HTTP 200, image/webp); base_floor — живой
# флор коллекции из датасета на 2026-10-27 (mock-режим стартует от него).
# ----------------------------------------------------------------------
GIFT_PRESETS: dict[str, dict[str, Any]] = {
    "Plush Pepe": {
        "base_floor": 6470.0,
        "asset": "Plush Pepes",
        "image": "https://nft.fragment.com/collection/plushpepe.webp",
        # Реальная коллекция Getgems (Plush Pepes), проверено через TonAPI.
        "address": "0:46fa0e9a864014196a5e7d66f1f83ffdb10f2859bbf2ea9baeabbf14d9ce0d50",
        "address_verified": True,
        "dataset_name": "Plush Pepe",
        "models_path": "models/plush_pepe/prices.json",
        "fragment_slug": "plushpepe", "supply": 2024,
    },
    "Genie Lamp": {
        "base_floor": 38.0,
        # Обложка коллекции, как у остальных подарков (проверено: HTTP 200,
        # image/webp). Раньше здесь стоял рендер одного лота genielamp-1.
        "image": "https://nft.fragment.com/collection/genielamp.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Genie Lamp",
        "models_path": "models/genie_lamp/prices.json",
        "fragment_slug": "genielamp", "supply": 4999,
    },
    "Ion Gem": {
        "base_floor": 74.0,
        "asset": "Ion Gems",
        "image": "https://nft.fragment.com/collection/iongem.webp",
        # Реальная коллекция Ion Gems, проверено через TonAPI.
        "address": "0:cbec731b71ad05b9fae31c5711a222e4122397917a0efef1f681550df09369e2",
        "address_verified": True,
        "dataset_name": "Ion Gem",
        "models_path": "models/ion_gem/prices.json",
        "fragment_slug": "iongem", "supply": 3000,
    },
    "Trapped Heart": {
        "base_floor": 17.6,
        "image": "https://nft.fragment.com/collection/trappedheart.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Trapped Heart",
        "models_path": "models/trapped_heart/prices.json",
        "fragment_slug": "trappedheart", "supply": 4999,
    },
    "Astral Shard": {
        "base_floor": 120.0,
        "image": "https://nft.fragment.com/collection/astralshard.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Astral Shard",
        "models_path": "models/astral_shard/prices.json",
        "fragment_slug": "astralshard", "supply": 4999,
    },
    "Heroic Helmet": {
        "base_floor": 188.88,
        "image": "https://nft.fragment.com/collection/heroichelmet.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Heroic Helmet",
        "models_path": "models/heroic_helmet/prices.json",
        "fragment_slug": "heroichelmet", "supply": 3000,
    },
    "Mousse Cake": {
        "base_floor": 5.3,
        "image": "https://nft.fragment.com/collection/moussecake.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Mousse Cake",
        "models_path": "models/mousse_cake/prices.json",
        "fragment_slug": "moussecake", "supply": 4999,
    },
    "Perfume Bottle": {
        "base_floor": 84.0,
        "image": "https://nft.fragment.com/collection/perfumebottle.webp",
        "address": None, "address_verified": False,
        "dataset_name": "Perfume Bottle",
        "models_path": "models/perfume_bottle/prices.json",
        "fragment_slug": "perfumebottle", "supply": 3000,
    },
}

EXTRA_GIFT_COLLECTIONS: dict[str, dict[str, Any]] = {
    "Resistance Dog": {
        "base_floor": 465.0,
        "asset": "Resistance Dogs",
        "image": "https://nft.fragment.com/collection/resistancedog.webp",
        "address": "0:075827023de994693139142aec3240f4ecb7582258ad209aa2f8860d1e574a12",
        "address_verified": True,
        "dataset_name": "Resistance Dog",
        "models_path": "models/resistance_dog/prices.json",
        "fragment_slug": "resistancedog", "supply": 20000,
    },
    "Mirage Lamp": {
        "base_floor": 4.08,
        "asset": "Mirage Lamps",
        "image": "https://nft.fragment.com/collection/miragelamp.webp",
        "address": "0:3d3a771621bf604600fb2c397f25ce44df8471e03786532403f8b4784cd2844a",
        "address_verified": True,
        "dataset_name": "Mirage Lamp",
        "models_path": "models/mirage_lamp/prices.json",
        "fragment_slug": "miragelamp", "supply": 50000,
    },
    "Fine Pen": {
        "base_floor": 8.44,
        "asset": "Fine Pens",
        "image": "https://nft.fragment.com/collection/finepen.webp",
        "address": "0:42c059da94dd1a1b3a098158a1b4c2d3797b8a3bfb47231abb6dd74d9671f626",
        "address_verified": True,
        "dataset_name": "Fine Pen",
        "models_path": "models/fine_pen/prices.json",
        "fragment_slug": "finepen", "supply": 25000,
    },
}

# Канонические имена подарков, которые раньше были выдуманными алиасами
# (Magic Hat, Diamond Box, ...) — нужны для миграции старых записей в БД.
LEGACY_GIFT_ALIASES: dict[str, str] = {
    "Magic Hat": "Genie Lamp",
    "Diamond Box": "Ion Gem",
    "Heart Box": "Trapped Heart",
    "Golden Star": "Astral Shard",
    "Spaceman": "Heroic Helmet",
    "Birthday Cake": "Mousse Cake",
    "Champagne": "Perfume Bottle",
}

GIFT_NAMES: list[str] = list(GIFT_PRESETS.keys())

# Источники, где флоры и цены по моделям берутся из публичного датасета.
_DATASET_SOURCES = {"giftdataset", "real", "getgems"}


def fragment_model_image(gift_name: str, model_number: int, slug: str | None = None) -> str:
    """Картинка конкретной модели подарка (узор/фон этого NFT).

    Fragment хостит канонические рендеры каждого номера:
    https://nft.fragment.com/gift/{slug}-{номер}.webp — именно их
    отображает Getgems на странице лота. Для подарков вне пресетов
    slug выводится из имени.
    """
    preset = GIFT_PRESETS.get(gift_name) or {}
    resolved = slug or preset.get("fragment_slug") or gift_name.lower().replace(" ", "")
    return f"https://nft.fragment.com/gift/{resolved}-{model_number}.webp"


def friendly_address(raw: str | None) -> str:
    """raw '0:<hex>' -> user-friendly 'EQ...' (base64url + crc16-xmodem).

    Если адрес уже в friendly-формате (EQ/UQ) или не валиден как raw-адрес,
    возвращает строку без изменений.
    """
    if not raw or not isinstance(raw, str):
        return "" if raw is None else str(raw)
    raw = raw.strip()
    if ":" not in raw:
        return raw
    try:
        wc_str, hex_part = raw.split(":", 1)
        wc = int(wc_str)
        if wc not in (0, -1) or len(hex_part) != 64:
            return raw
        payload = bytes([0x11]) + (b"\xff" if wc == -1 else b"\x00") + bytes.fromhex(hex_part)
        crc = 0
        for b in payload:
            crc ^= b << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        return base64.urlsafe_b64encode(payload + crc.to_bytes(2, "big")).decode().rstrip("=")
    except Exception:
        return raw


def getgems_collection_url(gift_name: str) -> str:
    """Живая ссылка на коллекцию подарка в Getgems (или поиск по имени).

    Ведём на адрес только если он проверен: непроверенные адреса ведут на
    чужие коллекции-однодневки, поэтому для них используем поиск.
    """
    preset = GIFT_PRESETS.get(gift_name)
    address = preset.get("address") if preset else None
    if address and preset.get("address_verified"):
        return f"https://getgems.io/collection/{friendly_address(address)}"
    return "https://getgems.io/search?text=" + quote(gift_name)


def getgems_item_url(item_address: str) -> str:
    """Живая ссылка на конкретный NFT-лот в Getgems."""
    return f"https://getgems.io/nft/{friendly_address(item_address)}"


# Маркеты, у которых нет публичной веб-страницы лота: покупка идет
# через их официальный Mini App (проверено: t.me-страницы открываются, HTTP 200).
PORTALS_MARKET_URL = "https://t.me/portals/market?startapp=to_market"
MRKT_MINIAPP_URL = "https://t.me/mrkt/app"
TONNEL_MARKET_URL = "https://t.me/tonnel_network_bot/gift"

# Deep-link на КОНКРЕТНЫЙ гифт в Portals. Формат подсмотрен в их собственном
# share-генераторе (app.portals.tg/assets/index-*.js): formatShareLink строит
# `${publicBotUrl}?startapp=gift_${item.id}`, где publicBotUrl =
# https://t.me/portals_market_bot/market. Открывает Mini App сразу на лоте.
PORTALS_ITEM_URL = "https://t.me/portals_market_bot/market?startapp=gift_{id}"

# MRKT: REST-апи их Mini App (доступно без Cloudflare, нужна сессия по initData).
MRKT_API_BASE = "https://api.tgmrkt.io"

# Getgems: официальный public-api. basic-info — ЕДИНСТВЕННЫЙ keyless-эндпоинт
# (on-sale/updates требуют Authorization), отдаёт живой floor в TON и sales_count.
GETGEMS_PUBLIC_API = "https://api.getgems.io/public-api"

# Fragment (официальная площадка Telegram): аукционы подарков. Страницы
# читаются серверно с браузерным UA (API закрыт). Активный аукцион в сетке
# несет <time datetime> — время конца, и текущую ставку в icon-ton.
FRAGMENT_AUCTIONS_URL = "https://fragment.com/gifts/{slug}?filter=auction"
FRAGMENT_SALES_URL = "https://fragment.com/gifts/{slug}?filter=sale"
FRAGMENT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)"
)


def mrkt_order_url(order_id: str) -> str:
    """Ссылка на ордер-автобай в MRKT Mini App (как в share-ссылках GiftParser)."""
    return f"https://t.me/mrkt/app?startapp={str(order_id).replace('-', '')}"


def tonnel_lot_url(item_id: str | int | None = None) -> str:
    """Ссылка на лот Tonnel Network (официальный Mini App).

    Если передан ID лота — открывает конкретный подарок через ?startapp={id},
    иначе ведет на главную страницу подарков в Tonnel.
    """
    sid = str(item_id or "").strip()
    return f"{TONNEL_MARKET_URL}?startapp={sid}" if sid else TONNEL_MARKET_URL


def mrkt_lot_url(item: dict[str, Any]) -> str:
    """Ссылка на лот MRKT (TGMrkt).

    Веб-версия mrkt.io закрыта Cloudflare (403 без браузера), поэтому
    если API не отдал прямую ссылку — ведем в официальный Mini App.
    """
    url = str(item.get("url") or "").strip()
    return url if url.startswith(("http://", "https://")) else MRKT_MINIAPP_URL


def extract_traits(metadata: dict[str, Any]) -> dict[str, str | None]:
    """Достает атрибуты конкретного NFT (Model/Backdrop/Symbol) из метаданных.

    TonAPI отдает их в ``metadata.attributes``: у Plush Pepe это, например,
    Model=Barcelona, Backdrop=Lemongrass, Symbol=Cap. Именно эти значения
    отличают один лот от другого — без них все карточки «на одно лицо».
    """
    traits: dict[str, str | None] = {"model": None, "backdrop": None, "symbol": None}
    for attr in metadata.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        key = str(attr.get("trait_type") or "").strip().lower()
        value = attr.get("value")
        if key in traits and isinstance(value, str) and value.strip():
            traits[key] = value.strip()
    return traits


def normalize_collection_name(name: str) -> str:
    """Нормализует имя для сопоставления: регистр, пунктуация, пробелы."""
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def name_variants(name: str) -> set[str]:
    """Варианты имени подарка: реестр коллекций использует множественное число.

    Telegram-подарок «Plush Pepe», коллекция — «Plush Pepes»; сравнение
    делается по пересечению вариантов (с «s» и без).
    """
    base = normalize_collection_name(name)
    if not base:
        return set()
    variants = {base}
    if base.endswith("s"):
        variants.add(base[:-1])
    variants.add(base + "s")
    return variants


@dataclass
class Lot:
    """Лот, появившийся на маркетплейсе."""

    gift_name: str
    lot_number: str
    price: float                 # цена продавца в TON
    marketplace_url: str
    listed_at: float = field(default_factory=time.time)  # unix timestamp
    item_address: str | None = None   # адрес NFT в TON (для диплинков Tonkeeper/Getgems)
    image_url: str | None = None      # рендер конкретной модели (CDN Fragment)
    model_number: int | None = None   # номер конкретного экземпляра (узор/фон)
    source: str = "getgems"           # маркетплейс-источник оффера: getgems|tonnel|mrkt
    # Атрибуты конкретного NFT из метаданных (TonAPI: Model/Backdrop/Symbol).
    model: str | None = None
    backdrop: str | None = None
    symbol: str | None = None
    # Флор модели снайпер-лота (сканер Portals): минимум из асков модели по
    # площадкам (Getgems, Portals без самого лота, Fragment) и цены продаж; число
    # других лотов модели на Portals — в model_ref_others. Заполнен только
    # у лота, который встал ниже этого флора, — reference_price поднимает
    # эталон до него для любой коллекции.
    model_ref_price: float | None = None
    model_ref_others: int | None = None
    # Из чего собран model_ref_price: минимумы активных ask по площадкам и
    # средняя цена продаж модели; последние продажи Fragment идут отдельно.
    # Пример: {"portals": TON, "getgems": TON, "fragment": TON,
    # "sale": TON, "recent_sales": [{"date": ..., "price": ...}]}.
    model_ref_sources: dict[str, Any] | None = None
    # Аукционный лот: price — ТЕКУЩАЯ ставка (или минимальная), покупкой
    # она не является; выигрывает тот, кто перебил всех к концу таймера.
    is_auction: bool = False
    auction_end_ts: float | None = None  # unix ts конца аукциона (Fragment)
    # Только для фиксированных лотов из TonAPI. Пустой адрес не подтверждает продажу.
    getgems_sale_address: str | None = None


@dataclass
class TraitPrices:
    """Цены моделей, фонов и символов одной коллекции.

    ``models`` — цена флора для каждой модели (Model), ``backdrops`` и
    ``symbols`` — для фонов и символов. Источник обновляется независимо
    от нашего сканера, поэтому данные кэшируются по TTL.
    """

    models: dict[str, float] = field(default_factory=dict)
    backdrops: dict[str, float] = field(default_factory=dict)
    symbols: dict[str, float] = field(default_factory=dict)
    fetched_at: float = 0.0
    model_source: str = "dataset"
    model_asks: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.models or self.backdrops or self.symbols)


def confirmed_model_floor(sources: Any, floor: float) -> bool:
    """Старые карточки с одними соседями Portals и Fragment не подтверждены."""
    if not isinstance(sources, dict) or sources.get("confirmed") is not True:
        return False
    try:
        anchor = float(sources.get("getgems") or 0)
        cap = float(sources.get("sale_cap") or 0)
        return math.isfinite(anchor) and math.isfinite(cap) and 0 < floor <= min(anchor, cap)
    except (TypeError, ValueError, OverflowError):
        return False


def _liquidity_for(gift_name: str) -> dict[str, str]:
    """Детерминированно назначает статус ликвидности (HIGH/MED/LOW)."""
    digest = int(hashlib.sha256(gift_name.encode("utf-8")).hexdigest(), 16)
    bucket = digest % 10
    if bucket >= 6:
        return {"label": "HIGH", "value": "high"}
    if bucket >= 3:
        return {"label": "MED", "value": "med"}
    return {"label": "LOW", "value": "low"}


class MarketAPI:
    """Асинхронный доступ к флорам и новым лотам с in-memory кэшем."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._getgems_api = GetgemsAPI(settings)
        self._cache_ttl = settings.MARKET_CACHE_TTL_SEC
        self._floors_cache: dict[str, dict[str, Any]] | None = None
        self._floors_cached_at: float = 0.0
        self._lock = asyncio.Lock()
        # Состояние mock random-walk: имя -> {floor, change24h}
        self._mock_state: dict[str, dict[str, float]] = {}
        self._init_mock_state()
        # Реальный поток Getgems: кэш лотов, курсоры страниц и выборка цен
        # для reference-floor (медиана текущих листингов).
        self._tonapi_listings_cache: list[Lot] | None = None
        self._tonapi_listings_cached_at = 0.0
        self._tonapi_cursors: dict[str, int] = {}
        self._price_samples: dict[str, deque[float]] = {}
        # Полный каталог подарков из датасета (все NFT, не только 8 пресетов).
        self._catalog: dict[str, dict[str, Any]] = {}
        # Флоры по атрибутам (Model/Backdrop/Symbol) на коллекцию.
        self._trait_prices: dict[str, TraitPrices] = {}
        # Реально увиденные минимальные аски по моделям: gift -> model ->
        # {"floor": TON, "ts": unix}. Понижают доверчивые флоры датасета.
        self._model_asks: dict[str, dict[str, dict[str, float]]] = {}
        self._model_asks_dirty = False
        self._load_model_asks()
        # TonAPI: троттлинг запросов и пауза после 429 (анонимный лимит — сутки).
        self._tonapi_lock = asyncio.Lock()
        self._tonapi_next_request_at: float = 0.0
        self._tonapi_cooldown_until: float = 0.0
        # Время консенсуса TON (gen_utime мастерчейна) — для сверки end_time
        # аукционов: кэш 60с, чтобы не слать лишний запрос на каждую карточку.
        self._chain_now_utime: float = 0.0
        self._chain_now_at: float = 0.0
        # Адреса коллекций из реестра Tonkeeper и курсор обхода коллекций.
        self._collection_index: dict[str, dict[str, Any]] = {}
        self._collection_index_updated_at: float = 0.0
        self._collection_index_retry_at: float = 0.0
        self._collection_cursor: int = 0
        # Portals: листинги и флоры (публичный API Mini App, без ключа).
        self._portals_cache: list[Lot] | None = None
        self._portals_cached_at: float = 0.0
        self._portals_floors: dict[str, float] = {}
        self._portals_floors_at: float = 0.0
        # Portals: сканер «лот ниже соседних лотов своей модели». Находки
        # копятся в очереди до следующего прохода движка.
        self._portals_ladder_pending: dict[str, Lot] = {}
        self._portals_collections: dict[str, dict[str, str]] = {}  # slug -> {id, name}
        self._portals_collections_at: float = 0.0
        self._portals_model_table: dict[str, float] = {}           # "slug|model" -> флор
        self._portals_model_table_at: float = 0.0
        # Таблица детектора хранит также исчезнувшие лоты. Калькулятору
        # нужны только текущие предложения с датой снимка каждой коллекции.
        self._portals_model_quotes: dict[str, tuple[float, dict[str, float]]] = {}
        # Слаг последней обойдённой коллекции (не номер: список растёт при старте).
        self._portals_sweep_last: str = ""
        self._portals_next_request_at: float = 0.0
        self._portals_cooldown_until: float = 0.0
        self._portals_cooldown_warned: bool = False
        # Кросс-маркет флор модели: (gift, model) -> якоря Fragment и время.
        self._fragment_model_anchors: dict[tuple[str, str], dict[str, Any]] = {}
        self._fragment_model_next_request_at: float = 0.0
        self._sales_lock = asyncio.Lock()
        self._sales_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._next_sales_request = 0.0
        # Живые флоры Getgems из публичного public-api (basic-info, без ключа):
        # датасет замораживается и занижает эталон на 30-70% — сверяемся с
        # живым рынком. Ротация по коллекциям, TTL на коллекцию.
        self._getgems_floors: dict[str, float] = {}
        self._getgems_floors_at: dict[str, float] = {}
        self._getgems_floors_cursor: int = 0
        self._getgems_next_request_at: float = 0.0
        # Снапшоты эталона для поиска сделок: (gift, source) -> (floor, ts).
        # Живой флор обновляется каждые пару минут, а самый дешёвый лот
        # стоит РОВНО на флоре — без лага эталона лента структурно пустая.
        self._ref_snapshots: dict[tuple[str, str], tuple[float, float]] = {}
        # Картинки моделей из листингов Portals: "Gift|model" -> photo_url.
        self._portal_model_images: dict[str, str] = {}
        # Кэп-предупреждения уже показанные: (gift, model) — иначе при каждом
        # проходе одно и то же warning заспамливает журнал (скан раз в 5с).
        self._capped_warned: set[tuple[str, str]] = set()
        # Аукционы Fragment: кэш на TTL + курсор ротации по слагам пресетов.
        self._fragment_cache: list[Lot] | None = None
        self._fragment_cached_at: float = 0.0
        self._fragment_cursor: int = 0
        # Лоты Fragment Fix-Price (filter=sale): тот же механизм ротации.
        self._fragment_sales_cache: list[Lot] | None = None
        self._fragment_sales_cached_at: float = 0.0
        self._fragment_sales_cursor: int = 0
        # Официальные рендеры моделей из датасета (models/<gift>/config.json):
        # gift -> {model_casefold: webp_url}. Негативный результат кэшируется {}.
        self._dataset_model_images: dict[str, dict[str, str]] = {}
        # Маркет-ордера MRKT (автобай): кэш на MRKT_ORDERS_TTL_SEC + флаг,
        # чтобы «токен протух» не спамил лог каждый скан.
        self._mrkt_orders_cache: list[dict[str, Any]] | None = None
        self._mrkt_orders_at: float = 0.0
        self._mrkt_token_warned: bool = False
        # Живой курс TON/USD из TonAPI
        self._ton_usd_rate: float = settings.TON_USD_RATE
        self._ton_usd_rate_cached_at: float = 0.0
        self._load_collection_index_cache()

    def _tonapi_headers(self) -> dict[str, str]:
        """Заголовки для TonAPI: с ключом, если он задан в .env.

        Без ключа действует анонимный лимит, привязанный к IP: на
        выделенном сервере (Oracle и т.п.) этот пул обычно выжжен
        соседями по адресу, и каждый запрос получает 429.
        """
        headers = {"User-Agent": "GiftTracker/1.0", "Accept": "application/json"}
        if self.settings.TONAPI_KEY:
            headers["Authorization"] = f"Bearer {self.settings.TONAPI_KEY}"
        return headers

    async def fetch_ton_usd_rate(self) -> float:
        """Получает живой курс TON/USD из TonAPI (кэш 5 минут, fallback из настроек)."""
        now = time.monotonic()
        if self._ton_usd_rate_cached_at and (now - self._ton_usd_rate_cached_at) < 300:
            return self._ton_usd_rate
        headers = self._tonapi_headers()
        try:
            async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
                resp = await client.get("https://tonapi.io/v2/rates?tokens=ton&currencies=usd")
                if resp.status_code == 200:
                    val = (
                        resp.json()
                        .get("rates", {})
                        .get("TON", {})
                        .get("prices", {})
                        .get("USD")
                    )
                    if isinstance(val, (int, float)) and val > 0:
                        self._ton_usd_rate = round(float(val), 2)
                        self._ton_usd_rate_cached_at = now
                        self.settings.TON_USD_RATE = self._ton_usd_rate
                        return self._ton_usd_rate
        except Exception as exc:
            logger.debug("TON/USD rate fetch failed (%s) — using fallback", exc)
        return self._ton_usd_rate or self.settings.TON_USD_RATE

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    async def get_floors(self) -> dict[str, dict[str, Any]]:
        """Текущие флоры коллекций (реальные или mock, в зависимости от MARKET_SOURCE)."""
        async with self._lock:
            now = time.monotonic()
            source = (self.settings.MARKET_SOURCE or "mock").strip().lower()
            ttl = (
                self.settings.GIFTDATASET_TTL_SEC
                if source == "giftdataset"
                else self._cache_ttl
            )
            if self._floors_cache is not None and (now - self._floors_cached_at) < ttl:
                return self._floors_cache

            floors: dict[str, dict[str, Any]] | None = None
            if source == "giftdataset":
                floors = await self._fetch_giftdataset_floors()
                if floors is not None:
                    # Адреса коллекций — из публичного реестра (раз в неделю),
                    # чтобы сканер видел лоты не только двух коллекций.
                    try:
                        await self.refresh_collection_index()
                    except Exception:  # noqa: BLE001 — реестр не должен ломать флоры
                        logger.exception("Collection registry refresh failed")
                    try:
                        # Живой флор Portals: по нему оцениваются его лоты.
                        await self._merge_portals_floors(floors)
                    except Exception:  # noqa: BLE001 — Portals не должен ломать флоры
                        logger.exception("Portals floors merge failed")
                    try:
                        # Живой флор Getgems (public-api basic-info): датасет
                        # отстал на месяц и занижает эталон — лента пустая.
                        await self._merge_getgems_live_floors(floors)
                    except Exception:  # noqa: BLE001 — Getgems не должен ломать флоры
                        logger.exception("Getgems live floors merge failed")
                if floors is None:
                    # Реальные данные не подменяем демо: лучше отдать прошлый
                    # снимок или пусто, чем показывать выдуманные цены.
                    floors = self._floors_cache
            elif source == "tonapi":
                floors = await self._fetch_tonapi_floors()
                if floors is None:
                    floors = self._floors_cache
            elif source == "mock":
                floors = self._mock_floors()

            if floors is None:
                floors = {}

            self._floors_cache = floors
            self._floors_cached_at = now
            return floors

    async def get_listings(self) -> list[Lot]:
        """Возвращает новые лоты с активных маркетплейсов.

        Активные источники задаются OFFER_SOURCES (getgems,tonnel,mrkt).
        Tonnel и MRKT делают реальные HTTP-запросы к своим API и требуют
        токен сессии (обе площадки за Cloudflare); без токена источник
        отключается с честным логом, поток продолжает идти с остальных.
        """
        lots: list[Lot] = []
        enabled = {s.strip().lower() for s in self.settings.OFFER_SOURCES.split(",") if s.strip()}
        source = (self.settings.MARKET_SOURCE or "mock").strip().lower()

        if "tonnel" in enabled and self.settings.TONNEL_JWT:
            tonnel = await self._fetch_tonnel_listings()
            if tonnel is not None:
                lots.extend(tonnel)
        elif "tonnel" in enabled:
            logger.warning("OFFER_SOURCES includes tonnel, but TONNEL_JWT is empty — source disabled")

        if "mrkt" in enabled and self.settings.MRKT_AUTH_TOKEN:
            mrkt = await self._fetch_mrkt_listings()
            if mrkt is not None:
                lots.extend(mrkt)
        elif "mrkt" in enabled:
            logger.warning("OFFER_SOURCES includes mrkt, but MRKT_AUTH_TOKEN is empty — source disabled")

        # Portals: публичный API Mini App, ключ не нужен.
        if "portals" in enabled:
            lots.extend(await self._fetch_portals_listings())
            # Находки фонового сканера «ниже соседних лотов своей модели»
            # (запускается вместе с движком; вне движка очередь пуста).
            lots.extend(self.drain_portals_ladder_lots())

        if source in {"giftdataset", "real", "getgems"}:
            # Реальный поток: sale-лоты Getgems через TonAPI (без токенов).
            lots.extend(await self._fetch_tonapi_listings())
            # Аукционы Fragment (официальная площадка Telegram): скрейп
            # сетки filter=auction, ротация по слагам, без ключей.
            lots.extend(await self._fetch_fragment_auctions())
            # Фикс-цены Fragment (filter=sale): единственный поток обычных
            # (не-аукционных) лотов, которых нет ни на Portals (всё на
            # флоре), ни на Getgems в скане (срез — минт-порядок).
            lots.extend(await self._fetch_fragment_sales())
        else:
            # Демо-поток: только когда MARKET_SOURCE=mock.
            lots.extend(self._mock_listings(source="getgems"))
        return lots

    # ------------------------------------------------------------------
    # Реальные данные без токенов
    # ------------------------------------------------------------------
    async def _fetch_giftdataset_floors(self) -> dict[str, dict[str, Any]] | None:
        """Флоры TGMrkt/Getgems/Portals из публичного датасета TelegramGifts."""
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(self.settings.GIFTDATASET_URL)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("GiftDataset floors fetch failed (%s) — keeping last snapshot", exc)
            return None
        floors = self._parse_giftdataset_floors(payload)
        if floors:
            logger.info("GiftDataset floors loaded: %d collection(s)", len(floors))
        return floors

    def _parse_giftdataset_floors(self, payload: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
        """Парсит каталог NFT-подарков из официального датасета TelegramGifts.

        В датасете 123 upgraded-подарка; первые 8 сопоставляются
        с display-пресетами бота по имени, остальные наследуют
        картинку/fragment-slug/модели автоматически.
        """
        presets_by_dataset: dict[str, tuple[str, dict[str, Any]]] = {}
        for preset_name, preset in GIFT_PRESETS.items():
            key = str(preset.get("dataset_name") or preset_name).strip().lower()
            presets_by_dataset[key] = (preset_name, preset)

        catalog: dict[str, dict[str, Any]] = {}
        for entry in payload.get("upgraded") or []:
            if not isinstance(entry, dict):
                continue
            full_name = str(entry.get("full_name") or "").strip()
            if not full_name:
                continue
            known = presets_by_dataset.get(full_name.lower())
            preset_name, preset = known if known else (full_name, {})
            if preset_name in catalog:
                continue

            prices: dict[str, float] = {}
            for field_name, label in (
                ("getgems_price_ton", "getgems"),
                ("tgmrkt_price_ton", "tgmrkt"),
                ("portal_price_ton", "portals"),
                ("floor_price_ton", "floor"),
            ):
                value = entry.get(field_name)
                if isinstance(value, (int, float)) and value > 0:
                    prices[label] = round(float(value), 2)
            if not prices:
                continue

            short_name = str(entry.get("short_name") or "").strip()
            regular_id = str(entry.get("regular_id") or "").strip()
            image = preset.get("image")
            if not image and regular_id:
                # Fallback на официальный assets-репозиторий.
                image = (
                    "https://raw.githubusercontent.com/ssamy2/TelegramGiftsAssests/"
                    f"main/webp/by_id/{regular_id}.webp"
                )
            address = preset.get("address") if preset.get("address_verified") else None
            if not address:
                # Подтягиваем верифицированный адрес Tonkeeper (из data/gift_collections.json).
                resolved = self._collection_index.get(preset_name)
                if resolved:
                    address = resolved.get("address")
            models_path = str(entry.get("models") or "").strip()
            if not models_path:
                models_path = f"models/{short_name}/prices.json"
            catalog[preset_name] = {
                "name": preset_name,
                "asset": preset.get("asset") or full_name,
                "image": image,
                "address": address,
                "address_verified": bool(address),
                "dataset_name": full_name,
                "short_name": short_name,
                "regular_id": regular_id,
                "fragment_slug": preset.get("fragment_slug") or short_name.replace("_", ""),
                "models_path": models_path,
                "base_floor": min(prices.values()),
                "floor": min(prices.values()),
                # Исторический тренд не отдаём: фейк 24ч-дельты
                # в API ломает floor_snapshots (None = нет замера).
                "change_24h": None,
                "liquidity": _liquidity_for(preset_name),
                "market_floors": prices,
            }

        if not catalog:
            return None

        # Добавляем верифицированные новые коллекции (Resistance Dog, Mirage Lamp, Fine Pen)
        for extra_name, preset in EXTRA_GIFT_COLLECTIONS.items():
            if extra_name not in catalog:
                bf = float(preset.get("base_floor", 10.0))
                prices = {"floor": bf, "portals": bf, "getgems": bf}
                catalog[extra_name] = {
                    "name": extra_name,
                    "asset": preset.get("asset") or extra_name,
                    "image": preset.get("image"),
                    "address": preset.get("address"),
                    "address_verified": bool(preset.get("address_verified")),
                    "dataset_name": extra_name,
                    "short_name": preset.get("fragment_slug") or extra_name.lower().replace(" ", "_"),
                    "regular_id": "",
                    "fragment_slug": preset.get("fragment_slug") or extra_name.lower().replace(" ", ""),
                    "models_path": preset.get("models_path") or f"models/{extra_name.lower().replace(' ', '_')}/prices.json",
                    "base_floor": bf,
                    "floor": bf,
                    "change_24h": None,
                    "liquidity": _liquidity_for(extra_name),
                    "market_floors": prices,
                }

        self._catalog = catalog
        return {
            name: {
                "floor": info["floor"],
                "change_24h": info["change_24h"],
                "liquidity": info["liquidity"],
                "image": info["image"],
                "address": info["address"],
                "market_floors": info["market_floors"],
            }
            for name, info in catalog.items()
        }

    def get_catalog(self) -> dict[str, dict[str, Any]]:
        """Полный каталог NFT-подарков (пусто, пока датасет не загружен)."""
        return self._catalog

    # ------------------------------------------------------------------
    # Адреса коллекций: публичный реестр Tonkeeper (без ключей и лимитов)
    # ------------------------------------------------------------------
    def _gift_names(self) -> set[str]:
        return {name for name in (set(GIFT_PRESETS) | set(EXTRA_GIFT_COLLECTIONS) | set(self._catalog)) if name}

    def _load_collection_index_cache(self) -> None:
        """Читает кэш адресов с диска (переживает рестарт и экономит запросы)."""
        path = Path(self.settings.GIFT_COLLECTIONS_FILE)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        gifts = payload.get("gifts") if isinstance(payload, dict) else None
        if not isinstance(gifts, dict):
            return
        for gift, info in gifts.items():
            if isinstance(info, dict) and str(info.get("address") or "").startswith("0:"):
                self._collection_index[str(gift)] = {
                    "address": str(info["address"]),
                    "name": str(info.get("name") or ""),
                }
        try:
            self._collection_index_updated_at = float(payload.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            self._collection_index_updated_at = 0.0
        if self._collection_index:
            logger.info("Collection addresses from cache: %d gift(s)", len(self._collection_index))

    def _save_collection_index_cache(self) -> None:
        path = Path(self.settings.GIFT_COLLECTIONS_FILE)
        payload = {
            "updated_at": self._collection_index_updated_at,
            "source": self.settings.GIFT_COLLECTIONS_URL,
            "gifts": self._collection_index,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.warning("Collection address cache write failed (%s)", exc)

    def _match_registry(self, payload: Any) -> dict[str, dict[str, str]]:
        """Сопоставляет записи реестра (address+name) с именами подарков."""
        targets: dict[str, str] = {}
        for gift in self._gift_names():
            for variant in name_variants(gift):
                targets.setdefault(variant, gift)

        found: dict[str, dict[str, str]] = {}
        entries = payload if isinstance(payload, list) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            address = str(entry.get("address") or "").strip()
            if not name or not address.startswith("0:") or len(address) != 66:
                continue
            gift = next(
                (targets[variant] for variant in name_variants(name) if variant in targets),
                None,
            )
            if gift is None:
                continue
            found[gift] = {"address": address, "name": name}
        return found

    async def refresh_collection_index(self, *, force: bool = False) -> int:
        """Обновляет адреса коллекций из публичного реестра (кэш на неделю).

        Реестр Tonkeeper отдает ``[{address, name}]`` — 115 из 123 подарков.
        Именно поэтому лоты перестают ограничиваться двумя коллекциями.
        """
        now = time.time()
        if not force and (now - self._collection_index_updated_at) < self.settings.COLLECTION_INDEX_TTL_SEC:
            return 0
        if not force and time.monotonic() < self._collection_index_retry_at:
            return 0
        self._collection_index_retry_at = time.monotonic() + self.settings.COLLECTION_INDEX_RETRY_SEC

        headers = {"User-Agent": "GiftTracker/1.0", "Accept": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=20.0, headers=headers) as client:
                resp = await client.get(self.settings.GIFT_COLLECTIONS_URL)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Collection registry fetch failed (%s) — cached addresses stay", exc)
            return 0

        found = self._match_registry(payload)
        added = 0
        for gift, info in found.items():
            current = self._collection_index.get(gift)
            if current and current.get("address") == info["address"]:
                continue
            self._collection_index[gift] = info
            added += 1

        self._collection_index_updated_at = time.time()
        self._save_collection_index_cache()
        self._apply_collection_addresses()
        logger.info(
            "Collection registry: %d gift(s) matched, %d new/changed, %d known in total",
            len(found),
            added,
            len(self._collection_index),
        )
        return added

    def _apply_collection_addresses(self) -> None:
        """Проставляет найденные адреса в каталог (для сканера и ссылок Getgems)."""
        for name, info in self._catalog.items():
            if info.get("address"):
                continue
            resolved = self._collection_index.get(name)
            if resolved:
                info["address"] = resolved["address"]
                info["address_verified"] = True

    # ------------------------------------------------------------------
    # Portals (portals.tg) — публичный API Mini App, без ключа
    # ------------------------------------------------------------------
    @staticmethod
    def _portal_slug(name: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(name).lower())

    def _gift_by_name(self, name: str) -> str | None:
        """Сопоставляет имя подарка из Portals с ключом каталога."""
        targets: dict[str, str] = {}
        for gift in self._gift_names():
            for variant in name_variants(gift):
                targets.setdefault(variant, gift)
        return next((targets[v] for v in name_variants(name) if v in targets), None)

    def _gift_by_slug(self, slug: str) -> str | None:
        key = self._portal_slug(slug)
        for gift in self._gift_names():
            if self._portal_slug(gift) in (key, key.rstrip("s")):
                return gift
        return None

    async def _fetch_portals_floors(self) -> dict[str, float]:
        """Флоры коллекций из Portals (123 записи, ключ не нужен)."""
        now = time.monotonic()
        if self._portals_floors and (now - self._portals_floors_at) < self.settings.PORTALS_FLOORS_TTL_SEC:
            return self._portals_floors
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(f"{self.settings.PORTALS_API_BASE}/collections/floors")
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Portals floors fetch failed (%s)", exc)
            return self._portals_floors

        result: dict[str, float] = {}
        raw_floors = payload.get("floorPrices") or {}
        if any(not self._gift_by_slug(str(slug)) for slug in raw_floors):
            await self._portals_collection_list()
        for slug, raw in raw_floors.items():
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            gift = self._gift_by_slug(str(slug)) or (self._portals_collections.get(slug) or {}).get("name")
            if gift:
                result[gift] = round(value, 2)
        self._portals_floors = result
        self._portals_floors_at = now
        logger.info("Portals floors: %d collection(s)", len(result))
        return result

    async def _merge_portals_floors(self, floors: dict[str, dict[str, Any]]) -> None:
        """Добавляет флор Portals в ``market_floors`` — по нему считаются его лоты."""
        portals = await self._fetch_portals_floors()
        for gift_name, floor in portals.items():
            info = floors.get(gift_name)
            if not info:
                # Новые коллекции появляются в Portals раньше датасета.
                slug = next((s for s, c in self._portals_collections.items() if c["name"] == gift_name), None)
                if not slug or not re.fullmatch(r"[a-z0-9]+", slug):
                    continue
                address = (self._collection_index.get(gift_name) or {}).get("address")
                info = {
                    "floor": floor, "change_24h": None, "liquidity": _liquidity_for(gift_name),
                    "image": f"https://nft.fragment.com/collection/{slug}.webp",
                    "address": address, "market_floors": {"portals": floor},
                }
                self._catalog[gift_name] = {
                    **info, "name": gift_name, "asset": gift_name, "short_name": slug,
                    "fragment_slug": slug, "base_floor": floor, "address_verified": bool(address),
                }
                floors[gift_name] = info
            market_floors = dict(info.get("market_floors") or {})
            market_floors["portals"] = round(float(floor), 2)
            info["market_floors"] = market_floors
            self._recompute_global_floor(gift_name, info)

    # ------------------------------------------------------------------
    # Живые флоры Getgems (public-api basic-info, без ключа)
    # ------------------------------------------------------------------
    async def _fetch_getgems_floor(self, address: str) -> float | None:
        """Живой флор коллекции Getgems (TON) из public-api basic-info.

        Keyless-эндпоинт официального API. None — сеть/ошибка/неизвестный
        адрес: флор не трогаем, остаётся датасетный (мёртвый, но лучше нуля).
        """
        friendly = friendly_address(address)
        if not friendly or ":" in friendly:
            return None
        url = f"{GETGEMS_PUBLIC_API}/v1/collection/basic-info/{friendly}"
        try:
            async with httpx.AsyncClient(
                timeout=12.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            logger.debug("Getgems basic-info failed for %s (%s)", friendly[:16], exc)
            return None
        if resp.status_code != 200:
            return None
        try:
            floor = float(((resp.json().get("response") or {}).get("floor")) or 0.0)
        except (ValueError, TypeError):
            return None
        return floor if floor > 0 else None

    async def _merge_getgems_live_floors(self, floors: dict[str, dict[str, Any]]) -> None:
        """Перекрывает getgems-флор датасета ЖИВЫМ флором Getgems.

        Датасет ssamy2 обновлялся последний раз 18.11: флоры занижены на
        30-70% (Ice Creams: датасет 4.78 против живых 6.99), из-за чего
        скан считает ВСЕ лоты «дороже эталона» и лента месяцами пустая.
        Ротация: N коллекций за проход, флор каждой обновляется раз в
        GETGEMS_FLOORS_TTL_SEC. Пока живого нет — остаётся датасетный.
        """
        # 1) Накатываем ВСЕ уже известные живые флоры: каталог из датасета
        # пересобирается каждые GIFTDATASET_TTL_SEC и стирает их — без
        # пере-наката через 2 минуты все коллекции снова с замороженным
        # эталоном и лента опять пустая.
        for known_name, known_floor in self._getgems_floors.items():
            info = floors.get(known_name)
            if not info:
                continue
            market_floors = dict(info.get("market_floors") or {})
            market_floors["getgems"] = round(float(known_floor), 2)
            info["market_floors"] = market_floors
            self._recompute_global_floor(known_name, info)

        # 2) Добираем ротацией недостающие (N коллекций за проход).
        now = time.monotonic()
        per_pass = max(1, int(self.settings.GETGEMS_FLOORS_PER_PASS))
        ttl = float(self.settings.GETGEMS_FLOORS_TTL_SEC)
        names = [name for name, info in floors.items() if info.get("address")]
        if not names:
            return
        start = self._getgems_floors_cursor % len(names)
        candidates: list[str] = []
        # Просматриваем не более 4*per_pass кандидатов: свежие пропускаем,
        # чтобы курсор не застревал на коллекциях, обновлённых минуту назад.
        for i in range(min(len(names), per_pass * 4)):
            name = names[(start + i) % len(names)]
            if now - self._getgems_floors_at.get(name, 0.0) >= ttl:
                candidates.append(name)
            if len(candidates) >= per_pass:
                break
        for name in candidates:
            delay = self._getgems_next_request_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._getgems_next_request_at = (
                time.monotonic() + float(self.settings.GETGEMS_FLOORS_MIN_INTERVAL_SEC)
            )
            address = str((floors.get(name) or {}).get("address") or "")
            floor = await self._fetch_getgems_floor(address)
            self._getgems_floors_at[name] = time.monotonic()
            if floor is None:
                continue
            self._getgems_floors[name] = floor
            info = floors.get(name)
            if not info:
                continue
            market_floors = dict(info.get("market_floors") or {})
            market_floors["getgems"] = round(floor, 2)
            info["market_floors"] = market_floors
            self._recompute_global_floor(name, info)
        self._getgems_floors_cursor = (start + len(candidates)) % len(names)

    def _recompute_global_floor(self, gift_name: str, info: dict[str, Any]) -> None:
        """Общий флор = min ЖИВЫХ флоров (getgems/portals).

        Замороженные tgmrkt-флоры (MRKT закрыт с 25.11) и датасетный
        floor_price не участвуют: иначе общий флор снова занижен и сделки
        исчезают. Если живых нет — оставляем датасетный floor как fallback.
        """
        live: list[float] = []
        g = self._getgems_floors.get(gift_name)
        p = self._portals_floors.get(gift_name)
        if g and float(g) > 0:
            live.append(float(g))
        if p and float(p) > 0:
            live.append(float(p))
        if live:
            info["floor"] = round(min(live), 2)

    def _parse_portals_items(self, items: list[dict[str, Any]]) -> list[Lot]:
        """Листинги Portals -> Lot (цена, номер, модель/фон/символ, картинка)."""
        lots: list[Lot] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "") != "listed":
                continue
            try:
                price = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            gift = self._gift_by_name(str(item.get("name") or ""))
            item_id = str(item.get("id") or "")
            if gift is None or not item_id:
                continue
            number = item.get("external_collection_number")
            model_number = int(number) if isinstance(number, int) else None
            attrs = {
                str(attr.get("type")): attr.get("value")
                for attr in (item.get("attributes") or [])
                if isinstance(attr, dict)
            }
            model = str(attrs["model"]) if attrs.get("model") else None
            photo = item.get("photo_url") or None
            # Запоминаем рендер модели — пикер калькулятора показывает его в списке.
            if model and photo:
                self._portal_model_images[f"{gift}|{model.lower()}"] = str(photo)
            lots.append(
                Lot(
                    gift_name=gift,
                    lot_number=f"#{model_number}" if model_number else "#----",
                    price=round(price, 2),
                    # У Portals нет веб-страницы лота: открываем их Mini App
                    # сразу на этом гифте (deep-link их собственного
                    # share-генератора, ?startapp=gift_<id>).
                    marketplace_url=PORTALS_ITEM_URL.format(id=item_id),
                    image_url=photo,
                    model_number=model_number,
                    source="portals",
                    model=model,
                    backdrop=str(attrs["backdrop"]) if attrs.get("backdrop") else None,
                    symbol=str(attrs["symbol"]) if attrs.get("symbol") else None,
                )
            )
        return lots

    def portal_model_image(self, gift_name: str, model: str) -> str | None:
        """Рендер модели из листингов Portals (если такой лот ещё встречался)."""
        return self._portal_model_images.get(f"{gift_name}|{str(model).lower()}")

    async def fetch_portals_item(self, item_id: str) -> dict[str, Any] | None:
        """Один лот Portals по id — для перепроверки ленты.

        Portals не отдает маркер аукциона в /nfts/search (price там и для
        аукциона = текущая ставка), поэтому единственный способ понять, что
        сделка устарела — переспросить сам предмет: статус и живую цену.
        None = сеть/API недоступны (наугад ничего не удаляем).

        Запрос идёт в общем темпе Portals (PORTALS_LADDER_REQUEST_INTERVAL_SEC):
        сверка ленты переспрашивает карточки подряд, а без паузы Portals
        отвечает 429 и сверка молча не находит ни одной живой сделки.
        """
        if not await self._portals_wait():
            return None
        try:
            async with httpx.AsyncClient(
                timeout=10.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(f"{self.settings.PORTALS_API_BASE}/nfts/{item_id}")
        except httpx.HTTPError:
            return None
        if resp.status_code == 429:
            self._portals_note_rate_limit()
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------
    # Portals: лот ниже флора своей модели по площадкам (снайпер)
    # ------------------------------------------------------------------
    def _portals_in_cooldown(self) -> bool:
        return time.monotonic() < self._portals_cooldown_until

    def _portals_note_rate_limit(self) -> None:
        """429 от Portals: общий темп делит лимит со сканером — отдыхаем."""
        pause = float(self.settings.PORTALS_LADDER_COOLDOWN_ON_429_SEC)
        self._portals_cooldown_until = time.monotonic() + pause
        if not self._portals_cooldown_warned:
            self._portals_cooldown_warned = True
            logger.warning("Portals rate limit (429) — requests paused %.0fs", pause)

    async def _portals_wait(self) -> bool:
        """Общий темп запросов сканера к Portals; False = отдыхаем после 429."""
        now = time.monotonic()
        if now < self._portals_cooldown_until:
            return False
        delay = self._portals_next_request_at - now
        if delay > 0:
            await asyncio.sleep(delay)
        self._portals_next_request_at = (
            time.monotonic() + float(self.settings.PORTALS_LADDER_REQUEST_INTERVAL_SEC)
        )
        return True

    async def _portals_get(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """GET к API Portals. None = сеть/ошибка/лимит — вызвавший ничего не меняет."""
        if not await self._portals_wait():
            return None
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(
                    f"{self.settings.PORTALS_API_BASE}{path}", params=params
                )
        except httpx.HTTPError as exc:
            logger.debug("Portals %s failed (%s)", path, exc)
            return None
        if resp.status_code == 429:
            self._portals_note_rate_limit()
            return None
        self._portals_cooldown_warned = False
        if resp.status_code != 200:
            logger.debug("Portals %s HTTP %s", path, resp.status_code)
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    async def _portals_collection_list(self) -> dict[str, dict[str, str]]:
        """Каталог коллекций Portals (slug -> {id, name}); кэш как у реестра адресов."""
        now = time.monotonic()
        if self._portals_collections and (
            now - self._portals_collections_at
        ) < self.settings.COLLECTION_INDEX_TTL_SEC:
            return self._portals_collections
        result: dict[str, dict[str, str]] = {}
        for offset in (0, 150):
            data = await self._portals_get("/collections", {"limit": 150, "offset": offset})
            if data is None:
                break
            rows = data.get("collections") or []
            for row in rows:
                if isinstance(row, dict) and row.get("id") and row.get("short_name"):
                    result[str(row["short_name"])] = {
                        "id": str(row["id"]),
                        "name": str(row.get("name") or ""),
                    }
            if len(rows) < 150:
                break
        if result:
            self._portals_collections = result
            self._portals_collections_at = now
        return self._portals_collections

    def _portals_gift_slugs(self) -> list[str]:
        """Слаги коллекций Portals, которые есть в нашем каталоге."""
        return [
            slug
            for slug, col in self._portals_collections.items()
            if self._gift_by_name(col["name"])
        ]

    def _portals_collection_for_gift(self, gift_name: str) -> dict[str, str] | None:
        for col in self._portals_collections.values():
            if self._gift_by_name(col["name"]) == gift_name:
                return col
        return None

    def _store_portals_quotes(self, slug: str, info: dict[str, Any]) -> dict[str, float]:
        """Кэшируем только текущие предложения, без пропавших лотов."""
        quotes: dict[str, float] = {}
        for row in info.get("models") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            try:
                floor = float(row.get("floor_price"))
            except (TypeError, ValueError, OverflowError):
                continue
            if name and math.isfinite(floor) and floor > 0:
                quotes[name] = min(floor, quotes.get(name, floor))
        self._portals_model_quotes[slug] = (time.monotonic(), quotes)
        return quotes

    async def _fetch_portals_model_table(self) -> dict[str, float] | None:
        """Снимок флоров всех моделей каталога: "slug|model" -> TON.

        None — снимок не состоялся (сеть, лимит): прошлый снимок остаётся
        базой сравнения, иначе падения между снимками потеряются. Кусок,
        который не доставнулся, тоже не стирает базу — его флоры берутся
        из прошлого снимка.
        """
        slugs = self._portals_gift_slugs()
        if not slugs:
            return None
        chunk = max(1, int(self.settings.PORTALS_LADDER_TABLE_CHUNK))
        table: dict[str, float] = {}
        for start in range(0, len(slugs), chunk):
            data = await self._portals_get(
                "/collections/filters",
                {"short_names": ",".join(slugs[start : start + chunk])},
            )
            if data is None:
                if self._portals_in_cooldown():
                    return None
                continue
            for slug, info in (data.get("collections") or {}).items():
                if not isinstance(info, dict):
                    continue
                for name, floor in self._store_portals_quotes(slug, info).items():
                    table[f"{slug}|{name}"] = floor
        if not table:
            return None
        for key, floor in self._portals_model_table.items():
            table.setdefault(key, floor)
        return table

    @staticmethod
    def _portals_row_model(row: dict[str, Any]) -> str | None:
        for attr in row.get("attributes") or []:
            if isinstance(attr, dict) and attr.get("type") == "model" and attr.get("value"):
                return str(attr["value"])
        return None

    @staticmethod
    def _portals_lot_id(marketplace_url: str) -> str:
        """id лота Portals из его deep-link (пусто — ссылка не нашего формата)."""
        match = re.search(r"startapp=gift_([0-9a-fA-F-]{36})", str(marketplace_url or ""))
        return match.group(1).lower() if match else ""

    @staticmethod
    def _portals_listed_ts(row: dict[str, Any]) -> float:
        """Unix-время выставления лота (Portals ``listed_at``); 0.0 — неизвестно."""
        raw = str(row.get("listed_at") or "").strip()
        if not raw:
            return 0.0
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()

    def _ladder_lots(self, rows: list[dict[str, Any]]) -> list[Lot]:
        """Кандидаты снайпера из выдачи «дешёвые сначала».

        Кандидат — самый дешёвый лот своей модели, ниже ближайшего из
        минимум PORTALS_LADDER_MIN_OTHERS других лотов этой модели на порог
        снайпера. Это только триггер: цена соседа на одном рынке ещё не флор
        модели (тонкий рынок = хотелки), эталон кандидату собирает
        ``_ladder_deals`` по площадкам и продажам.
        """
        threshold = float(self.settings.SNIPER_THRESHOLD_PCT)
        min_others = max(1, int(self.settings.PORTALS_LADDER_MIN_OTHERS))
        by_model: dict[tuple[str, str], list[Lot]] = {}
        for lot in self._parse_portals_items(rows):
            if lot.model:
                by_model.setdefault((lot.gift_name, lot.model), []).append(lot)
        undercuts: list[Lot] = []
        for group in by_model.values():
            group.sort(key=lambda lot: lot.price)
            first, others = group[0], group[1:]
            if len(others) < min_others or others[0].price <= 0:
                continue
            if (others[0].price - first.price) / others[0].price * 100 < threshold:
                continue
            first.model_ref_price = round(others[0].price, 2)
            first.model_ref_others = len(others)
            undercuts.append(first)
        return undercuts

    async def _ladder_deals(self, rows: list[dict[str, Any]]) -> list[Lot]:
        """Кандидаты лестницы, подтверждённые обязательной книгой Getgems.

        Сигнал формируется только при доступном минимуме Model из Getgems,
        который агрегирует аски Portals/MRKT/Getgems. Fragment asks и реальные
        продажи модели уточняют этот минимум; недоступный Getgems — пропуск.
        """
        threshold = float(self.settings.SNIPER_THRESHOLD_PCT)
        deals: list[Lot] = []
        for lot in self._ladder_lots(rows):
            reference = await self.model_floor_reference(
                lot.gift_name,
                str(lot.model),
                portals_ask=lot.model_ref_price,
                others=lot.model_ref_others,
            )
            floor = float((reference or {}).get("ref") or 0.0)
            if reference is None or floor <= 0:
                continue  # данные не достались — проверим следующим обходом
            if not confirmed_model_floor(reference, floor):
                continue
            if (floor - lot.price) / floor * 100 < threshold:
                continue  # дешевле соседей на Portals, но не дешевле рынка
            lot.model_ref_price = floor
            lot.model_ref_sources = reference
            deals.append(lot)
        return deals

    @staticmethod
    def describe_floor_sources(sources: dict[str, Any] | None) -> str:
        """Якоря флора модели одной строкой для журнала сканера."""
        if not sources:
            return ""
        parts = []
        for key in ("portals", "getgems", "fragment", "sale"):
            price = sources.get(key)
            if price:
                parts.append(f"{key} {float(price):g}")
        return " · ".join(parts)

    def _queue_ladder_lot(self, lot: Lot) -> bool:
        """Первая находка задаёт эталон: повторная сверка не затирает его соседом подешевле.

        True — лот новый (ещё не ждал движка), False — уже стоит в очереди.
        """
        if lot.marketplace_url in self._portals_ladder_pending:
            return False
        self._portals_ladder_pending[lot.marketplace_url] = lot
        while len(self._portals_ladder_pending) > 500:
            self._portals_ladder_pending.pop(next(iter(self._portals_ladder_pending)))
        logger.info(
            "Portals model undercut: %s %s / %s — %.2f TON vs model floor %.2f TON (%s)",
            lot.gift_name,
            lot.lot_number,
            lot.model,
            lot.price,
            float(lot.model_ref_price or 0.0),
            self.describe_floor_sources(lot.model_ref_sources),
        )
        return True

    def drain_portals_ladder_lots(self) -> list[Lot]:
        """Забирает находки сканера, накопленные с прошлого прохода движка."""
        lots = list(self._portals_ladder_pending.values())
        self._portals_ladder_pending.clear()
        return lots

    # ------------------------------------------------------------------
    # Флор модели по площадкам: Getgems, Portals и Fragment
    # ------------------------------------------------------------------
    def _fragment_slug_for_gift(self, gift_name: str) -> str | None:
        """Слаг коллекции на Fragment (каталог датасета, иначе пресет)."""
        info = (self._catalog or {}).get(gift_name) or {}
        slug = info.get("fragment_slug") or (GIFT_PRESETS.get(gift_name) or {}).get("fragment_slug")
        return str(slug) if slug else None

    async def _fragment_model_wait(self) -> None:
        """Темп запросов страниц моделей Fragment (страницы по ~600 КБ)."""
        delay = self._fragment_model_next_request_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._fragment_model_next_request_at = (
            time.monotonic() + float(self.settings.FRAGMENT_MODEL_REQUEST_DELAY_SEC)
        )

    @staticmethod
    def _fragment_grid_rows(html: str, slug: str, model: str) -> list[tuple[int, float, str, str]]:
        """Сетка Fragment -> [(номер, TON, дата, статус)]; без цены — 0.0.

        Статус: "sale" — лот в продаже (tm-status-avail, «For sale»; таймер
        аукциона рядом с ценой покупке не мешает — на странице «Buy for»),
        "sold" — продан. Неизвестные статусы пропускаем. Дата — datetime тега <time>.
        """
        rows: list[tuple[int, float, str, str]] = []
        item_re = re.compile(
            r'<a href="/gift/' + re.escape(slug) + r'-(\d+)\?([^"]*)" class="tm-grid-item">(.*?)</a>',
            re.S,
        )
        for num, query, body in item_re.findall(html):
            # При проигнорированном фильтре Fragment возвращает всю коллекцию.
            # В каждой ссылке должен остаться ровно один выбранный Model.
            filters = parse_qs(unescape(query), keep_blank_values=True).get("attr[Model]", [])
            if len(filters) != 1:
                continue
            try:
                if json.loads(filters[0]) != [model]:
                    continue
            except ValueError:
                continue
            price_match = re.search(r'icon-ton">\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*<', body)
            date_match = re.search(r'<time datetime="([^"]+)"', body)
            try:
                price = float(price_match.group(1).replace(",", "")) if price_match else 0.0
            except ValueError:
                price = 0.0
            if re.search(r'tm-status-avail">\s*For sale\s*<', body):
                status = "sale"
            elif re.search(r'tm-status-unavail">\s*Sold\s*<', body):
                status = "sold"
            else:
                continue
            rows.append((int(num), price, (date_match.group(1) if date_match else ""), status))
        return rows

    async def _fetch_fragment_model_page(
        self, slug: str, model: str, *, sold: bool
    ) -> list[tuple[int, float, str, str]] | None:
        """Страница модели на Fragment: в продаже (дешёвые сначала) или проданные (свежие сначала).

        Фильтр модели сайт передаёт JSON-массивом — ``attr[Model]=["Krueger"]``;
        голое имя Fragment молча игнорирует и отдаёт всю коллекцию.
        None — сеть/ошибка страницы.
        """
        params: dict[str, str] = {"attr[Model]": json.dumps([model])}
        params.update({"filter": "sold", "sort": "ending"} if sold else {"filter": "sale", "sort": "price_asc"})
        await self._fragment_model_wait()
        try:
            async with httpx.AsyncClient(
                timeout=20.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
            ) as client:
                resp = await client.get(f"https://fragment.com/gifts/{slug}", params=params)
        except httpx.HTTPError as exc:
            logger.debug("Fragment model page %s/%s failed (%s)", slug, model, exc)
            return None
        if resp.status_code != 200:
            logger.debug("Fragment model page %s/%s HTTP %s", slug, model, resp.status_code)
            return None
        return self._fragment_grid_rows(resp.text, slug, model)

    async def _fetch_fragment_model_anchors(self, gift_name: str, model: str) -> dict[str, Any] | None:
        """Якоря модели на Fragment: {"fragment": аск, "sales": [(день, TON)]}.

        ``fragment`` = самый дешёвый лот модели в продаже (0.0 — лотов нет);
        ``sales`` — продажи модели, свежие первыми. None — данные не достались
        (нет слага, сеть, лимит); неудача кэшируется на минуту, чтобы не
        долбить недоступный хост каждым кандидатом.
        """
        key = (gift_name, model)
        now = time.monotonic()
        cached = self._fragment_model_anchors.get(key)
        if cached:
            ttl = 60.0 if cached.get("failed") else float(self.settings.MODEL_FLOOR_CACHE_SEC)
            if now - cached["ts"] < ttl:
                return None if cached.get("failed") else cached
        slug = self._fragment_slug_for_gift(gift_name)
        if not slug:
            return None
        asks = await self._fetch_fragment_model_page(slug, model, sold=False)
        sold_rows = await self._fetch_fragment_model_page(slug, model, sold=True)
        if asks is None and sold_rows is None:
            anchors: dict[str, Any] = {"ts": now, "failed": True}
        else:
            # Сначала сортируем по моменту сделки. Сортировка по дню и цене
            # выводила самую дорогую продажу дня вместо последней.
            dated_sales = []
            seen_sales = set()
            checked_at = datetime.now(timezone.utc)
            for number, price, stamp, status in sold_rows or []:
                if status != "sold" or not math.isfinite(price) or price <= 0 or not stamp:
                    continue
                try:
                    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                moment = moment.astimezone(timezone.utc)
                if moment > checked_at or (number, moment) in seen_sales:
                    continue
                seen_sales.add((number, moment))
                dated_sales.append((moment, price))
            dated_sales.sort(key=lambda pair: pair[0], reverse=True)
            sales = [(moment.date().isoformat(), price) for moment, price in dated_sales]
            anchors = {
                "ts": now,
                "fragment": min(
                    (price for _, price, _, status in (asks or [])
                     if status == "sale" and math.isfinite(price) and price > 0),
                    default=0.0,
                ),
                "sales": sales,
                "recent_sales": [
                    {"date": day, "price": round(float(price), 2)}
                    for day, price in sales[:3]
                ],
            }
        if len(self._fragment_model_anchors) > 4000:
            self._fragment_model_anchors = dict(
                sorted(self._fragment_model_anchors.items(), key=lambda kv: -kv[1]["ts"])[:2000]
            )
        self._fragment_model_anchors[key] = anchors
        return None if anchors.get("failed") else anchors

    @staticmethod
    def _parse_model_sales(data: Any, gift: str, model: str) -> list[dict[str, Any]]:
        """Принимаем только сделки нужной коллекции и модели с ценой в TON."""
        if not isinstance(data, dict):
            return []

        def matches(row: dict[str, Any]) -> bool:
            return all(
                isinstance(row.get(key), str)
                and row[key].strip().replace("’", "'").casefold() == expected.strip().replace("’", "'").casefold()
                for key, expected in (("collection", gift), ("model", model))
            )

        if not matches(data) or not isinstance(data.get("sales"), list):
            return []
        now = datetime.now(timezone.utc)
        sales = []
        seen = set()
        for row in data["sales"]:
            if not isinstance(row, dict) or not matches(row):
                continue
            venue = row.get("marketplace")
            if venue not in ("Portals", "MRKT", "Getgems", "GetGems", "Fragment", "Tonnel", "Telegram"):
                continue
            try:
                stamp = datetime.fromisoformat(str(row.get("sold_at")).replace("Z", "+00:00"))
                number = int(row.get("number"))
                price = float(row.get("price_ton"))
            except (TypeError, ValueError, OverflowError):
                continue
            if stamp.tzinfo is None or stamp > now or number < 1 or not math.isfinite(price) or price <= 0:
                continue
            stamp = stamp.astimezone(timezone.utc)
            key = (number, stamp)
            if key in seen or isinstance(row.get("price_ton"), bool):
                continue
            seen.add(key)
            sales.append({"date": stamp.date().isoformat(), "sold_at": stamp.isoformat(),
                          "price": round(price, 2), "market": venue, "number": number})
        return sorted(sales, key=lambda sale: sale["sold_at"], reverse=True)

    async def model_sales(self, gift: str, model: str) -> list[dict[str, Any]]:
        """Публичная история Ygift. Передаём только название подарка и модели."""
        key = (gift, model)
        expires, cached = self._sales_cache.get(key, (0, []))
        if expires > time.monotonic():
            return cached
        # Ограничиваем очередь запросов при быстрой смене моделей в Mini App.
        try:
            await asyncio.wait_for(self._sales_lock.acquire(), timeout=4)
        except asyncio.TimeoutError:
            return []
        try:
            now = time.monotonic()
            expires, cached = self._sales_cache.get(key, (0, []))
            if expires > now:
                return cached
            # Общая квота Ygift — 60 запросов в минуту на IP, на VPS два процесса.
            if self._next_sales_request - now > 3:
                return []
            await asyncio.sleep(max(0, self._next_sales_request - now))
            self._next_sales_request = time.monotonic() + 2.1
            rows = []
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    resp = await client.post(
                        "https://ygift.app/mcp",
                        headers={"Accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                            "name": "recent_sales", "arguments": {"collection": gift, "model": model, "limit": 10},
                        }},
                    )
                    if resp.status_code == 429:
                        self._next_sales_request = time.monotonic() + 60
                    if resp.status_code == 200:
                        payload = resp.json()
                        result = payload.get("result") if isinstance(payload, dict) else None
                        if isinstance(result, dict) and not result.get("isError"):
                            rows = self._parse_model_sales(result.get("structuredContent"), gift, model)
            except (httpx.HTTPError, ValueError):
                logger.debug("Sales unavailable for %s / %s", gift, model)
            if len(self._sales_cache) >= 1000:
                self._sales_cache.pop(next(iter(self._sales_cache)))
            self._sales_cache[key] = (time.monotonic() + (300 if rows else 60), rows)
            return rows
        finally:
            self._sales_lock.release()

    def _sale_limit(self, rows: list[dict[str, Any]]) -> dict[str, float]:
        """Потолок оценки перепродажи по последним сделкам, без наценки."""
        count = int(self.settings.MODEL_SALE_MIN_POINTS)
        cutoff = (datetime.now(timezone.utc) - timedelta(
            days=int(self.settings.MODEL_SALE_WINDOW_DAYS) - 1
        )).date().isoformat()
        sample = [row["price"] for row in rows if row["date"] >= cutoff][:count]
        if len(sample) < count:
            return {}
        mean = statistics.mean(sample)
        return {"sale": round(mean, 2), "sale_cap": round(min(mean, statistics.median(sample)), 2)}

    async def model_floor_reference(
        self, gift_name: str, model: str, *, portals_ask: float | None, others: int = 0
    ) -> dict[str, Any] | None:
        """Флор модели по всей книге Getgems, Portals, Fragment и продажам.

        Getgems обязателен: его минимум модели объединяет собственные и
        off-chain листинги (включая Portals/MRKT). Если он недоступен, эталон
        не строим — локальные соседи не могут подтвердить сами себя.
        Цена сравнения требует свежих продаж именно этой модели.
        Аск Fragment может только понизить её.
        """
        if not model or not model.strip():
            return None

        catalog_info = (self._catalog or {}).get(gift_name) or {}
        address = catalog_info.get("address")
        if not address:
            address = (self._collection_index.get(gift_name) or {}).get("address")
        getgems = await self._getgems_api.model_floor(gift_name, model, address=address)
        if getgems is None:
            return None

        getgems_floor = float(getgems.get("floor") or 0.0)
        if not math.isfinite(getgems_floor) or getgems_floor <= 0:
            return None
        sources: dict[str, Any] = {
            "portals": round(float(portals_ask), 2) if portals_ask else None,
            "getgems": round(getgems_floor, 2),
            "others": int(others or 0),
        }
        reference = getgems_floor
        by = "getgems"
        if portals_ask and 0 < float(portals_ask) < reference:
            reference, by = float(portals_ask), "portals"

        anchors = await self._fetch_fragment_model_anchors(gift_name, model)
        if anchors is not None:
            fragment = float(anchors.get("fragment") or 0.0)
            if fragment > 0:
                far_ask = fragment > reference * float(self.settings.MODEL_FLOOR_MARKET_RATIO)
                if not far_ask:
                    sources["fragment"] = round(fragment, 2)
                    if fragment < reference:
                        reference, by = fragment, "fragment"

        # Getgems может показывать тот же следующий лот, что и Portals.
        # Сравнивать с ним можно только при подтверждении продажами модели.
        rows = await self.model_sales(gift_name, model)
        if rows:
            sources["recent_sales"] = rows[:3]
            sources["sales_source"] = "ygift"
        elif anchors:
            rows = [{"date": day, "price": price} for day, price in anchors.get("sales", [])]
            if rows:
                sources["recent_sales"] = rows[:3]
        sources.update(self._sale_limit(rows))
        cap = sources.get("sale_cap")
        if cap is not None and cap < reference:
            reference, by = cap, "sale"
        return {
            **sources,
            "ref": round(reference, 2),
            "by": by,
            "confirmed": bool(cap),
        }

    async def fetch_portals_model_ladder(
        self, gift_name: str, model: str
    ) -> list[tuple[float, str]] | None:
        """Самые дешёвые лоты модели на Portals: [(цена, id)] — для сверки ленты.

        None = сеть/лимит/нет коллекции — вызвавший ничего не удаляет.
        """
        col = self._portals_collection_for_gift(gift_name)
        if col is None:
            return None
        data = await self._portals_get(
            "/nfts/search",
            {
                "collection_ids": col["id"],
                "filter_by_models": model,
                "sort_by": "price asc",
                "limit": 10,
            },
        )
        if data is None:
            return None
        ladder: list[tuple[float, str]] = []
        for row in data.get("results") or []:
            if not isinstance(row, dict) or str(row.get("status") or "") != "listed":
                continue
            if self._portals_row_model(row) != model or not row.get("id"):
                continue
            try:
                price = float(row.get("price"))
            except (TypeError, ValueError):
                continue
            if price > 0:
                ladder.append((price, str(row["id"])))
        ladder.sort()
        return ladder

    async def _portals_diff_once(
        self, previous: dict[str, float], current: dict[str, float]
    ) -> int:
        """Флор модели упал между снимками -> живая лестница этой модели."""
        drop = float(self.settings.SNIPER_THRESHOLD_PCT) / 100.0
        queued = 0
        for key, floor in current.items():
            if self._portals_in_cooldown():
                break
            old = previous.get(key)
            if not old or old <= 0 or floor <= 0 or floor > old * (1.0 - drop):
                continue
            slug, _, model = key.partition("|")
            col = self._portals_collections.get(slug)
            if not col:
                continue
            data = await self._portals_get(
                "/nfts/search",
                {
                    "collection_ids": col["id"],
                    "filter_by_models": model,
                    "sort_by": "price asc",
                    "limit": 10,
                },
            )
            rows = [
                row
                for row in ((data or {}).get("results") or [])
                if isinstance(row, dict) and self._portals_row_model(row) == model
            ]
            for lot in await self._ladder_deals(rows):
                if self._queue_ladder_lot(lot):
                    queued += 1
        return queued

    async def _portals_sweep_once(self) -> int:
        """Обход «самые дешёвые лоты коллекции»: свежие андеркаты моделей.

        Ловит то, что прошло мимо снимков (бот стоял, лимит 429). Берёт
        только лоты младше PORTALS_LADDER_SWEEP_FRESH_HOURS: залежалый
        андеркат — это цена модели, а не скидка.
        """
        per_pass = int(self.settings.PORTALS_LADDER_SWEEP_PER_PASS)
        if per_pass <= 0 or self._portals_in_cooldown():
            return 0
        slugs = self._portals_gift_slugs()
        if not slugs:
            return 0
        # Курсор — слаг последней обходной коллекции, а не номер: при старте
        # каталог подарков догружается минуту, список растёт под индексом и
        # обход перескакивает (20.12: одна коллекция дважды за минуту).
        if self._portals_sweep_last in slugs:
            start = (slugs.index(self._portals_sweep_last) + 1) % len(slugs)
        else:
            start = 0
        taken = [slugs[(start + i) % len(slugs)] for i in range(min(per_pass, len(slugs)))]
        self._portals_sweep_last = taken[-1]
        max_age = float(self.settings.PORTALS_LADDER_SWEEP_FRESH_HOURS) * 3600.0
        queued = 0
        for slug in taken:
            if self._portals_in_cooldown():
                break
            col = self._portals_collections.get(slug)
            if not col:
                continue
            data = await self._portals_get(
                "/nfts/search",
                {"collection_ids": col["id"], "sort_by": "price asc", "limit": 50},
            )
            now = time.time()
            rows: list[dict[str, Any]] = []
            fresh_ids: set[str] = set()
            for row in (data or {}).get("results") or []:
                if not isinstance(row, dict):
                    continue
                rows.append(row)
                age = now - self._portals_listed_ts(row)
                if 0 <= age <= max_age and row.get("id"):
                    fresh_ids.add(str(row["id"]).lower())
            # Событие — свежий лот; соседи по лестнице могут быть выставлены
            # когда угодно (обычно днями раньше), иначе лестницы не бывает.
            for lot in await self._ladder_deals(rows):
                if self._portals_lot_id(lot.marketplace_url) not in fresh_ids:
                    continue
                if self._queue_ladder_lot(lot):
                    queued += 1
        return queued

    async def portals_ladder_step(self) -> int:
        """Один цикл сканера; возвращает число новых находок."""
        enabled = {
            source.strip().lower()
            for source in self.settings.OFFER_SOURCES.split(",")
            if source.strip()
        }
        if "portals" not in enabled:
            return 0
        if not await self._portals_collection_list():
            return 0
        found = 0
        interval = float(self.settings.PORTALS_LADDER_TABLE_INTERVAL_SEC)
        now = time.monotonic()
        if self._portals_model_table_at == 0.0 or (now - self._portals_model_table_at) >= interval:
            snapshot = await self._fetch_portals_model_table()
            if snapshot is not None:
                # База сравнивается только пока свежая: после долгого
                # простоя «падения» — это уже залежалые лоты, их разбирает обход.
                baseline_is_fresh = bool(self._portals_model_table) and (
                    now - self._portals_model_table_at
                ) <= interval * 5
                if baseline_is_fresh:
                    found += await self._portals_diff_once(self._portals_model_table, snapshot)
                if self._portals_in_cooldown():
                    # Сверка оборвалась — базу не подменяем, иначе часть
                    # падений между снимками потеряется.
                    return found
                self._portals_model_table = snapshot
                self._portals_model_table_at = time.monotonic()
        found += await self._portals_sweep_once()
        return found

    async def run_portals_ladder_scanner(self) -> None:
        """Фоновый цикл сканера; владелец таска — SniperEngine.run."""
        logger.info("Portals model ladder scanner started")
        while True:
            try:
                found = await self.portals_ladder_step()
                if found:
                    logger.info(
                        "Portals model ladder: %d lot(s) below their model neighbours", found
                    )
            except asyncio.CancelledError:
                logger.info("Portals model ladder scanner cancelled")
                raise
            except Exception:  # noqa: BLE001 — сканер не должен падать целиком
                logger.exception("Portals model ladder step failed")
            await asyncio.sleep(float(self.settings.PORTALS_LADDER_CYCLE_SLEEP_SEC))

    async def fetch_tonapi_item(self, item_address: str) -> dict[str, Any] | None:
        """Один NFT Getgems по адресу - для перепроверки ленты.

        Portals-сделки перепроверяются их API, а у getgems-лотов без этого
        статуса «куплен / ушёл в аукцион / продавец поднял цену» не видно:
        карточка с ценой, которой уже нет, висит в ленте днями. TonAPI
        отвечает ``sale`` только у лота, который реально стоит на продаже.
        None = сеть/API недоступны (наугад ничего не удаляем).
        """
        if not item_address or not str(item_address).startswith(("EQ", "UQ", "0:")):
            return None
        if not await self._tonapi_wait():
            return None
        url = f"{self.settings.TONAPI_BASE_URL}/nfts/{item_address}"
        try:
            async with httpx.AsyncClient(timeout=10.0, headers=self._tonapi_headers()) as client:
                resp = await client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def dataset_model_images(self, gift_name: str) -> dict[str, str]:
        """Официальные рендеры моделей из датасета (``models/<gift>/config.json``).

        Датасет хранит webp-ассет каждой модели Telegram рядом с ценами
        (``webp_path``). Имена в конфиге snake_case, в prices.json — с
        пробелами, поэтому ключи нормализуем (пробелы + casefold). Итог
        кэшируется на жизнь процесса, включая негативный результат.
        """
        cached = self._dataset_model_images.get(gift_name)
        if cached is not None:
            return cached

        result: dict[str, str] = {}
        prices_path = self._models_path(gift_name)
        if prices_path and prices_path.endswith("prices.json"):
            cfg_path = prices_path.replace("prices.json", "config.json")
            url = (
                f"{self.settings.GIFTDATASET_BASE_URL.rstrip('/')}/{cfg_path.lstrip('/')}"
            )
            try:
                async with httpx.AsyncClient(
                    timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
                ) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    payload = resp.json()
                base = self.settings.GIFTDATASET_BASE_URL.rstrip("/")
                for entry in payload if isinstance(payload, list) else []:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("name") or "").replace("_", " ").strip().casefold()
                    webp = str(entry.get("webp_path") or "").strip()
                    if name and webp:
                        result[name] = f"{base}/{webp.lstrip('/')}"
            except (httpx.HTTPError, ValueError):
                logger.warning("Dataset model images fetch failed for %s", gift_name)

        self._dataset_model_images[gift_name] = result
        return result

    async def _fetch_portals_listings(self) -> list[Lot]:
        """Свежие листинги Portals: N страниц по 50 лотов, дедуп по URL.

        Первая страница /nfts/search отдаёт новейшие листинги — дешёвые
        (ниже флора) сидят глубже, и раньше мы их физически не видели:
        6 страниц = ~244 уникальных лота против ~47 с первой (проверено
        24.11). Между страницами пауза, при 429 останавливаемся и берём
        собранное; кэш на TTL.
        """
        now = time.monotonic()
        if (
            self._portals_cache is not None
            and (now - self._portals_cached_at) < self.settings.PORTALS_LISTINGS_TTL_SEC
        ):
            return self._portals_cache
        # Кэш ставим до запроса: после 429 следующая попытка — через TTL.
        self._portals_cached_at = now

        pages = max(1, int(self.settings.PORTALS_LISTINGS_PAGES))
        delay = float(self.settings.PORTALS_LISTINGS_PAGE_DELAY_SEC)
        lots_by_url: dict[str, Lot] = {}
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                for page in range(1, pages + 1):
                    try:
                        resp = await client.get(
                            f"{self.settings.PORTALS_API_BASE}/nfts/search",
                            params={
                                "limit": self.settings.PORTALS_LISTINGS_LIMIT,
                                "page": page,
                            },
                        )
                    except httpx.HTTPError:
                        break
                    if resp.status_code == 429:
                        logger.warning(
                            "Portals rate limit (429) on page %d — keep %d lot(s)",
                            page,
                            len(lots_by_url),
                        )
                        break
                    if resp.status_code != 200:
                        logger.warning(
                            "Portals listings page %d HTTP %s", page, resp.status_code
                        )
                        break
                    try:
                        payload = resp.json()
                    except ValueError:
                        break
                    for lot in self._parse_portals_items(payload.get("results") or []):
                        lots_by_url.setdefault(lot.marketplace_url, lot)
                    if page < pages and resp.status_code == 200:
                        await asyncio.sleep(delay)
        except httpx.HTTPError as exc:
            logger.warning("Portals listings fetch failed (%s)", exc)

        lots = list(lots_by_url.values())
        if not lots and self._portals_cache:
            # Полностью сеть легла: отдаём старый кэш, новую попытку — через TTL.
            return self._portals_cache
        self._portals_cache = lots
        logger.info(
            "Portals listings: %d unique sale lot(s) from %d page(s)",
            len(lots),
            pages,
        )
        return lots

    def _scan_collections(self) -> list[tuple[str, str]]:
        """Коллекции текущего прохода: курсор двигается по кругу.

        Порядок — по флору, от дешёвых к дорогим: при жёстком лимите TonAPI
        пользователь сначала увидит лоты ширпотреба (5–80 TON), а не только
        Plush Pepe за 6470 TON.
        """
        entries = [
            (name, str(info["address"]), float(info.get("floor") or 0.0))
            for name, info in self._catalog.items()
            if info.get("address") and info.get("address_verified")
        ]
        if not entries:
            return []
        entries.sort(key=lambda item: item[2])
        start = self._collection_cursor % len(entries)
        count = min(self.settings.TONAPI_COLLECTIONS_PER_SCAN, len(entries))
        selected = [entries[(start + index) % len(entries)] for index in range(count)]
        self._collection_cursor = (start + count) % len(entries)
        return [(name, address) for name, address, _ in selected]

    async def _tonapi_wait(self) -> bool:
        """Выдерживает интервал между запросами; False — действует пауза после 429."""
        # Фоновая сверка и сканер не должны просыпаться в одном слоте.
        async with self._tonapi_lock:
            now = time.monotonic()
            if now < self._tonapi_cooldown_until:
                return False
            delay = self._tonapi_next_request_at - now
            if delay > 0:
                await asyncio.sleep(delay)
            if time.monotonic() < self._tonapi_cooldown_until:
                return False
            self._tonapi_next_request_at = time.monotonic() + self.settings.TONAPI_MIN_REQUEST_INTERVAL_SEC
            return True

    async def _fetch_tonapi_listings(self) -> list[Lot]:
        """Sale-лоты Getgems через TonAPI: несколько коллекций за проход."""
        now = time.monotonic()
        if (
            self._tonapi_listings_cache is not None
            and (now - self._tonapi_listings_cached_at) < self.settings.TONAPI_LISTINGS_TTL_SEC
        ):
            return self._tonapi_listings_cache

        if not self._catalog:
            # Каталог строится вместе с флорами; если сюда пришли раньше —
            # подгружаем его, чтобы не потерять ни одной коллекции.
            await self.get_floors()

        selected = self._scan_collections()
        lots: list[Lot] = []
        # Ключ обязателен на выделенном IP (Oracle и т.п.): анонимный пул
        # адреса выжжен соседями, без ключа каждый запрос получает 429
        # (было: краулер ходил кейлесс, пока rates/floors — с ключом).
        headers = self._tonapi_headers()
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            for name, address in selected:
                preset = self._catalog.get(name) or {}
                offset = int(self._tonapi_cursors.get(name, 0))
                for _ in range(self.settings.TONAPI_SCAN_PAGES):
                    items = await self._fetch_tonapi_page(client, address, offset)
                    if items is None:
                        break
                    if not items:
                        offset = 0
                        break
                    # Аукцион под видом фикса: TonAPI больше не отдает
                    # sale.type, аукцион отличаем по интерфейсу контракта.
                    fixed_items, auction_items = await self._split_auction_sales(
                        client, items
                    )
                    lots.extend(self._parse_tonapi_items(fixed_items, name, preset))
                    lots.extend(self._parse_tonapi_auction_items(auction_items, name, preset))
                    if len(items) < 100:
                        offset = 0
                        break
                    offset += 100
                self._tonapi_cursors[name] = offset

        ready = sum(
            1
            for info in self._catalog.values()
            if info.get("address_verified") and info.get("address")
        )
        cooldown = self.tonapi_cooldown_left
        logger.info(
            "TonAPI listings: %d sale lot(s) from %d/%d collection(s) this pass, %d with address%s",
            len(lots),
            len(selected),
            ready,
            ready,
            f", cooldown {cooldown:.0f}s" if cooldown > 0 else "",
        )
        self._tonapi_listings_cache = lots
        self._tonapi_listings_cached_at = now
        return lots

    @property
    def tonapi_cooldown_left(self) -> float:
        """Сколько секунд осталось до конца паузы после 429."""
        return max(0.0, self._tonapi_cooldown_until - time.monotonic())

    async def _fetch_tonapi_page(
        self, client: httpx.AsyncClient, address: str, offset: int
    ) -> list[dict[str, Any]] | None:
        """Страница айтемов коллекции с троттлингом и паузой после 429."""
        if not await self._tonapi_wait():
            return None
        url = f"{self.settings.TONAPI_BASE_URL}/nfts/collections/{address}/items"
        try:
            resp = await client.get(url, params={"limit": 100, "offset": offset})
        except httpx.HTTPError as exc:
            logger.warning("TonAPI items fetch failed for %s (%s)", address[:12], exc)
            return None
        if resp.status_code == 429:
            self._tonapi_cooldown_until = (
                time.monotonic() + self.settings.TONAPI_COOLDOWN_ON_429_SEC
            )
            logger.warning(
                "TonAPI rate limit (429) — market scans paused for %.0f min. "
                "Set TONAPI_KEY in .env for a higher limit.",
                self.settings.TONAPI_COOLDOWN_ON_429_SEC / 60,
            )
            return None
        if resp.status_code != 200:
            logger.warning(
                "TonAPI items HTTP %s for %s offset=%s", resp.status_code, address[:12], offset
            )
            return None
        try:
            return resp.json().get("nft_items") or []
        except ValueError:
            return None

    async def _bulk_sale_interfaces(
        self, client: httpx.AsyncClient, addresses: list[str]
    ) -> dict[str, list[str]] | None:
        """Интерфейсы контрактов пачкой (POST /accounts/_bulk); None = не узнали.

        TonAPI перестал отдавать ``sale.type`` (у аукциона и у фикса поле
        пустое), поэтому единственный надежный признак аукциона — интерфейс
        sale-контракта: ``nft_auction_v1`` против ``nft_sale_getgems_v3/v4``.
        """
        result: dict[str, list[str]] = {}
        for start in range(0, len(addresses), 100):
            chunk = addresses[start : start + 100]
            if not await self._tonapi_wait():
                return None
            try:
                resp = await client.post(
                    f"{self.settings.TONAPI_BASE_URL}/accounts/_bulk",
                    json={"account_ids": chunk},
                )
            except httpx.HTTPError:
                return None
            if resp.status_code != 200:
                return None
            try:
                accounts = resp.json().get("accounts") or []
            except ValueError:
                return None
            for acc in accounts:
                addr = str(acc.get("address") or "")
                if addr:
                    result[addr] = [str(i) for i in (acc.get("interfaces") or [])]
        return result

    async def _split_auction_sales(
        self, client: httpx.AsyncClient, items: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Делит айтемы на фикс-цену и аукцион по интерфейсу sale-контракта.

        Ставка аукциона в ``sale.price`` — не цена покупки: из-за пустого
        ``sale.type`` такие лоты выглядели «сделкой −37%» (Whip Cupcake
        «2.60 TON» при флоре 4.14 — текущая ставка на аукционе). Аукционы
        больше не выбрасываются: они — источник алертов «ставка ниже
        флора, успей перебить». Сбой _bulk — не режем ничего (fail-open):
        лучше пропустить аукцион, чем опустошить ленту на сетевом сбое.
        """
        sale_addresses = [
            str((it.get("sale") or {}).get("address") or "")
            for it in items
            if it.get("sale")
        ]
        sale_addresses = [a for a in sale_addresses if a]
        if not sale_addresses:
            return items, []
        ifaces = await self._bulk_sale_interfaces(client, sale_addresses)
        if ifaces is None:
            logger.warning(
                "TonAPI _bulk interfaces unavailable — %d sale item(s) passed unchecked",
                len(sale_addresses),
            )
            return items, []
        fixed: list[dict[str, Any]] = []
        auctions: list[dict[str, Any]] = []
        for it in items:
            sale_addr = str((it.get("sale") or {}).get("address") or "")
            interfaces = ifaces.get(sale_addr) or []
            if any("auction" in str(i).lower() for i in interfaces):
                auctions.append(it)
            else:
                fixed.append(it)
        if auctions:
            logger.info("TonAPI: %d auction sale(s) harvested for alerts", len(auctions))
        return fixed, auctions

    async def getgems_fixed_price(self, sale_address: str, nft_address: str) -> float | None:
        """Цена активного контракта в TON, 0 — закрыт, None — нет подтверждения.

        У Lol Pop #230156 и sale, и owner в индексе TonAPI указывали на
        завершённую продажу. Факт завершения читаем из самого контракта.
        """
        if not nft_address or not re.fullmatch(r"0:[0-9a-fA-F]{64}|[EU]Q[\w-]{46}", sale_address):
            return None
        base = f"{self.settings.TONAPI_BASE_URL}/blockchain/accounts/{sale_address}/methods"
        async with httpx.AsyncClient(timeout=8.0, headers=self._tonapi_headers()) as client:
            for method in ("get_fix_price_data_v4", "get_sale_data"):
                if not await self._tonapi_wait():
                    return None
                try:
                    resp = await client.get(f"{base}/{method}")
                    if resp.status_code != 200:
                        return None
                    payload = resp.json()
                except (httpx.HTTPError, ValueError):
                    return None
                if not isinstance(payload, dict):
                    return None
                if payload.get("success") is False and payload.get("exit_code") == 11:
                    # У v3 другой getter. При сетевой ошибке второй запрос не нужен.
                    continue
                data = payload.get("decoded")
                if payload.get("success") is not True or not isinstance(data, dict):
                    return None
                if friendly_address(data.get("nft_address")) != friendly_address(nft_address):
                    return None
                if data.get("is_complete") is True:
                    return 0.0
                if data.get("is_complete") is not False or data.get("sold_at") not in (None, 0):
                    return None
                price = str(data.get("full_price"))
                if not re.fullmatch(r"[0-9]{1,37}", price) or int(price) <= 0:
                    return None
                return int(price) / 1e9
        return None

    async def is_auction_sale(self, sale_address: str) -> bool | None:
        """True — sale-контракт аукциона; False — фикс-цена; None — не узнали.

        Для перепроверки ленты: тот же признак, что и в краулере, но одним
        запросом (GET /accounts/{addr} → interfaces).
        """
        if not sale_address:
            return False
        if not await self._tonapi_wait():
            return None
        url = f"{self.settings.TONAPI_BASE_URL}/accounts/{sale_address}"
        try:
            async with httpx.AsyncClient(timeout=10.0, headers=self._tonapi_headers()) as client:
                resp = await client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            interfaces = [str(i) for i in (resp.json().get("interfaces") or [])]
        except ValueError:
            return None
        return any("auction" in i.lower() for i in interfaces)

    # ------------------------------------------------------------------
    # Состояние Getgems-аукциона: принимаются ли ставки (get_sale_data)
    # ------------------------------------------------------------------
    async def _chain_now(self) -> float:
        """Время консенсуса TON (gen_utime мастерчейна), кэш 60с.

        Аукционы сверяют end_time с временем валидатора, а не с локальными
        часами: VPS может расходиться с сетью на минуты, а граница закрытия
        ловится именно в эти минуты. При сбое — запас на локальные часы
        (не удалять нельзя: резерв применяется только при сетевой ошибке).
        """
        now = time.time()
        if self._chain_now_utime and (time.monotonic() - self._chain_now_at) < 60:
            return self._chain_now_utime
        try:
            async with httpx.AsyncClient(timeout=8.0, headers=self._tonapi_headers()) as client:
                resp = await client.get(f"{self.settings.TONAPI_BASE_URL}/blockchain/masterchain-head")
            if resp.status_code == 200:
                utime = float((resp.json().get("gen_utime") or 0))
                if utime > 0:
                    self._chain_now_utime = utime
                    self._chain_now_at = time.monotonic()
                    return utime
        except (httpx.HTTPError, ValueError, TypeError):
            pass
        return now

    @staticmethod
    def _stack_num(entry: Any) -> int | None:
        """Число из элемента TVM-стека TonAPI: {"num": "0x.."} / int / bool."""
        if not isinstance(entry, dict):
            return None
        raw = entry.get("num")
        if isinstance(raw, bool):
            return int(raw)
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str):
            text = raw.strip()
            try:
                return int(text, 16) if text.lstrip("-").lower().startswith("0x") else int(text)
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_sale_data_state(payload: Any, now: float) -> dict[str, Any] | None:
        """Разбирает ответ get_sale_data; None = контракт не опознан/ответ невалиден.

        Get-метод sale-контракта Getgems-аукциона (nft-auction v3r3/legacy)
        возвращает 20 значений; ставки контракт отклоняет при end?=true,
        is_canceled?=true или now >= end_time (проверено по исходникам
        nft-contracts). У v4 запрос падает (exit_code != 0) — это НЕ
        «закрыт», а «не знаем»: карточка остаётся.

        Ответ проверяется целиком: success, exit_code, маркер 0x415543
        ("AUC"); приоритет — объект ``decoded`` (TonAPI раскладывает поля
        по именам), запасной путь — сырой стек.
        """
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return None
        try:
            exit_code = int(payload.get("exit_code") or 0)
        except (TypeError, ValueError):
            return None
        if exit_code != 0:
            return None
        decoded = payload.get("decoded")
        end_flag = end_time = last_bid = min_bid = is_canceled = None
        if isinstance(decoded, dict):
            if MarketAPI._stack_num({"num": decoded.get("magic")}) != 0x415543:
                return None
            end_flag = MarketAPI._stack_num({"num": decoded.get("end")})
            end_time = MarketAPI._stack_num({"num": decoded.get("end_time")})
            last_bid = MarketAPI._stack_num({"num": decoded.get("last_bid")})
            min_bid = MarketAPI._stack_num({"num": decoded.get("min_bid")})
            is_canceled = MarketAPI._stack_num({"num": decoded.get("is_canceled")})
        else:
            stack = payload.get("stack")
            if not isinstance(stack, list) or len(stack) < 20:
                return None
            if MarketAPI._stack_num(stack[0]) != 0x415543:
                return None
            end_flag = MarketAPI._stack_num(stack[1])
            end_time = MarketAPI._stack_num(stack[2])
            last_bid = MarketAPI._stack_num(stack[6])
            min_bid = MarketAPI._stack_num(stack[16])
            is_canceled = MarketAPI._stack_num(stack[19])
        if end_flag is None or is_canceled is None:
            return None  # клетки/нежданный формат — не решаем
        end_time = int(end_time or 0)
        last_bid_ton = round(int(last_bid or 0) / 1e9, 2) if (last_bid and last_bid > 0) else None
        min_bid_ton = round(int(min_bid or 0) / 1e9, 2) if (min_bid and min_bid > 0) else None
        accepting = not (bool(end_flag) or bool(is_canceled) or (end_time > 0 and now >= end_time))
        return {
            "accepting_bids": accepting,
            "last_bid_ton": last_bid_ton,
            "min_bid_ton": min_bid_ton,
            "end_time": end_time if end_time > 0 else None,
        }

    async def getgems_auction_state(self, sale_address: str) -> dict[str, Any] | None:
        """Состояние Getgems-аукциона из sale-контракта: принимает ли ставки.

        ``accepting_bids: False`` — контракт подтвердил, что торги закрыты
        (end?/is_canceled? или время вышло): карточку можно удалять.
        ``True`` — торги идут; ``last_bid_ton`` — последняя ставка прямо с
        контракта (свежее sale.price из ответа NFT). None — сеть/лимиты/
        неопознанный формат: вслепую ничего не удаляем.
        """
        if not sale_address:
            return None
        if not await self._tonapi_wait():
            return None
        url = (
            f"{self.settings.TONAPI_BASE_URL}/blockchain/accounts/"
            f"{sale_address}/methods/get_sale_data"
        )
        try:
            async with httpx.AsyncClient(timeout=10.0, headers=self._tonapi_headers()) as client:
                resp = await client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        return self._parse_sale_data_state(payload, await self._chain_now())

    # ------------------------------------------------------------------
    # Аукционы Fragment (официальная площадка Telegram, без ключей)
    # ------------------------------------------------------------------
    def _fragment_slugs(self) -> list[str]:
        """Слаги для ротации аукционного скрейпа: ВСЕ коллекции каталога.

        Раньше брали только 8 пресетов GIFT_PRESETS — аукционы остальных
        ~110 подарков не сканировались вообще («даже аукционов нету»).
        У каждой коллекции датасета есть fragment_slug (short_name).
        """
        seen: set[str] = set()
        slugs: list[str] = []
        for info in (self._catalog or {}).values():
            slug = info.get("fragment_slug")
            if slug and str(slug) not in seen:
                seen.add(str(slug))
                slugs.append(str(slug))
        if not slugs:  # каталог ещё не загружен — фолбэк на 8 пресетов
            for preset in GIFT_PRESETS.values():
                slug = preset.get("fragment_slug")
                if slug and str(slug) not in seen:
                    seen.add(str(slug))
                    slugs.append(str(slug))
        return slugs

    async def _fetch_fragment_auctions(self) -> list[Lot]:
        """Живые аукционы Fragment: ротация по N слагам за проход.

        Страница коллекции с filter=auction читается серверно (браузерный
        UA; API у Fragment закрыт). Активный аукцион в сетке опознается по
        tm-timer-wrap с <time datetime> — временем конца; лоты со статусом
        «Available» без таймера пропускаются (не активный аукцион).
        """
        now = time.monotonic()
        if (
            self._fragment_cache is not None
            and (now - self._fragment_cached_at) < self.settings.FRAGMENT_LISTINGS_TTL_SEC
        ):
            return self._fragment_cache

        if not self._catalog:
            await self.get_floors()

        slugs = self._fragment_slugs()
        if not slugs:
            return []

        per_pass = max(1, min(int(self.settings.FRAGMENT_SCAN_PER_PASS), len(slugs)))
        start = self._fragment_cursor % len(slugs)
        taken = slugs[start : start + per_pass]
        if len(taken) < per_pass:  # заворот без дублей
            taken += slugs[: per_pass - len(taken)]
        self._fragment_cursor = (start + len(taken)) % len(slugs)

        # slug -> имя подарка: из ВСЕГО каталога (не только 8 пресетов),
        # иначе лоты остальных коллекций отбрасывались как «неизвестные».
        slug_to_gift: dict[str, str] = {}
        for name, info in (self._catalog or {}).items():
            slug = info.get("fragment_slug")
            if slug:
                slug_to_gift[str(slug)] = name
        for name, preset in GIFT_PRESETS.items():
            slug = preset.get("fragment_slug")
            if slug and str(slug) not in slug_to_gift:
                slug_to_gift[str(slug)] = name

        lots: list[Lot] = []
        seen_urls: set[str] = set()
        fetched = 0
        for slug in taken:
            gift_name = slug_to_gift.get(slug)
            if not gift_name:
                continue
            if fetched:  # троттлинг между страницами
                await asyncio.sleep(1.0)
            try:
                async with httpx.AsyncClient(
                    timeout=15.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
                ) as client:
                    resp = await client.get(
                        FRAGMENT_AUCTIONS_URL.format(slug=slug)
                    )
            except httpx.HTTPError:
                continue
            if resp.status_code != 200:
                continue
            fetched += 1
            for lot in self._parse_fragment_auction_page(resp.text, gift_name, slug):
                if lot.marketplace_url in seen_urls:  # дубль лота с двух страниц
                    continue
                seen_urls.add(lot.marketplace_url)
                lots.append(lot)

        self._fragment_cache = lots
        self._fragment_cached_at = now
        if lots:
            logger.info(
                "Fragment auctions: %d live lot(s) from %d page(s) this pass",
                len(lots),
                fetched,
            )
        return lots

    def _parse_fragment_auction_page(
        self, html: str, gift_name: str, slug: str
    ) -> list[Lot]:
        """Сетка filter=auction -> лоты активных аукционов.

        Активный аукцион: <a href="/gift/{slug}-{num}" class="tm-grid-item">
        c tm-timer-wrap (время конца аукциона) и текущей ставкой в
        icon-ton. У лота без таймера аукцион не активен — пропускаем.
        Модель/фон/символ из сетки недоступны — эталон флора коллекции.
        """
        lots: list[Lot] = []
        item_re = re.compile(
            r'<a href="/gift/' + re.escape(slug) + r"-(\d+)[^\"]*\" class=\"tm-grid-item\">(.*?)</a>",
            re.S,
        )
        for match in item_re.finditer(html):
            num_str, body = match.group(1), match.group(2)
            if "tm-timer-wrap" not in body:
                continue
            end_match = re.search(r'<time datetime="([^"]+)"', body)
            price_match = re.search(r'icon-ton">\s*([\d,\s]+?)\s*<', body)
            if not end_match or not price_match:
                continue
            try:
                end_dt = datetime.fromisoformat(end_match.group(1))
                auction_end_ts = end_dt.timestamp()
            except ValueError:
                continue
            if auction_end_ts <= time.time():
                continue  # таймер истек, страница еще не переелистнулась
            # Standby-аукционы (таймер «через год+» — Lunar Snake #200200)
            # здесь НЕ режем: решение зависит от флора коллекции и живёт
            # в движке (is_long_auction_junk: остаток >14 дней пускаем
            # только при флоре >70 TON — правило владельца 13.12).
            try:
                price_ton = float(price_match.group(1).replace(",", "").replace(" ", ""))
            except ValueError:
                continue
            if price_ton <= 0:
                continue
            num = int(num_str)
            lots.append(
                Lot(
                    gift_name=gift_name,
                    lot_number=f"#{num}",
                    price=round(price_ton, 2),
                    marketplace_url=f"https://fragment.com/gift/{slug}-{num}",
                    item_address=None,
                    image_url=fragment_model_image(gift_name, num, slug),
                    model_number=num,
                    source="fragment",
                    is_auction=True,
                    auction_end_ts=auction_end_ts,
                )
            )
        return lots

    async def _fetch_fragment_sales(self) -> list[Lot]:
        """Фикс-цены Fragment (filter=sale): ротация по N слагам за проход.

        Механизм как у аукционов (тот же скрейп сетки), но статус
        tm-status-avail + БЕЗ таймера = обычная продажа по фиксированной
        цене. В сетке filter=sale сидят и «прошлые продажи» с другим
        статусом — их отсеивает статусный фильтр.
        """
        now = time.monotonic()
        if (
            self._fragment_sales_cache is not None
            and (now - self._fragment_sales_cached_at) < self.settings.FRAGMENT_SALES_TTL_SEC
        ):
            return self._fragment_sales_cache
        self._fragment_sales_cached_at = now

        if not self._catalog:
            await self.get_floors()

        slugs = self._fragment_slugs()
        if not slugs:
            return []

        per_pass = max(1, min(int(self.settings.FRAGMENT_SALES_SCAN_PER_PASS), len(slugs)))
        start = self._fragment_sales_cursor % len(slugs)
        taken = slugs[start : start + per_pass]
        if len(taken) < per_pass:  # заворот без дублей
            taken += slugs[: per_pass - len(taken)]
        self._fragment_sales_cursor = (start + len(taken)) % len(slugs)

        slug_to_gift: dict[str, str] = {}
        for name, info in (self._catalog or {}).items():
            slug = info.get("fragment_slug")
            if slug:
                slug_to_gift[str(slug)] = name
        for name, preset in GIFT_PRESETS.items():
            slug = preset.get("fragment_slug")
            if slug and str(slug) not in slug_to_gift:
                slug_to_gift[str(slug)] = name

        lots: list[Lot] = []
        seen_urls: set[str] = set()
        fetched = 0
        for slug in taken:
            gift_name = slug_to_gift.get(slug)
            if not gift_name:
                continue
            if fetched:  # троттлинг между страницами
                await asyncio.sleep(1.0)
            try:
                async with httpx.AsyncClient(
                    timeout=15.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
                ) as client:
                    resp = await client.get(FRAGMENT_SALES_URL.format(slug=slug))
            except httpx.HTTPError:
                continue
            if resp.status_code != 200:
                continue
            fetched += 1
            for lot in self._parse_fragment_sales_page(resp.text, gift_name, slug):
                if lot.marketplace_url in seen_urls:
                    continue
                seen_urls.add(lot.marketplace_url)
                lots.append(lot)

        self._fragment_sales_cache = lots
        if lots:
            logger.info(
                "Fragment fix-price: %d sale lot(s) from %d page(s) this pass",
                len(lots),
                fetched,
            )
        return lots

    def _parse_fragment_sales_page(
        self, html: str, gift_name: str, slug: str
    ) -> list[Lot]:
        """Сетка filter=sale -> лоты фикс-цены (tm-status-avail, без таймера).

        Продающийся лот: <a href="/gift/{slug}-{num}" class="tm-grid-item">
        со статусом tm-status-avail и ценой в icon-ton, БЕЗ tm-timer-wrap
        (таймер = аукцион). Модель/фон/символ из сетки недоступны — эталон
        флор коллекции.
        """
        lots: list[Lot] = []
        item_re = re.compile(
            r'<a href="/gift/' + re.escape(slug) + r"-(\d+)[^\"]*\" class=\"tm-grid-item\">(.*?)</a>",
            re.S,
        )
        for match in item_re.finditer(html):
            num_str, body = match.group(1), match.group(2)
            if "tm-timer-wrap" in body:
                continue  # аукцион — его парсит filter=auction
            if "tm-status-avail" not in body:
                continue  # продан/снят (tm-status-unavail и пр.)
            price_match = re.search(r'icon-ton">\s*([\d,\s]+?)\s*<', body)
            if not price_match:
                continue
            try:
                price_ton = float(price_match.group(1).replace(",", "").replace(" ", ""))
            except ValueError:
                continue
            if price_ton <= 0:
                continue
            num = int(num_str)
            lots.append(
                Lot(
                    gift_name=gift_name,
                    lot_number=f"#{num}",
                    price=round(price_ton, 2),
                    marketplace_url=f"https://fragment.com/gift/{slug}-{num}",
                    item_address=None,
                    image_url=fragment_model_image(gift_name, num, slug),
                    model_number=num,
                    source="fragment",
                    is_auction=False,
                )
            )
        return lots

    # ------------------------------------------------------------------
    # Индивидуальная страница лота Fragment: принимает ли лот ставки
    # ------------------------------------------------------------------
    _FRAGMENT_ITEM_RE = re.compile(r"^https://fragment\.com/gift/([a-z0-9]+)-(\d+)$")

    @staticmethod
    def _parse_fragment_item_state(html: str) -> str | None:
        """Резолвит статус страницы лота; None = статус неоднозначен.

        Явные признаки (проверены на живых страницах):
          * "auction" — статус Available + панель Minimum Bid + кнопка
            Place bid (js-place-bid-btn): торги открыты;
          * "sold" — статус Sold: выигран/куплен;
          * "forsale" — статус For sale: аукцион завершён, лот выставлен
            за фикс-цену (ставки больше не принимаются).
        Плохо опираться на что-то меньшее: класс tm-status-avail у For sale
        и Available один и тот же (отличия только в тексте), а скрытая
        форма js-place-bid-form есть даже на проданных страницах.
        """
        match = re.search(r"tm-section-header-status[^>]*>\s*([^<]+?)\s*<", html)
        if not match:
            return None
        status = match.group(1).strip()
        if status == "Sold":
            return "sold"
        # «On auction» — текущий статус активного аукциона (2026-11-25);
        # «Available» — старый вариант разметки. Оба требуют панель ставки:
        # без неё статус недоказан и карточку не трогаем.
        if status in ("Available", "On auction"):
            if "Minimum Bid" in html and "js-place-bid-btn" in html:
                return "auction"
            return None
        if status == "For sale":
            return "forsale"
        return None

    async def fetch_fragment_item_state(self, item_url: str) -> str | None:
        """Статус аукциона по индивидуальной странице Fragment-подарка.

        Сетка коллекций ротируется (отсутствие лота в одном проходе — не
        доказательство закрытия), поэтому перепроверка идёт по странице
        самого лота. Возвращает "auction" | "sold" | "forsale" — только
        подтверждённые статусы; None при сбое сети, капче, редиректе или
        неоднозначной разметке (наугад не удаляем).
        """
        m = self._FRAGMENT_ITEM_RE.match(str(item_url or "").rstrip("/"))
        if not m:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
            ) as client:
                resp = await client.get(f"https://fragment.com/gift/{m.group(1)}-{m.group(2)}")
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return self._parse_fragment_item_state(resp.text)

    @staticmethod
    def _parse_fragment_page_bid(html: str) -> float | None:
        """Высшая ставка аукциона со страницы лота (таблица Highest Bid).

        Карточка аукциона устаревает: ставку перебивают, а лента показывает
        цену на момент находки (Astral Shard #4430 висел «2.0 TON», живая
        ставка — 59). Берём ПЕРВОЕ значение после заголовка Highest Bid:
        порядок в таблице — Highest Bid / Bid Step / Minimum Bid.
        """
        header = html.find("Highest Bid")
        if header < 0:
            return None
        window = html[header:header + 4000]
        match = re.search(r'tm-value icon-before icon-ton">\s*([\d.,\s]+?)\s*<', window)
        if not match:
            return None
        raw = match.group(1).replace(",", "").replace(" ", "")
        try:
            return float(raw)
        except ValueError:
            return None

    async def fetch_fragment_item_bid(self, item_url: str) -> float | None:
        """Живая высшая ставка Fragment-аукциона (None = не узнали)."""
        m = self._FRAGMENT_ITEM_RE.match(str(item_url or "").rstrip("/"))
        if not m:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
            ) as client:
                resp = await client.get(f"https://fragment.com/gift/{m.group(1)}-{m.group(2)}")
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return self._parse_fragment_page_bid(resp.text)

    def _parse_fragment_page_price(self, html: str) -> float | None:
        """Фикс-цена Fragment-лота (кнопка Buy for <X> TON).

        Чистый фикс-лот отвечает статусом «For sale» и кнопкой
        «Buy for <span class="tm-amount">8</span>». None = цена не найдена
        (аукцион без buyout, sold, неопознанная разметка).
        """
        match = re.search(
            r"Buy for\s*<span class=\"icon-before icon-ton tm-amount\">([\d.,\s]+?)</span>",
            html,
        )
        if not match:
            return None
        raw = match.group(1).replace(",", "").replace(" ", "")
        try:
            return float(raw)
        except ValueError:
            return None

    async def fetch_fragment_item_price(self, item_url: str) -> float | None:
        """Живая фикс-цена Fragment-лота (None = не узнали)."""
        m = self._FRAGMENT_ITEM_RE.match(str(item_url or "").rstrip("/"))
        if not m:
            return None
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": FRAGMENT_BROWSER_UA}
            ) as client:
                resp = await client.get(f"https://fragment.com/gift/{m.group(1)}-{m.group(2)}")
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return self._parse_fragment_page_price(resp.text)

    def _parse_tonapi_items(
        self, items: list[dict[str, Any]], gift_name: str, preset: dict[str, Any]
    ) -> list[Lot]:
        """Превращает sale-айтемы TonAPI в лоты; без sale — пропускает."""
        lots: list[Lot] = []
        ghost_skipped = 0
        samples = self._price_samples.setdefault(gift_name, deque(maxlen=200))
        for item in items:
            sale = item.get("sale") or {}
            # Аукционы и прочие не-фиксы: их price — текущая ставка/минимум,
            # а не цена покупки. Раньше они попадали в ленту как «сделка
            # 50 TON», а по факту ставки были 150 TON. TonAPI перестал
            # отдавать sale.type (поле пустое и у аукциона, и у фикса) —
            # аукционы отсекаются выше по ИНТЕРФЕЙСУ sale-контракта
            # (_drop_auction_sales), здесь остаётся страховка на старый
            # формат ответа, где type ещё приходил.
            sale_type = str(sale.get("type") or "Sale")
            if sale_type != "Sale":
                continue
            # Только продажи маркетплейса Getgems: TonAPI отдаёт sale-объекты
            # ВСЕХ маркетов, включая мертвые контракты сторонних площадок
            # («Marketapp Marketplace» висел с февраля с проваленными
            # попытками покупки) — они выглядели «сделкой -95%», а купить
            # нельзя, и на Getgems по нашей ссылке пусто.
            market_name = str((sale.get("market") or {}).get("name") or "").lower()
            if "getgems" not in market_name:
                ghost_skipped += 1
                continue
            price_info = sale.get("price") or {}
            try:
                price_ton = float(price_info.get("value")) / 1e9
            except (TypeError, ValueError):
                continue
            if price_ton <= 0:
                continue
            address = item.get("address")
            if not address:
                continue
            meta = item.get("metadata") or {}
            match = re.search(r"#(\d+)", str(meta.get("name") or ""))
            model_number = int(match.group(1)) if match else None
            traits = extract_traits(meta)
            clean_addr = friendly_address(address)
            samples.append(price_ton)
            lots.append(
                Lot(
                    gift_name=gift_name,
                    lot_number=f"#{model_number}" if model_number else "#----",
                    price=round(price_ton, 2),
                    marketplace_url=f"https://getgems.io/nft/{clean_addr}",
                    getgems_sale_address=str(sale.get("address") or ""),
                    item_address=clean_addr,
                    image_url=(
                        fragment_model_image(
                            gift_name, model_number, preset.get("fragment_slug")
                        )
                        if model_number
                        else preset.get("image")
                    ),
                    model_number=model_number,
                    source="getgems",
                    model=traits["model"],
                    backdrop=traits["backdrop"],
                    symbol=traits["symbol"],
                )
            )
        if ghost_skipped:
            logger.info(
                "TonAPI parse %s: %d non-getgems sale(s) skipped (ghost/broken contracts)",
                gift_name,
                ghost_skipped,
            )
        if lots:
            # Флор Getgems больше НЕ понижается до минимального увиденного
            # лота: эталон теперь живой (public-api basic-info) + снапшот.
            # Старое «понижение» мгновенно закрывало окно сделки — увидели
            # андеркат, записали его во флор, следующий проход уже «не
            # сделка». Именно поэтому лента была пустой (11.12).
            # Аски по моделям: лот за 7500 TON, висящий непроданным, —
            # рыночная правда об этой модели, а не «сделка -70%».
            asks: dict[str, float] = {}
            for lot in lots:
                if lot.model and lot.price > 0:
                    cur = asks.get(lot.model)
                    if cur is None or lot.price < cur:
                        asks[lot.model] = lot.price
            if asks:
                self._record_model_asks(gift_name, asks)
        return lots

    def _parse_tonapi_auction_items(
        self, items: list[dict[str, Any]], gift_name: str, preset: dict[str, Any]
    ) -> list[Lot]:
        """Аукционы Getgems -> лоты с is_auction=True.

        ``sale.price`` у аукциона — ТЕКУЩАЯ ставка (или минимальная при
        нулевых ставках), а не цена покупки: сигнал считается от неё, и
        «ставка ниже флора на 15%» — честная возможность забрать лот по
        стартовой цене, если никто не перебьёт до конца таймера.

        Аукционы НЕ пишутся в _price_samples и в market_floors: ставка
        аукциона — не флор, и мин-мерж ставки по пачке пагинации отравил
        бы эталон фиксов (тот самый рот-баг среза пагинации).
        """
        lots: list[Lot] = []
        for item in items:
            sale = item.get("sale") or {}
            # Мертвая сторонняя площадка под видом аукциона: у живого
            # Getgems-аукциона market либо getgems, либо пуст.
            market_name = str((sale.get("market") or {}).get("name") or "").lower()
            if market_name and "getgems" not in market_name:
                continue
            price_info = sale.get("price") or {}
            try:
                price_ton = float(price_info.get("value")) / 1e9
            except (TypeError, ValueError):
                continue
            if price_ton <= 0:
                continue
            address = item.get("address")
            if not address:
                continue
            meta = item.get("metadata") or {}
            match = re.search(r"#(\d+)", str(meta.get("name") or ""))
            model_number = int(match.group(1)) if match else None
            traits = extract_traits(meta)
            clean_addr = friendly_address(address)
            lots.append(
                Lot(
                    gift_name=gift_name,
                    lot_number=f"#{model_number}" if model_number else "#----",
                    price=round(price_ton, 2),
                    marketplace_url=getgems_item_url(clean_addr),
                    item_address=clean_addr,
                    image_url=(
                        fragment_model_image(
                            gift_name, model_number, preset.get("fragment_slug")
                        )
                        if model_number
                        else preset.get("image")
                    ),
                    model_number=model_number,
                    source="getgems",
                    model=traits["model"],
                    backdrop=traits["backdrop"],
                    symbol=traits["symbol"],
                    is_auction=True,
                )
            )
        return lots

    def _record_model_asks(self, gift_name: str, asks: dict[str, float]) -> None:
        """Запоминает минимальные увиденные аски по моделям (только вниз).

        Аск, РАВНЫЙ сохранённому, освежает время записи: самый дешёвый лот
        модели может неделями висеть по одной цене, и это живое подтверждение
        флора, а не повод списывать его со счетов (было: ts не трогался при
        равной цене, через 72ч запись «протухала» и эталон съедал зависшую
        датасетную хотелку — фейковые «HOT LIQUIDATION» по всем пепкам).
        Аск ВЫШЕ сохранённого ничего не подтверждает — не трогаем.
        """
        store = self._model_asks.setdefault(gift_name, {})
        now = time.time()
        changed = False
        for model, price in asks.items():
            entry = store.get(model)
            cur = float(entry.get("floor") or 0.0) if entry else 0.0
            if entry is None or price <= cur:
                store[model] = {"floor": round(float(price), 2), "ts": now}
                changed = True
        if changed:
            self._model_asks_dirty = True
            self._save_model_asks()

    def _observed_model_floor(self, gift_name: str, model: str) -> float | None:
        """Минимальный аск модели, когда-либо увиденный краулером, без TTL.

        Реальный аск с Getgems — жёсткий потолок истинного флора модели на
        всё время хранения: устарев НИЖЕ рынка, он стоит пропущенных сделок
        (безопасно), а откат на датасет после «протухания» стоит фейковых
        «-41% HOT LIQUIDATION» по зависшим хотелкам (недопустимо). Датасет
        эталон дополнительно понижает в reference_price через min().
        """
        entry = (self._model_asks.get(gift_name) or {}).get(model)
        if not entry:
            return None
        floor = float(entry.get("floor") or 0.0)
        return floor if floor > 0 else None

    def _load_model_asks(self) -> None:
        path = Path(self.settings.MODEL_ASKS_FILE)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(payload, dict):
            for gift, models in payload.items():
                if isinstance(models, dict):
                    self._model_asks[str(gift)] = {
                        str(model): info
                        for model, info in models.items()
                        if isinstance(info, dict) and float(info.get("floor") or 0.0) > 0
                    }

    def _save_model_asks(self) -> None:
        path = Path(self.settings.MODEL_ASKS_FILE)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self._model_asks, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            tmp.replace(path)
            self._model_asks_dirty = False
        except OSError as exc:
            logger.warning("Model asks cache write failed (%s)", exc)

    def reference_floor(self, gift_name: str, default: float) -> float:
        """Медиана текущих листингов как reference-floor для оценки дисконта."""
        samples = self._price_samples.get(gift_name)
        if samples and len(samples) >= 5:
            return round(statistics.median(samples), 2)
        return default

    # ------------------------------------------------------------------
    # MRKT: ордера-автобай (ставки покупателей) как EXIT-ликвидность
    # ------------------------------------------------------------------
    def _current_mrkt_token(self) -> str:
        """Живой токен MRKT: файл от сервиса автообновления, иначе .env.

        Сервис (scripts/mrkt_token_service.py) раз в 5 минут обновляет
        data/mrkt_token.json — сессионный токен MRKT живет ~8 минут, поэтому
        статичный токен из .env считается запасным вариантом.
        """
        try:
            blob = json.loads(Path(self.settings.MRKT_TOKEN_FILE).read_text(encoding="utf-8"))
            age = time.time() - float(blob.get("ts") or 0)
            token = str(blob.get("token") or "").strip()
            if token and 0 <= age < self.settings.MRKT_TOKEN_FILE_MAX_AGE_SEC:
                return token
        except (OSError, ValueError):
            pass
        return (self.settings.MRKT_AUTH_TOKEN or "").strip()

    async def _fetch_mrkt_orders(self) -> list[dict[str, Any]]:
        """Живые маркет-ордера MRKT (нужна сессия: MRKT_AUTH_TOKEN или сервис).

        Ордер — ставка покупателя: «куплю подарок коллекции X (модель/фон
        опционально) за до priceMaxNanoTONs». Кэш на MRKT_ORDERS_TTL_SEC;
        при 401/403/404 (токен протух) источник тихо отключается с разовым
        предупреждением в лог.
        """
        token = self._current_mrkt_token()
        if not token:
            return []
        now = time.monotonic()
        if (
            self._mrkt_orders_cache is not None
            and (now - self._mrkt_orders_at) < self.settings.MRKT_ORDERS_TTL_SEC
        ):
            return self._mrkt_orders_cache
        self._mrkt_orders_at = now
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                headers={
                    # Полный браузерный UA обязателен: короткий "Mozilla/5.0 (...)"
                    # Cloudflare режет как бота, даже с валидным токеном.
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Content-Type": "application/json",
                    "Origin": "https://cdn.tgmrkt.io",
                    "Referer": "https://cdn.tgmrkt.io/",
                    "Authorization": token,
                },
            ) as client:
                resp = await client.post(
                    f"{MRKT_API_BASE}/api/v1/orders",
                    json={
                        "CollectionNames": [],
                        "ModelNames": [],
                        "BackdropNames": [],
                        "SymbolNames": [],
                        "cursor": "",
                        "count": 50,
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("MRKT orders fetch failed (%s)", exc)
            return self._mrkt_orders_cache or []

        if resp.status_code in (401, 403, 404):
            # MRKT на просроченную сессию отвечает 404 (маршрут как бы «не
            # существует»), а не 401 — поэтому все три кода трактуем как
            # «токен протух, нужен свежий initData».
            if not self._mrkt_token_warned:
                logger.warning(
                    "MRKT token rejected (HTTP %s) — сессионный токен короткоживущий "
                    "(~минуты); нужен автопродлеваемый initData (MTProto) или ручное обновление",
                    resp.status_code,
                )
                self._mrkt_token_warned = True
            return []
        if resp.status_code != 200:
            logger.warning("MRKT orders HTTP %s", resp.status_code)
            return self._mrkt_orders_cache or []

        self._mrkt_token_warned = False
        orders = resp.json().get("orders") or []
        self._mrkt_orders_cache = orders
        logger.info("MRKT orders: %d bid(s)", len(orders))
        return orders

    async def _mrkt_top_bids(self) -> dict[str, dict[str, float]]:
        """Топ-бида автобая MRKT по нашим коллекциям: gift -> {price, order_id}.

        Ордера качает хук /api/internal/mrkt-init (API-процесс): токен MRKT
        живет секунды вне сессии минта, поэтому сканер в MRKT не ходит —
        он читает готовые бида из data/mrkt_bids.json (TTL 5 минут).
        """
        try:
            blob = json.loads(
                Path(self.settings.MRKT_BIDS_FILE).read_text(encoding="utf-8")
            )
            if time.time() - float(blob.get("ts") or 0) > 300:
                return {}
            orders = blob.get("orders") or []
        except (OSError, ValueError):
            return {}

        bids: dict[str, dict[str, float]] = {}
        for order in orders:
            gift = self._gift_by_name(str(order.get("collectionName") or ""))
            if not gift:
                continue
            try:
                price = float(order.get("priceMaxNanoTONs")) / 1e9
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            current = bids.get(gift)
            if current is None or price > current["price"]:
                bids[gift] = {"price": round(price, 2), "order_id": str(order.get("id") or "")}
        return bids

    # ------------------------------------------------------------------
    # Флоры по атрибутам: цена конкретной модели, а не всей коллекции
    # ------------------------------------------------------------------
    def _models_path(self, gift_name: str) -> str | None:
        """Путь к prices.json коллекции в датасете (None вне реальных источников)."""
        source = (self.settings.MARKET_SOURCE or "").strip().lower()
        if source not in _DATASET_SOURCES:
            return None
        entry = self._catalog.get(gift_name) or {}
        path = entry.get("models_path")
        if not path:
            preset = GIFT_PRESETS.get(gift_name) or {}
            path = preset.get("models_path")
        if path:
            return str(path)
        dataset_name = str(entry.get("dataset_name") or gift_name)
        return f"models/{dataset_name.lower().replace(' ', '_')}/prices.json"

    async def get_trait_prices(self, gift_name: str) -> TraitPrices | None:
        """Для калькулятора учитываем все выставленные лоты, включая самый дешёвый.

        Расчёт скидки model_floor_reference исключает сам лот из лестницы
        Portals и обязательно проверяет модель по Getgems.
        """
        entry = self._catalog.get(gift_name)
        if not entry or self._models_path(gift_name) is None:
            return await self._dataset_trait_prices(gift_name)
        slug = self._portal_slug(gift_name)
        stamp, portals = self._portals_model_quotes.get(slug, (0.0, {}))
        if not stamp or time.monotonic() - stamp >= min(30, self.settings.PORTALS_FLOORS_TTL_SEC):
            data = await self._portals_get("/collections/filters", {"short_names": slug})
            info = ((data or {}).get("collections") or {}).get(slug)
            portals = self._store_portals_quotes(slug, info) if isinstance(info, dict) else {}

        address = entry.get("address") or (self._collection_index.get(gift_name) or {}).get("address")
        getgems = await self._getgems_api.model_prices(gift_name, address=address)
        # Калькулятор включает самый дешёвый лот, даже если сканер нашёл
        # за ним разрыв. У каждой модели свои доступные источники.
        asks = {name: {"portals": round(price, 2)} for name, price in portals.items()}
        labels = {name.casefold(): name for name in portals}
        for name, price in getgems.items():
            label = labels.get(name.casefold(), name)
            asks.setdefault(label, {})["getgems"] = round(price, 2)

        traits = await self._dataset_trait_prices(gift_name) if entry.get("models_path") else None
        result = TraitPrices(
            models={name: min(prices.values()) for name, prices in asks.items() if min(prices.values()) > 0},
            model_asks=asks,
            backdrops=traits.backdrops if traits else {},
            symbols=traits.symbols if traits else {},
            model_source="market" if portals and getgems else ("getgems" if getgems else "portals"),
            fetched_at=time.monotonic(),
        )
        return None if result.is_empty else result

    async def _dataset_trait_prices(self, gift_name: str) -> TraitPrices | None:
        """Флоры по моделям/фонам/символам коллекции (кэш ``TRAIT_PRICES_TTL_SEC``).

        Возвращает ``None``, если датасет недоступен: вызывающий код тогда
        сравнивает лот с общим флором коллекции (прежнее поведение).
        """
        now = time.monotonic()
        cached = self._trait_prices.get(gift_name)
        if cached is not None and (now - cached.fetched_at) < self.settings.TRAIT_PRICES_TTL_SEC:
            return cached if not cached.is_empty else None

        path = self._models_path(gift_name)
        if path is None:
            return cached if cached is not None and not cached.is_empty else None

        url = f"{self.settings.GIFTDATASET_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
        try:
            async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": "GiftTracker/1.0"}
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Trait prices fetch failed for %s (%s) — collection floor stays in use",
                gift_name,
                exc,
            )
            if cached is not None:
                cached.fetched_at = now  # не долбить сеть каждый скан, отдать прошлый снимок
                return cached if not cached.is_empty else None
            # Негативный кэш: не повторять запрос на каждом скане.
            self._trait_prices[gift_name] = TraitPrices(fetched_at=now)
            return None

        def _prices(key: str) -> dict[str, float]:
            raw = payload.get(key)
            if not isinstance(raw, dict):
                return {}
            return {
                str(name): round(float(value), 2)
                for name, value in raw.items()
                if isinstance(value, (int, float)) and value > 0
            }

        prices = TraitPrices(
            models=_prices("models"),
            backdrops=_prices("backdrops"),
            symbols=_prices("symbols"),
            fetched_at=now,
        )
        self._trait_prices[gift_name] = prices
        if prices.is_empty:
            logger.warning("Trait prices for %s are empty — collection floor stays in use", gift_name)
            return None
        logger.info(
            "Trait prices loaded for %s: %d model(s), %d backdrop(s), %d symbol(s)",
            gift_name,
            len(prices.models),
            len(prices.backdrops),
            len(prices.symbols),
        )
        return prices

    async def reference_price(
        self, lot: Lot, floors: dict[str, dict[str, Any]]
    ) -> tuple[float, str]:
        """Эталонная цена лота для поиска РЕАЛЬНЫХ выгодных предложений (снайпинга).

        Для арбитража/ликвидаций эталоном служит реальный ликвидный флор коллекции на
        маркетплейсе лота (или общий минимальный флор рынка).
        Любой лот с ценой >= флор коллекции НЕ является скидкой (он стоит по
        рыночной цене или с наценкой).

        Модель может повышать эталон ТОЛЬКО для проверенных коллекций
        с подтверждённым отдельным рынком (Plush Pepe Leonardo).
        Для остальных 120 коллекций цены моделей из датасета — это единичные
        неликвидные хотелки (например, Red Carpet 346 TON при реальном флоре 125 TON),
        которые вызывают ложные срабатывания и показывают фейковую выгоду.
        """
        info = floors.get(lot.gift_name) or {}
        market_floors = info.get("market_floors") or {}
        source_floor = market_floors.get(lot.source)
        live_floor = float(source_floor or info.get("floor") or 0.0)
        if live_floor <= 0:
            return 0.0, "unknown"

        # Эталон фиксируется снапшотом на REFERENCE_FLOOR_TTL_SEC. Живой
        # флор обновляется каждые минуты и мгновенно «съедает» любой
        # андеркат: самый дешёвый лот ВСЕГДА стоит ровно на флоре, поэтому
        # при живом эталоне лента структурно пустая (11.12: 248 лотов,
        # min ratio ровно 1.0). Лаг ловит новые лоты ниже флора на момент
        # последнего снапшота — это и есть сделка снайпера.
        # Fragment-аукционы — исключение: ставка на Fragment не двигает
        # флоры Getgems/Portals, сравниваем с ЖИВЫМ общим флором.
        if lot.source == "fragment":
            base = live_floor
        else:
            key = (lot.gift_name, str(lot.source or ""))
            now = time.monotonic()
            ttl = float(self.settings.REFERENCE_FLOOR_TTL_SEC)
            snap = self._ref_snapshots.get(key)
            if snap is None or (now - snap[1]) >= ttl:
                snap = (live_floor, now)
                self._ref_snapshots[key] = snap
                # Страховка от роста карты (gift x source + переименования).
                if len(self._ref_snapshots) > 4000:
                    self._ref_snapshots = {
                        k: v for k, v in self._ref_snapshots.items() if now - v[1] < ttl * 6
                    }
            base = snap[0]

        reference, basis = base, "collection"

        # Проверенные модели с реальным отдельным рынком
        if lot.model and lot.gift_name == "Plush Pepe":
            # Эталон модели — датасет, но пониженный до реально увиденного
            # краулером аска: «флор» датасета бывает зависшей хотелкой
            # (Yellow Hug «25498» при висящем непроданным лоте за 7500).
            model_floor = self._observed_model_floor(lot.gift_name, lot.model)
            prices = await self._dataset_trait_prices(lot.gift_name)
            if prices is not None:
                dataset_floor = prices.models.get(lot.model)
                if dataset_floor is not None:
                    dataset_floor = float(dataset_floor)
                    model_floor = (
                        dataset_floor
                        if model_floor is None
                        else min(model_floor, dataset_floor)
                    )
            if model_floor is not None and model_floor > base:
                cap = base * self.settings.TRAIT_FLOOR_MAX_RATIO
                if model_floor <= cap:
                    reference = round(model_floor, 2)
                    basis = f"model:{lot.model}"
                else:
                    # Логируем кэп один раз на (gift, model) за жизнь процесса —
                    # лоты переоцениваются на каждом 5-секундном проходе.
                    if (lot.gift_name, lot.model) not in self._capped_warned:
                        self._capped_warned.add((lot.gift_name, lot.model))
                        logger.warning(
                            "Model floor for %s/%s (%.1f TON) is %.1fx above collection floor — capped",
                            lot.gift_name,
                            lot.model,
                            model_floor,
                            model_floor / base,
                        )

        # Флор модели по площадкам от сканера Portals: лот встал ниже
        # минимума из Getgems, Portals (без него самого), Fragment и продаж.
        ladder_ref = float(lot.model_ref_price or 0.0)
        # Для Portals старый снимок коллекции или датасет редкой модели
        # не должны поднимать подтверждённый флор лестницы.
        if lot.model and ladder_ref > 0 and (lot.source == "portals" or ladder_ref > reference):
            reference = round(ladder_ref, 2)
            basis = f"model_floor:{lot.model}"

        # Эталон может быть еще выше: топ-бида автобая MRKT — покупатель уже
        # стоит с деньгами и готов забрать подарок этой коллекции. Лот дешевле
        # такого бида — мгновенная связка «купил на входе, продал в MRKT».
        bids = await self._mrkt_top_bids()
        bid_info = bids.get(lot.gift_name)
        if bid_info and bid_info["price"] > reference:
            return bid_info["price"], "mrkt_bid"

        return reference, basis

    # ------------------------------------------------------------------
    # Mock-движок
    # ------------------------------------------------------------------
    def _init_mock_state(self) -> None:
        for name, preset in GIFT_PRESETS.items():
            drift = random.uniform(-0.12, 0.12)
            self._mock_state[name] = {
                "floor": round(preset["base_floor"] * (1 + drift), 2),
                "change24h": round(drift * 100, 1),
            }

    def _mock_floors(self) -> dict[str, dict[str, Any]]:
        """Случайное блуждание флоров в пределах ±25% от базового значения."""
        result: dict[str, dict[str, Any]] = {}
        for name, preset in GIFT_PRESETS.items():
            st = self._mock_state[name]
            move = random.uniform(-0.008, 0.008)
            floor = st["floor"] * (1 + move)
            floor = min(preset["base_floor"] * 1.25, max(preset["base_floor"] * 0.75, floor))
            st["floor"] = round(floor, 2)
            st["change24h"] = round(max(-35.0, min(35.0, st["change24h"] + move * 100)), 1)

            result[name] = {
                "floor": st["floor"],
                "change_24h": st["change24h"],
                "liquidity": _liquidity_for(name),
                "image": preset.get("image"),
                "address": preset.get("address"),
            }
        return result

    def _mock_listings(self, source: str = "getgems") -> list[Lot]:
        """0–2 новых лота за опрос: цены в диапазоне −10%…−45% от флора.

        Каждый лот — конкретная МОДЕЛЬ подарка: картинка берется per-item
        рендером Fragment (gift/{slug}-{номер}.webp) — тот же узор и фон,
        что у этого NFT на Getgems. Ссылка ведет на живую страницу
        коллекции в Getgems.
        """
        roll = random.random()
        count = 2 if roll > 0.85 else (1 if roll > 0.30 else 0)
        lots: list[Lot] = []
        for _ in range(count):
            name = random.choice(GIFT_NAMES)
            preset = GIFT_PRESETS[name]
            floor = self._mock_state[name]["floor"]
            discount = random.uniform(0.10, 0.45)
            price = round(floor * (1 - discount), 2)
            model_number = random.randint(1, preset["supply"])
            base_url = getgems_collection_url(name)
            lots.append(
                Lot(
                    gift_name=name,
                    lot_number=f"#{model_number}",
                    price=price,
                    # У mock URL общий на коллекцию; фрагмент делает его
                    # уникальным для конкретного листинга (модель + цена),
                    # иначе персистентная дедупликация глушит поток.
                    marketplace_url=f"{base_url}#model={model_number}&price={price:.2f}",
                    image_url=fragment_model_image(name, model_number),
                    model_number=model_number,
                    source=source,
                )
            )
        return lots

    # ------------------------------------------------------------------
    # Адаптеры маркетплейсов (реальные эндпоинты; нужен токен сессии)
    # ------------------------------------------------------------------
    async def _fetch_tonnel_listings(self) -> list[Lot] | None:
        """Новые лоты Tonnel Network (api.tonnel.network, Bearer JWT).

        Токен получают из WebApp-сессии бота @tonnel_network_bot.
        Возвращает None при недоступности (Cloudflare/ошибка сети) —
        поток продолжается с остальных источников.
        """
        headers = {
            "Authorization": f"Bearer {self.settings.TONNEL_JWT}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        }
        try:
            async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
                resp = await client.post(
                    "https://api.tonnel.network/v2/page/gifts",
                    json={"page": 1, "limit": 20, "sort": {"field": "price", "order": 1}},
                )
                resp.raise_for_status()
                items = resp.json().get("gifts") or []
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Tonnel listings fetch failed (%s) — source skipped", exc)
            return None

        lots: list[Lot] = []
        for item in items:
            try:
                raw_name = str(item.get("gift_model", {}).get("name") or "")
                gift_name = self._gift_by_name(raw_name)
                if not gift_name:
                    continue
                price = float(item["price"]) / 1e9  # nanoton -> TON
                if price <= 0:
                    continue
                number = item.get("gift_num")
                model_number = int(number) if number is not None else None
                item_id = str(item.get("id") or "")
                item_addr = item.get("gift_address") or None
                clean_addr = friendly_address(item_addr) if item_addr else None
                attrs = item.get("attributes") or {}
                model = str(attrs.get("model")) if attrs.get("model") else None
                backdrop = str(attrs.get("backdrop")) if attrs.get("backdrop") else None
                symbol = str(attrs.get("symbol")) if attrs.get("symbol") else None
                lots.append(
                    Lot(
                        gift_name=gift_name,
                        lot_number=f"#{model_number}" if model_number else "#----",
                        price=round(price, 2),
                        marketplace_url=tonnel_lot_url(item_id),
                        item_address=clean_addr,
                        image_url=fragment_model_image(gift_name, model_number) if model_number else None,
                        model_number=model_number,
                        source="tonnel",
                        model=model,
                        backdrop=backdrop,
                        symbol=symbol,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return lots

    async def _fetch_mrkt_listings(self) -> list[Lot]:
        """MRKT больше не источник покупаемых лотов: их маркет — ордера-автобай
        (ставки покупателей, заполняются подарками через orders/fill).

        Ордера используются как эталон EXIT-цены в ``reference_price``
        (см. ``_mrkt_top_bids``), а не как покупаемые лоты — поэтому здесь
        всегда пусто, чтобы движок не сравнивал бида с флором.
        """
        return []

    # ------------------------------------------------------------------
    # TonAPI (экспериментально, с fallback на mock)
    # ------------------------------------------------------------------
    async def _fetch_tonapi_floors(self) -> dict[str, dict[str, Any]] | None:
        """Пытается получить флоры коллекций с tonapi.io.

        Требует адреса коллекций в ``settings.TONAPI_COLLECTIONS``.
        Возвращает ``None`` при любой проблеме -> вызывающий код уйдет в mock.
        """
        collections: dict[str, str] = self.settings.TONAPI_COLLECTIONS
        if not collections:
            logger.debug("TONAPI_COLLECTIONS is empty — using mock floors")
            return None

        headers = {"Accept": "application/json"}
        if self.settings.TONAPI_KEY:
            headers["Authorization"] = f"Bearer {self.settings.TONAPI_KEY}"

        result: dict[str, dict[str, Any]] = {}
        try:
            async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
                for gift_name, address in collections.items():
                    if gift_name not in GIFT_PRESETS:
                        continue
                    resp = await client.get(
                        f"{self.settings.TONAPI_BASE_URL}/nfts/collections/{address}"
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    floor = self._extract_tonapi_floor(payload)
                    if floor is None or floor <= 0:
                        continue
                    result[gift_name] = {
                        "floor": round(floor, 2),
                        # TonAPI не отдает историю 24ч в этом эндпоинте — считаем от базы.
                        "change_24h": round(
                            (floor - GIFT_PRESETS[gift_name]["base_floor"])
                            / GIFT_PRESETS[gift_name]["base_floor"]
                            * 100,
                            1,
                        ),
                        "liquidity": _liquidity_for(gift_name),
                    }
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("TonAPI floors fetch failed (%s) — falling back to mock", exc)
            return None

        # Подарки без адреса в конфиге добираем mock-значениями.
        if len(result) < len(GIFT_PRESETS):
            for name, mock_floor in self._mock_floors().items():
                result.setdefault(name, mock_floor)
        return result

    @staticmethod
    def _extract_tonapi_floor(payload: dict[str, Any]) -> float | None:
        """Достает флор из разных возможных форматов ответа TonAPI."""
        if not isinstance(payload, dict):
            return None
        # Вариант 1: floor_prices: [{value: nanoton, ...}]
        floor_prices = payload.get("floor_prices")
        if isinstance(floor_prices, list) and floor_prices:
            value = floor_prices[0].get("value")
            if isinstance(value, (int, float)) and value > 0:
                return float(value) / 1e9
        # Вариант 2: floor_price в нанотонах или TON
        raw = payload.get("floor_price")
        if isinstance(raw, (int, float)) and raw > 0:
            return float(raw) / 1e9 if raw > 1e6 else float(raw)
        return None

__all__ = [
    "GIFT_PRESETS",
    "GIFT_NAMES",
    "LEGACY_GIFT_ALIASES",
    "Lot",
    "MarketAPI",
    "TraitPrices",
    "extract_traits",
    "friendly_address",
    "getgems_collection_url",
    "getgems_item_url",
    "mrkt_lot_url",
    "tonnel_lot_url",
    "MRKT_MINIAPP_URL",
    "PORTALS_ITEM_URL",
    "PORTALS_MARKET_URL",
    "TONNEL_MARKET_URL",
    "MRKT_API_BASE",
    "mrkt_order_url",
    "fragment_model_image",
    "name_variants",
    "normalize_collection_name",
]
