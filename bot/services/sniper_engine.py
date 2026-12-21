"""SniperEngine — расчет выгоды лотов, дедупликация, матчинг алертов.

Математика арбитража (ЧАСТЬ 2 ТЗ):
    Net Profit = (Floor * 0.95) - Listing - 0.08
    Discount(%) = round(((Floor - Listing) / Floor) * 100, 1)
    discount >= 15  -> Snipe Signal
    discount >= 30  -> Hot Liquidation (пушится всем, PRO — мгновенно)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from bot.config import Settings
from bot.database import Database, active_alert_condition
from bot.models import Alert, SnipeSignal, User
from bot.services.market_api import Lot, MarketAPI, collection_floor, confirmed_model_floor
from bot.services.notifier import Notifier

logger = logging.getLogger(__name__)


@dataclass
class Signal:
    """Оцененный лот, прошедший порог снайпера."""

    gift_name: str
    lot_number: str
    floor_price: float
    deal_price: float
    discount_pct: float
    net_profit_ton: float
    marketplace_url: str
    image_url: str | None        # рендер конкретной модели (CDN Fragment)
    item_address: str | None     # адрес NFT в TON — для диплинков Tonkeeper
    source: str                  # маркетплейс-источник оффера: getgems|tonnel|mrkt
    is_hot: bool
    created_at: datetime
    model: str | None = None     # атрибут Model конкретного NFT (Barcelona, ...)
    backdrop: str | None = None  # атрибут Backdrop (Lemongrass, ...)
    symbol: str | None = None    # атрибут Symbol (Cap, ...)
    floor_basis: str | None = None  # "collection" | "model:<имя>"
    is_auction: bool = False     # лот-аукцион: deal_price = текущая ставка
    auction_end_ts: float | None = None  # unix ts конца (Fragment; Getgems не отдает)
    model_others: int | None = None      # базис model_floor: лотов модели дороже этого
    # Из чего собран флор модели (базис model_floor): якори по площадкам и
    # продажи — Getgems, Portals, Fragment, средняя цена и последние сделки.
    floor_sources: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "gift_name": self.gift_name,
            "lot_number": self.lot_number,
            "floor_price": self.floor_price,
            "deal_price": self.deal_price,
            "discount_pct": self.discount_pct,
            "net_profit_ton": self.net_profit_ton,
            "marketplace_url": self.marketplace_url,
            "image_url": self.image_url,
            "item_address": self.item_address,
            "source": self.source,
            "is_hot": self.is_hot,
            "model": self.model,
            "backdrop": self.backdrop,
            "symbol": self.symbol,
            "floor_basis": self.floor_basis,
            "is_auction": self.is_auction,
            "auction_end_ts": self.auction_end_ts,
            "model_others": self.model_others,
            "floor_sources": self.floor_sources,
            "created_at": self.created_at.isoformat() + "Z",
        }


def reprice_pricing(
    floor_price: float,
    deal_price: float,
    *,
    source: str | None,
    floor_basis: str | None,
    settings: Settings,
) -> tuple[float, float]:
    """Дисконт (%) и чистый профит (TON) для пары цен — формула build_signal.

    Отдельная функция, чтобы перепроверка ленты считала обновлённую
    карточку ровно той же математикой, что и первичный сигнал: иначе
    карточка после живого апдейта цены начала бы врать относительно новых.
    """
    if floor_price <= 0 or deal_price <= 0:
        return 0.0, 0.0
    # Дисконт может быть отрицательным (лот дороже эталона) — такие лоты
    # в ленту не попадают, их отсекает scan_once до сохранения.
    discount = round(((floor_price - deal_price) / floor_price) * 100, 1)
    # Эталон "mrkt_bid" — выход через ордер-автобай MRKT: комиссия их маркета.
    if (floor_basis or "") == "mrkt_bid":
        fee = getattr(settings, "MRKT_FEE", 0.05)
    elif hasattr(settings, "fee_for_source"):
        fee = settings.fee_for_source(source)
    else:
        fee = getattr(settings, "GETGEMS_FEE", 0.05)
    net_profit = round((floor_price * (1 - fee)) - deal_price - settings.TON_GAS, 2)
    return discount, net_profit


def build_signal(
    lot: Lot, floor_price: float, settings: Settings, *, floor_basis: str | None = None
) -> Signal | None:
    """Строит сигнал из лота по эталонной цене ``floor_price``.

    Эталон приходит из ``MarketAPI.reference_price``: флор модели лота, а
    если он неизвестен — флор коллекции. Сигнал строится без порога, чтобы
    вызывающий код сам решил, что делать (лента / пуш).
    """
    if floor_price <= 0 or lot.price <= 0:
        return None

    discount, net_profit = reprice_pricing(
        floor_price, lot.price, source=lot.source, floor_basis=floor_basis, settings=settings
    )
    is_hot = discount >= settings.HOT_THRESHOLD_PCT

    return Signal(
        gift_name=lot.gift_name,
        lot_number=lot.lot_number,
        floor_price=round(floor_price, 2),
        deal_price=lot.price,
        discount_pct=discount,
        net_profit_ton=net_profit,
        marketplace_url=lot.marketplace_url,
        image_url=lot.image_url,
        item_address=lot.item_address,
        source=lot.source,
        is_hot=is_hot,
        created_at=datetime.utcnow(),
        model=lot.model,
        backdrop=lot.backdrop,
        symbol=lot.symbol,
        floor_basis=floor_basis,
        is_auction=lot.is_auction,
        auction_end_ts=lot.auction_end_ts,
        model_others=lot.model_ref_others,
        floor_sources=lot.model_ref_sources,
    )


def is_feed_worthy(signal: Signal, min_profit_ton: float = 0.0) -> bool:
    """Лот попадает в ленту только если он реально выгоден.

    Лента снайпера — не список всех листингов маркета: в ней только лоты,
    которые дешевле эталона и дают чистый профит выше порога. Порог нужен,
    потому что лоты с +0.03 TON после комиссии маркетплейса — это ноль,
    а не сделка: деньги съест комиссия и газ. Понижать порог до «любого
    плюса» нельзя — лента снова забивается пылью (+0.02..0.15 TON).
    """
    return (
        signal.discount_pct > 0
        and signal.net_profit_ton > 0
        and signal.net_profit_ton >= float(min_profit_ton)
    )


def is_long_auction_junk(signal: Signal, settings: Settings) -> bool:
    """Долгий аукцион по дешёвой коллекции — витрина, а не сделка.

    Правило владельца (13.12): если до конца торгов больше
    AUCTION_LONG_REMAINING_DAYS, лот пускаем в ленту/пуш только когда
    флор коллекции > AUCTION_LONG_MIN_FLOOR_TON. Иначе чат забивается
    «аукционами, которые закончатся через год» по подаркам за 2 TON.
    """
    if not signal.is_auction or not signal.auction_end_ts:
        return False
    try:
        remaining = float(signal.auction_end_ts) - time.time()
    except (TypeError, ValueError):
        return False
    if remaining <= float(settings.AUCTION_LONG_REMAINING_DAYS) * 86400.0:
        return False
    try:
        floor = float(signal.floor_price or 0.0)
    except (TypeError, ValueError):
        floor = 0.0
    return floor <= float(settings.AUCTION_LONG_MIN_FLOOR_TON)


def is_model_floor_signal(signal: Any) -> bool:
    """Лот из сканера «ниже соседних лотов своей модели» (эталон — живой аск)."""
    return str(getattr(signal, "floor_basis", None) or "").startswith("model_floor:")


def evaluate_lot(lot: Lot, floor_price: float, settings: Settings) -> Signal | None:
    """Применяет формулу арбитража к лоту.

    Возвращает ``Signal`` если дисконт >= SNIPER_THRESHOLD_PCT, иначе ``None``.
    """
    signal = build_signal(lot, floor_price, settings)
    if signal is None or signal.discount_pct < settings.SNIPER_THRESHOLD_PCT:
        return None
    return signal


class SniperEngine:
    """Периодический сканер рынка: листинги -> сигналы -> пуш-рассылка.

    Дедупликация двухуровневая: L1 — in-memory LRU (быстро, в пределах
    процесса), L2 — таблица ``seen_lots`` в SQLite (переживает рестарт).
    """

    def __init__(
        self,
        market: MarketAPI,
        db: Database,
        notifier: Notifier,
        settings: Settings,
        *,
        on_scan: Callable[[], None] | None = None,
    ) -> None:
        self.market = market
        self.db = db
        self.notifier = notifier
        self.settings = settings
        # Колбэк для heartbeat: вызывается после каждого успешного прохода.
        self.on_scan = on_scan
        # L1-кэш дедупликации: один и тот же лот не ходит в БД повторно.
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_revision = 0
        # Периодическая перепроверка ленты (мёртвые сделки удаляются сами).
        self._last_feed_verify: float = 0.0
        # Ротационный курсор батчей перепроверки по источникам: окно
        # проверки = весь срок хранения, за проход берём FEED_VERIFY_MAX_PER_PASS.
        self._verify_cursor: dict[str, int] = {}
        # Сверка ленты в своей задаче (FEED_VERIFY_IN_BACKGROUND): с общим
        # темпом запросов к Portals она идёт минутами и не должна тормозить
        # проход скана — иначе свежие лоты обрабатываются с задержкой.
        self._verify_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Основной цикл
    # ------------------------------------------------------------------
    async def run(self) -> None:
        """Вечный цикл сканирования (запускается фоновым таском в боте)."""
        logger.info("SniperEngine started (interval=%.1fs)", self.settings.SCAN_INTERVAL_SEC)
        await self._prime_push_log()
        # Сканер «лот ниже соседних лотов своей модели» живёт в своём цикле:
        # его запросы не должны растягивать проход скана, а находки движок
        # забирает из очереди вместе с остальными лотами.
        ladder_scanner = getattr(self.market, "run_portals_ladder_scanner", None)
        ladder_task = asyncio.create_task(ladder_scanner()) if ladder_scanner else None
        try:
            while True:
                try:
                    await self.scan_once()
                except asyncio.CancelledError:
                    logger.info("SniperEngine cancelled")
                    raise
                except Exception:  # noqa: BLE001 — сканер не должен падать целиком
                    logger.exception("SniperEngine scan failed")
                await asyncio.sleep(self.settings.SCAN_INTERVAL_SEC)
        finally:
            if ladder_task is not None:
                ladder_task.cancel()
            if self._verify_task is not None:
                self._verify_task.cancel()

    async def _run_feed_verify(self) -> None:
        """Сверка ленты с перехватом ошибок: сбой проверки не роняет сканер."""
        try:
            await self.verify_feed()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — проверка не должна ломать скан
            logger.exception("Feed verification failed")

    async def _prime_push_log(self) -> None:
        """Стартовая защита от «проспама заново» после простоя бота.

        Пока бот был выключен, в ленте накапливались HOT-сделки. Без
        этого прейма первый же скан после старта разом отправил бы пуш
        по каждой из них (кулдаун в push_log пуст — пуши давно не шли).
        Решение: считаем последний HOT-лот ленты уже «отпушенным» —
        пишем его в push_log. Первый новый пуш после включения уйдет не
        раньше чем через PUSH_GLOBAL_COOLDOWN_SEC, а лента при этом
        полная. VIP-исключение остаётся живым: настоящая мега-сделка
        маркета пробьёт и этот стартовый молчан.
        """
        try:
            last_hot_at = await self.db.last_hot_signal_created_at()
            if last_hot_at is None:
                return
            cutoff = datetime.utcnow() - timedelta(
                seconds=float(self.settings.PUSH_GLOBAL_COOLDOWN_SEC)
            )
            if last_hot_at > cutoff:
                await self.db.record_push("startup")
                logger.info(
                    "Push log primed at startup: feed had a HOT deal %s — "
                    "first push delayed by cooldown",
                    last_hot_at,
                )
        except Exception:  # noqa: BLE001 — преймер не должен ронять сканер
            logger.exception("Push log priming failed")

    async def scan_once(self) -> list[Signal]:
        """Один проход: получить листинги, сохранить ВСЕ в ленту, разослать пуши."""
        # Периодическая перепроверка ленты: мёртвые сделки (лот ушёл в
        # аукцион, подорожал, продан) вычищаются сами — иначе карточка
        # висит днями с ценой, которой больше нет.
        now_mono = time.monotonic()
        if now_mono - self._last_feed_verify >= self.settings.FEED_VERIFY_INTERVAL_SEC:
            if not self.settings.FEED_VERIFY_IN_BACKGROUND:
                self._last_feed_verify = now_mono
                await self._run_feed_verify()
            elif self._verify_task is None or self._verify_task.done():
                # Предыдущая сверка ещё идёт — новую не запускаем.
                self._last_feed_verify = now_mono
                self._verify_task = asyncio.create_task(self._run_feed_verify())

        floors = await self.market.get_floors()
        lots = await self.market.get_listings()

        signals: list[Signal] = []
        persisted = 0
        skipped_above_floor = 0
        skipped_long_auction = 0
        for lot in lots:
            floor_info = floors.get(lot.gift_name)
            if floor_info is None:
                continue

            # Эталон — флор ИМЕННО ЭТОЙ модели лота: у Plush Pepe общий флор
            # коллекции 6470 TON, а модель Leonardo стоит 25500 TON.
            reference, basis = await self._reference(lot, floors)
            if reference <= 0:
                continue

            # В очереди может лежать лот, собранный по старым правилам.
            # Отбрасываем до дедупликации, записи в БД и любых уведомлений.
            if (basis or "").startswith("model_floor:") and not confirmed_model_floor(
                lot.model_ref_sources, reference
            ):
                continue
            signal = build_signal(lot, reference, self.settings, floor_basis=basis)
            if signal is None:
                continue

            # В ленту попадают только лоты ниже эталона с профитом не меньше
            # FEED_MIN_PROFIT_TON после комиссий. Наценка — не сделка.
            if not is_feed_worthy(signal, self.settings.FEED_MIN_PROFIT_TON):
                skipped_above_floor += 1
                continue

            # Долгий аукцион по дешёвой коллекции — витрина, не сделка:
            # ни в ленту, ни в пуш (правило владельца 13.12).
            if is_long_auction_junk(signal, self.settings):
                skipped_long_auction += 1
                continue

            if signal.is_auction and signal.auction_end_ts and signal.auction_end_ts <= time.time():
                continue
            if self._already_seen(lot.marketplace_url):
                continue

            # Проверяем только выгодные кандидаты. При сбое не занимаем URL
            # в дедупликации, иначе реальный лот пропадёт до конца срока хранения.
            if lot.source == "getgems" and not lot.is_auction and lot.getgems_sale_address is not None:
                price = await self.market.getgems_fixed_price(
                    lot.getgems_sale_address, lot.item_address or ""
                )
                if not price or round(price, 2) != lot.price:
                    continue

            # Аукцион пушим только после подтверждения, что торги идут:
            # иначе в чат уходит алерт по лоту, который перепроверка через
            # пару минут удаляет как мёртвый (B-Day Candle 03.12: пуш
            # −45.5% в 12:08, удаление в 12:11 — «в чате есть, в ленте нет»).
            # unknown = карточка попадает в ленту, но без пуша.
            notify = True
            if signal.is_auction:
                verdict = await self._confirm_auction(signal)
                if verdict == "dead":
                    continue
                # Аукционы в чат не уходим (правило владельца 20.12):
                # подтверждённая карточка остаётся только в ленте Mini App.
                notify = verdict == "live" and self.settings.PUSH_AUCTIONS_ENABLED
            elif is_model_floor_signal(signal):
                # Сканер нашёл лот в фоне, а скан забрал его спустя минуты:
                # до пуша сверяем, что его не купили и не переписали цену.
                verdict = await self._confirm_model_floor_lot(signal)
                if verdict == "dead":
                    logger.info(
                        "Model-floor lot gone before dispatch: %s %s / %s",
                        signal.gift_name,
                        signal.lot_number,
                        signal.model,
                    )
                    continue
                notify = verdict == "live" and bool(self.settings.PORTALS_LADDER_PUSH)

            # Закрытый лот не резервирует URL для следующего выставления.
            if not await self._claim_lot(lot.marketplace_url):
                continue
            await self._persist_and_dispatch(signal, notify=notify)
            persisted += 1
            if signal.discount_pct >= self.settings.SNIPER_THRESHOLD_PCT:
                signals.append(signal)

        if persisted or skipped_above_floor or skipped_long_auction:
            logger.info(
                "Scan: %d deal(s) persisted, %d listing(s) skipped above floor, "
                "%d long auction(s) filtered, %d above %.0f%% push threshold: %s",
                persisted,
                skipped_above_floor,
                skipped_long_auction,
                len(signals),
                self.settings.SNIPER_THRESHOLD_PCT,
                ", ".join(f"{s.gift_name}/{s.model or '?'} -{s.discount_pct}%" for s in signals[:5]),
            )
        if self.on_scan is not None:
            try:
                self.on_scan()
            except Exception:  # noqa: BLE001 — телеметрия не должна ломать скан
                logger.exception("scan callback failed")
        return signals

    # ------------------------------------------------------------------
    # Внутренние шаги
    # ------------------------------------------------------------------
    async def _verify_batch(self, source: str) -> list[Any]:
        """Батч сигналов источника для перепроверки: вся неделя, по кругу.

        Окно = SNIPE_SIGNALS_RETENTION_HOURS (не 48 часов: пережившие два
        дня карточки выпадали из проверки и висели до чистки). Строк мало
        (обычно < FEED_VERIFY_MAX_PER_PASS) — проверяются все за один
        проход; при накоплении идем по кругу старейшими первыми, чтобы
        бюджет TonAPI не ломать и старые зомби-лоты не отрезались
        limit'ом «свежих».
        """
        signals = await self.db.signals_for_verification(
            source, hours=int(self.settings.SNIPE_SIGNALS_RETENTION_HOURS), oldest_first=True
        )
        if not signals:
            return []
        cap = int(self.settings.FEED_VERIFY_MAX_PER_PASS)
        if len(signals) <= cap:
            return signals
        start = self._verify_cursor.get(source, 0) % len(signals)
        batch = [signals[(start + i) % len(signals)] for i in range(cap)]
        self._verify_cursor[source] = (start + cap) % len(signals)
        return batch

    @staticmethod
    def _signal_nft_address(signal: Any) -> str:
        """Адрес NFT для факт-чека: из сигнала или из ссылки Getgems.

        У старых getgems-аукционов item_address пустой (парсер тогда не
        заполнял адрес) — адрес лежит в marketplace_url
        (getgems.io/nft/<addr>), иначе такие карточки не проверялись
        никогда (B-Day Candle #247205 висел 6 дней с мертвым аукционом
        2025-го).
        """
        if signal.item_address:
            return str(signal.item_address)
        match = re.search(
            r"getgems\.io/nft/([0-9A-Za-z:_-]+)", str(signal.marketplace_url or "")
        )
        return match.group(1) if match else ""

    async def verify_feed(self) -> int:
        """Перепроверка сохранённых сделок против живых лотов.

        Окно проверки — ВЕСЬ срок хранения сигналов, не 48 часов: карточка,
        пережившая два дня, раньше выпадала из проверки и висела в ленте
        до общей чистки (7 суток) — зомби-аукционы 2025-го доживали неделю
        (B-Day Candle #247205: end_time 2025-12-08, «ставка 3.0» без права
        ставки). Сетевые источники проверяются ротационными батчами
        (FEED_VERIFY_MAX_PER_PASS на источник за проход), безсетевые
        проверки (таймеры аукционов, сверка флоров) идут по всему окну.

        Portals не отличает аукцион от продажи в /nfts/search (price там и
        для аукциона = текущая ставка), поэтому записи ленты
        переспрашиваются напрямую: если лот больше не ``listed`` — запись
        удаляется; если цена уехала — карточка ПЕРЕСЧИТЫВАЕТСЯ под живую
        цену (вверх за допуск — удаляется: это уже не та сделка). Сетевые
        сбои ничего не меняют — только подтверждённые изменения.
        Вторая проверка — сверка с текущими флорами обеих площадок: эталон
        на карточке обновляется вслед за рынком, а сделка, оказавшаяся
        выше нового эталона, удаляется.
        """
        retention_hours = int(self.settings.SNIPE_SIGNALS_RETENTION_HOURS)
        signals = await self._verify_batch("portals")
        removed = 0
        updated = 0
        for signal in signals:
            match = re.search(r"startapp=gift_([0-9a-fA-F-]{36})", signal.marketplace_url or "")
            if not match:
                continue
            item = await self.market.fetch_portals_item(match.group(1))
            if item is None:
                continue
            if str(item.get("status") or "") != "listed":
                await self._remove_closed(signal)
                removed += 1
                continue
            try:
                live_price = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            result = await self._apply_live_price(signal, live_price)
            if result == "removed":
                removed += 1
            elif result == "updated":
                updated += 1
            if result != "removed" and is_model_floor_signal(signal):
                # Эталон такой карточки — флор модели по площадкам: сверяем
                # его заново (Getgems, Portals без лота, Fragment и продажи), а
                # не с флором коллекции — лот стоит выше него, и общая
                # сверка молчит.
                ladder = await self._verify_model_floor(signal, live_price)
                if ladder == "removed":
                    await self.db.delete_snipe_signal(signal.id)
                    removed += 1
                elif ladder == "updated":
                    updated += 1
        # Истёкшие таймеры аукционов: Fragment отдаёт время конца прямо в
        # сетке, поэтому истёкший аукцион (выигран или закрыт без ставок)
        # чистится БЕЗ сети — по одному полю. Getgems дополнительно сверяется
        # с состоянием sale-контракта ниже. Заодно чистятся standby-аукционы
        # (торги не стартовали, таймер «через год+» — Lunar Snake #200200
        # с end 2027): живой аукцион заканчивается в пределах дней.
        # Долгие аукционы: истёкшие и «витринные» (остаток >14 дней при
        # флоре <=70 TON) чистим. Дорогие долгие аукционы (>70 TON) —
        # рабочий формат и остаются (правило владельца 13.12).
        for source in ("getgems", "fragment"):
            for signal in await self.db.signals_for_verification(
                source, hours=retention_hours
            ):
                if not signal.is_auction or not signal.auction_end_ts:
                    continue
                try:
                    end_ts = float(signal.auction_end_ts)
                except (TypeError, ValueError):
                    continue
                if end_ts <= time.time():
                    await self._remove_closed(signal)
                    removed += 1
                elif is_long_auction_junk(signal, self.settings):
                    await self.db.delete_snipe_signal(signal.id)
                    removed += 1
        # Фрагментовые лоты сверяются со страницей самого лота (сетка
        # ротируется — отсутствие в одном проходе не доказательство).
        # Страница отвечает явным статусом: "auction" (торги идут),
        # "sold", "forsale"; сбой или неоднозначная разметка = «не знаем»,
        # карточку не трогаем.
        for signal in await self._verify_batch("fragment"):
            try:
                page_state = await self.market.fetch_fragment_item_state(
                    signal.marketplace_url or ""
                )
            except Exception:  # noqa: BLE001 — сбой проверки = ничего не удаляем
                continue
            if page_state == "sold":
                await self._remove_closed(signal)
                removed += 1
                continue
            if signal.is_auction:
                # Подтверждённые статусы: "sold" уже отсеян выше,
                # "forsale" = аукцион ушёл в фикс (карточка аукциона
                # мертва), "auction" = торги идут — пересчитываем ставку.
                # None (сеть/капча/разметка) = «не знаем», карточку НЕ
                # трогаем: транзиентный сбой Fragment не должен стирать
                # реальную сделку (628 HTTP 500 от fragment.com за неделю).
                if page_state == "forsale":
                    await self._remove_closed(signal)
                    removed += 1
                    continue
                if page_state != "auction":
                    continue
                # Ставку перебивают — карточка должна жить по живой цене,
                # а не показывать цену на момент находки (Astral Shard
                # #4430: «2.0» в ленте против 59 TON на Fragment). Рост
                # для аукциона — норма: _apply_live_price пересчитывает
                # и удаляет, если ставка ушла выше эталона.
                bid = await self.market.fetch_fragment_item_bid(
                    signal.marketplace_url or ""
                )
                if bid is not None and bid > 0:
                    result = await self._apply_live_price(
                        signal, bid, allow_rise_removal=False
                    )
                    if result == "removed":
                        removed += 1
                    elif result == "updated":
                        updated += 1
                continue
            # Фикс-лот: "auction" = лот конвертнули в аукцион (сделка
            # умерла). "forsale"/None = статус не противоречит продаже
            # (None — сеть/неоднозначная разметка, наугад не удаляем):
            # сверяем цену напрямую — карточка обновляется или удаляется.
            if page_state == "auction":
                await self._remove_closed(signal)
                removed += 1
                continue
            live_price = await self.market.fetch_fragment_item_price(
                signal.marketplace_url or ""
            )
            if live_price is None:
                continue
            result = await self._apply_live_price(signal, live_price)
            if result == "removed":
                removed += 1
            elif result == "updated":
                updated += 1
        # То же для getgems-лотов, но через TonAPI: у Portals был свой
        # факт-чекер, а getgems-карточки жили в ленте даже когда лот уже
        # куплен, ушёл в аукцион или продавец поднял цену. TonAPI отвечает
        # sale-объектом только у лота, который реально стоит на продаже.
        for signal in await self._verify_batch("getgems"):
            nft_address = self._signal_nft_address(signal)
            if not nft_address:
                continue
            item = await self.market.fetch_tonapi_item(nft_address)
            if item is None:
                continue  # сеть/лимиты — наугад ничего не удаляем
            sale = item.get("sale") or {}
            if not sale:
                # продан/снят с продажи (аукцион закрылся без ставок — тоже сюда).
                await self._remove_closed(signal)
                removed += 1
                continue
            if not signal.is_auction and str(sale.get("type") or "") == "AuctionSale":
                # При смене типа лота URL остаётся прежним.
                await self._remove_closed(signal)
                removed += 1
                continue
            sale_addr = str(sale.get("address") or "")
            if not signal.is_auction:
                # Аукцион под видом фикса: TonAPI больше не отдает sale.type,
                # аукционный контракт узнаем по интерфейсу (nft_auction_v1) —
                # «цена» в sale это текущая ставка, покупкой она не является.
                # Аукционные карточки (is_auction) это РАБОЧИЙ формат: их
                # перепроверяет сверка эталона ниже (ставка перебита > эталона
                # → удаление), здесь их не трогаем.
                if sale_addr and await self.market.is_auction_sale(sale_addr) is True:
                    await self._remove_closed(signal)
                    removed += 1
                    continue
                if sale_addr:
                    price = await self.market.getgems_fixed_price(sale_addr, nft_address)
                    if price is None:
                        continue
                    if price == 0:
                        await self._remove_closed(signal)
                        removed += 1
                        continue
                    result = await self._apply_live_price(signal, price)
                    if result == "removed":
                        removed += 1
                    elif result == "updated":
                        updated += 1
                    continue
            if signal.is_auction and sale_addr:
                # Контрактный факт-чекер: sale-объект жив, пока аукцион не
                # закрыт, поэтому «висящие» карточки отличаются именно
                # состоянием контракта (end?/is_canceled?/end_time).
                try:
                    state = await self.market.getgems_auction_state(sale_addr)
                except Exception:  # noqa: BLE001 — сбой проверки = ничего не удаляем
                    state = None
                if state is not None:
                    if state.get("accepting_bids") is False:
                        # контракт подтвердил: ставки больше не принимаются.
                        await self._remove_closed(signal)
                        removed += 1
                        continue
                    end_ts = state.get("end_time")
                    if end_ts and end_ts != signal.auction_end_ts:
                        signal.auction_end_ts = end_ts
                        if end_ts <= time.time() or is_long_auction_junk(signal, self.settings):
                            await self._remove_closed(signal)
                            removed += 1
                            continue
                        await self.db.update_auction_end(signal.id, end_ts)
                    try:
                        contract_bid = float(state.get("last_bid_ton") or 0.0)
                    except (TypeError, ValueError):
                        contract_bid = 0.0
                    if contract_bid > 0:
                        # Последняя ставка с самого контракта — свежее
                        # sale.price из ответа NFT: карточка живет по ней.
                        result = await self._apply_live_price(
                            signal, contract_bid, allow_rise_removal=not signal.is_auction
                        )
                        if result == "removed":
                            removed += 1
                        elif result == "updated":
                            updated += 1
                        continue
            try:
                live_price = int(sale["price"]["value"]) / 1e9
            except (KeyError, TypeError, ValueError):
                continue
            result = await self._apply_live_price(
                signal, live_price, allow_rise_removal=not signal.is_auction
            )
            if result == "removed":
                removed += 1
            elif result == "updated":
                updated += 1
        # Сверка с ТЕКУЩИМИ флорами: рынок едет — сделка, пойманная ниже флора,
        # после общего пересчёта рынка оказывается выше нового флора. Такая строка
        # уже не сделка и только вводит в заблуждение (карточка показывает скидку
        # от старого флора). Флоры берём из общего кэша — те же, что ест скан.
        # Model-базис перепроверяем тем же reference_price: его эталон может
        # упасть, когда краулер увидел реальные аски модели (датасет врёт).
        # Сделка ниже нового эталона остаётся, но зачёркнутый флор и дисконт
        # на карточке обновляются: «46 TON» при живом флоре 45 — то же враньё,
        # что и устаревшая цена лота.
        recent: list[Any] = []
        seen_ids: set[int] = set()
        for source in ("getgems", "portals", "fragment"):
            for sig in await self.db.signals_for_verification(
                source, hours=retention_hours
            ):
                if sig.id not in seen_ids:
                    seen_ids.add(sig.id)
                    recent.append(sig)
        if recent:
            try:
                floors = await self.market.get_floors()
            except Exception:  # noqa: BLE001 — нет флоров, нет сверки, вслепую не удаляем
                floors = {}
            bids = {}
            if any(s.floor_basis == "mrkt_bid" for s in recent):
                bids = await self.market._mrkt_top_bids()
            for signal in recent:
                ref = 0.0
                ref_basis: str | None = None
                if signal.floor_basis == "collection":
                    info = floors.get(signal.gift_name) or {}
                    ref = collection_floor(info)
                elif signal.floor_basis == "mrkt_bid":
                    ref = (bids.get(signal.gift_name) or {}).get("price")
                    if not ref:
                        await self.db.delete_snipe_signal(signal.id)
                        removed += 1
                        continue
                elif (signal.floor_basis or "").startswith("model:"):
                    stub = Lot(
                        gift_name=signal.gift_name,
                        lot_number=signal.lot_number,
                        price=signal.deal_price,
                        marketplace_url=signal.marketplace_url or "",
                        item_address=signal.item_address,
                        image_url=signal.image_url,
                        source=signal.source,
                        model=signal.model,
                        backdrop=signal.backdrop,
                        symbol=signal.symbol,
                    )
                    try:
                        ref, ref_basis = await self.market.reference_price(stub, floors)
                    except Exception:  # noqa: BLE001 — сверка не должна ронять скан
                        continue
                try:
                    ref = float(ref or 0.0)
                except (TypeError, ValueError):
                    continue
                if ref <= 0 or ref_basis == "mrkt_bid":
                    continue
                discount, profit = reprice_pricing(
                    ref, float(signal.deal_price), source=signal.source,
                    floor_basis=signal.floor_basis, settings=self.settings,
                )
                if discount <= 0 or profit <= 0 or profit < self.settings.FEED_MIN_PROFIT_TON:
                    await self.db.delete_snipe_signal(signal.id)
                    removed += 1
                    continue
                if abs(round(ref, 2) - float(signal.floor_price)) >= 0.005:
                    await self.db.update_snipe_signal_pricing(
                        signal.id,
                        deal_price=float(signal.deal_price or 0.0),
                        discount_pct=discount,
                        net_profit_ton=profit,
                        floor_price=round(ref, 2),
                    )
                    updated += 1

        if removed or updated:
            logger.info(
                "Feed verification: %d stale deal(s) removed, %d card(s) repriced to live market",
                removed,
                updated,
            )
        return removed

    async def _apply_live_price(
        self, signal: Any, live_price: float, *, allow_rise_removal: bool = True
    ) -> str | None:
        """Сверяет карточку с живой ценой лота: "removed" | "updated" | None.

        Лот жив, но цена на маркете уехала. Вверх за допуск — продавец
        передумал, это уже не та сделка: карточка удаляется. Вниз (любой
        размер) или вверх в пределах допуска — карточка ПЕРЕСЧИТЫВАЕТСЯ
        под живую цену: показывать «46 TON», когда на маркете уже 45 —
        ровно то, за что ленту ругают; а сделку, подешевевшую на 100 TON,
        удалять вместо обновления — терять лучшую цену входа.
        Для аукционов (allow_rise_removal=False) рост ставки — норма:
        карточку обновляем всегда, а удаляет её сверка эталона, когда
        ставка перебила флор.
        """
        try:
            stored = float(signal.deal_price)
        except (TypeError, ValueError):
            return None
        if stored <= 0 or live_price <= 0:
            return None
        if live_price > stored and allow_rise_removal:
            deviation = (live_price - stored) / stored
            if deviation > self.settings.FEED_VERIFY_PRICE_TOLERANCE:
                # продавец поднял цену за допуск: это уже не та сделка.
                await self.db.delete_snipe_signal(signal.id)
                return "removed"
        if abs(round(live_price, 2) - round(stored, 2)) < 0.005:
            return None  # цена не изменилась
        discount, profit = reprice_pricing(
            float(signal.floor_price or 0.0),
            live_price,
            source=signal.source,
            floor_basis=signal.floor_basis,
            settings=self.settings,
        )
        if signal.is_auction and (
            discount <= 0 or profit < self.settings.FEED_MIN_PROFIT_TON
        ):
            await self.db.delete_snipe_signal(signal.id)
            return "removed"
        await self.db.update_snipe_signal_pricing(
            signal.id,
            deal_price=live_price,
            discount_pct=discount,
            net_profit_ton=profit,
        )
        return "updated"

    async def _reference(self, lot: Lot, floors: dict[str, dict[str, Any]]) -> tuple[float, str]:
        """Эталонная цена лота: флор его модели, иначе флор коллекции."""
        getter = getattr(self.market, "reference_price", None)
        if getter is not None:
            reference, basis = await getter(lot, floors)
            if reference > 0:
                return reference, basis
        info = floors.get(lot.gift_name) or {}
        return collection_floor(info), "collection"

    def _already_seen(self, url: str) -> bool:
        # После ротации SQLite прежний LRU не должен блокировать повторные продажи.
        if self._seen_revision != self.db.seen_revision:
            self._seen.clear()
            self._seen_revision = self.db.seen_revision
        return url in self._seen

    async def _remove_closed(self, signal: Any) -> None:
        """Снятый лот освобождает URL. При переоценке активного лота защита остаётся."""
        if await self.db.delete_snipe_signal(signal.id, release_url=True):
            self._seen.pop(signal.marketplace_url, None)
            discard = getattr(self.market, "discard_listing", None)
            if discard:
                discard(signal.marketplace_url)

    async def _claim_lot(self, url: str) -> bool:
        """Проверяет дедупликацию в L1 и атомарно фиксирует лот в БД."""
        if self._already_seen(url):
            return False

        claimed = await self.db.claim_seen_lot(url)
        # Помещаем URL в L1 в любом случае: повторные сканы не будут
        # дергать БД, даже если лот был отмечен еще до рестарта.
        self._remember_lot(url)
        return claimed

    def _remember_lot(self, url: str) -> None:
        self._seen[url] = None
        # Ограничиваем размер кэша дедупликации.
        while len(self._seen) > self.settings.SEEN_LOTS_CACHE_SIZE:
            self._seen.popitem(last=False)

    async def _confirm_auction(self, signal: Signal) -> str:
        """Проверяет аукцион ДО пуша: жив ли и по какой цене идут торги.

        "live" — торги идут, сигнал пересчитан по живой ставке;
        "dead" — аукцион закрыт/снят/ставка ушла выше эталона;
        "unknown" — проверить не смогли (сеть/капча/разметка): карточку
        сохраняем, но НЕ пушим, чтобы в чат не уходили алерты по мёртвым
        лотам (B-Day Candle 03.12: пуш −45.5%, через 3 минуты удалён).
        """
        if signal.source == "fragment":
            try:
                state = await self.market.fetch_fragment_item_state(
                    signal.marketplace_url or ""
                )
            except Exception:  # noqa: BLE001 — не смогли проверить = не пушим
                return "unknown"
            if state is None:
                return "unknown"
            if state != "auction":
                return "dead"
            try:
                bid = await self.market.fetch_fragment_item_bid(
                    signal.marketplace_url or ""
                )
            except Exception:  # noqa: BLE001
                return "unknown"
            return self._reprice_auction(signal, bid)

        if signal.source == "getgems":
            address = self._signal_nft_address(signal)
            if not address:
                return "unknown"
            try:
                item = await self.market.fetch_tonapi_item(address)
            except Exception:  # noqa: BLE001
                return "unknown"
            if item is None:
                return "unknown"
            sale = item.get("sale") or {}
            if not sale:
                return "dead"  # снят/продан — пушить нечего
            sale_addr = str(sale.get("address") or "")
            if not sale_addr:
                return "unknown"
            try:
                state = await self.market.getgems_auction_state(sale_addr)
            except Exception:  # noqa: BLE001
                return "unknown"
            if state is None:
                return "unknown"
            if state.get("accepting_bids") is False:
                return "dead"
            if state.get("end_time"):
                signal.auction_end_ts = state["end_time"]
                if signal.auction_end_ts <= time.time() or is_long_auction_junk(signal, self.settings):
                    return "dead"
            try:
                bid = float(state.get("last_bid_ton") or 0.0)
            except (TypeError, ValueError):
                bid = 0.0
            if bid <= 0:
                try:
                    bid = int(sale["price"]["value"]) / 1e9
                except (KeyError, TypeError, ValueError):
                    return "unknown"
            return self._reprice_auction(signal, bid)

        return "unknown"

    def _reprice_auction(self, signal: Signal, live_bid: float) -> str:
        """Пересчитывает аукцион по живой ставке; "live" | "dead"."""
        if live_bid is None or live_bid <= 0:
            return "unknown"
        try:
            stored = float(signal.deal_price)
        except (TypeError, ValueError):
            return "unknown"
        if abs(round(live_bid, 2) - round(stored, 2)) < 0.005:
            return "live"
        discount, profit = reprice_pricing(
            float(signal.floor_price or 0.0),
            live_bid,
            source=signal.source,
            floor_basis=signal.floor_basis,
            settings=self.settings,
        )
        if discount <= 0 or profit < self.settings.FEED_MIN_PROFIT_TON:
            return "dead"  # ставка перебила эталон — это уже не сделка
        signal.deal_price = round(live_bid, 2)
        signal.discount_pct = discount
        signal.net_profit_ton = profit
        signal.is_hot = discount >= self.settings.HOT_THRESHOLD_PCT
        return "live"

    @staticmethod
    def _portals_lot_id(signal: Any) -> str:
        """id лота Portals из его deep-link (пусто — ссылка не нашего формата)."""
        match = re.search(r"startapp=gift_([0-9a-fA-F-]{36})", str(signal.marketplace_url or ""))
        return match.group(1).lower() if match else ""

    async def _confirm_model_floor_lot(self, signal: Signal) -> str:
        """Снайпер-лот Portals ДО пуша: жив ли и по той ли цене.

        "live" — лот стоит, цена подтверждена (или пересчитана под живую);
        "dead" — куплен/снят/подорожал так, что перестал быть сделкой;
        "unknown" — проверить не смогли: карточку сохраняем, но не пушим.
        """
        lot_id = self._portals_lot_id(signal)
        if not lot_id:
            return "unknown"
        try:
            item = await self.market.fetch_portals_item(lot_id)
        except Exception:  # noqa: BLE001 — не смогли проверить = не пушим
            return "unknown"
        if item is None:
            return "unknown"
        if str(item.get("status") or "") != "listed":
            return "dead"
        try:
            live_price = float(item.get("price"))
        except (TypeError, ValueError):
            return "unknown"
        if live_price <= 0:
            return "unknown"
        return self._reprice_model_floor(signal, live_price)

    async def _verify_model_floor(self, signal: Any, live_price: float) -> str | None:
        """Сверка карточки с флором модели по площадкам: "removed" | "updated" | None.

        При недоступности Getgems сохраняем ранее подтверждённые карточки. При подтверждённом
        флоре обновляем также источники и продажи, даже если цена прежняя.
        """
        model = str(signal.floor_basis or "").split(":", 1)[1]
        try:
            ladder = await self.market.fetch_portals_model_ladder(signal.gift_name, model)
        except Exception:  # noqa: BLE001 — сбой проверки = ничего не удаляем
            return None
        if ladder is None:
            return None
        lot_id = self._portals_lot_id(signal)
        others = [price for price, item_id in ladder if item_id.lower() != lot_id]
        try:
            reference = await self.market.model_floor_reference(
                signal.gift_name,
                model,
                portals_ask=min(others) if others else None,
                others=len(others),
            )
        except Exception:  # noqa: BLE001 — сбой проверки = ничего не удаляем
            return None
        if reference is None:
            # При сбое оставляем только ранее подтверждённую цену.
            try:
                saved = json.loads(getattr(signal, "floor_sources", None) or "null")
            except (TypeError, ValueError):
                saved = None
            return None if confirmed_model_floor(saved, signal.floor_price) else "removed"
        floor = reference.get("ref")
        if not floor or not confirmed_model_floor(reference, float(floor)):
            return "removed"
        floor = float(floor)
        discount, profit = reprice_pricing(
            floor,
            float(live_price),
            source=signal.source,
            floor_basis=signal.floor_basis,
            settings=self.settings,
        )
        if discount < self.settings.SNIPER_THRESHOLD_PCT or profit < self.settings.FEED_MIN_PROFIT_TON:
            return "removed"  # рынок подешевел — лот больше не ниже флора
        try:
            stored_floor = round(float(signal.floor_price or 0.0), 2)
        except (TypeError, ValueError):
            return None
        try:
            stored_sources = json.loads(getattr(signal, "floor_sources", None) or "null")
        except (TypeError, ValueError):
            stored_sources = None
        if abs(round(floor, 2) - stored_floor) >= 0.005 or stored_sources != reference:
            await self.db.update_snipe_signal_pricing(
                signal.id,
                deal_price=live_price,
                discount_pct=discount,
                net_profit_ton=profit,
                floor_price=round(floor, 2),
                floor_sources=json.dumps(reference, ensure_ascii=False),
            )
            return "updated"
        return None

    def _reprice_model_floor(self, signal: Signal, live_price: float) -> str:
        """Пересчитывает снайпер-лот по живой цене; "live" | "dead"."""
        try:
            stored = float(signal.deal_price)
        except (TypeError, ValueError):
            return "unknown"
        if abs(round(live_price, 2) - round(stored, 2)) < 0.005:
            return "live"
        discount, profit = reprice_pricing(
            float(signal.floor_price or 0.0),
            live_price,
            source=signal.source,
            floor_basis=signal.floor_basis,
            settings=self.settings,
        )
        if discount < self.settings.SNIPER_THRESHOLD_PCT or profit < self.settings.FEED_MIN_PROFIT_TON:
            return "dead"  # продавец поднял цену — это уже не та сделка
        signal.deal_price = round(live_price, 2)
        signal.discount_pct = discount
        signal.net_profit_ton = profit
        signal.is_hot = discount >= self.settings.HOT_THRESHOLD_PCT
        return "live"

    async def _persist_and_dispatch(self, signal: Signal, *, notify: bool = True) -> None:
        """Сохраняет сигнал в БД и (по флагу) рассылает уведомления.

        Запись коммитится ДО отправки: сбой пуша не должен откатывать
        карточку (класс бага «бан не сохранился из-за упавшего ответа»).
        """
        async with self.db.session() as session:
            session.add(
                SnipeSignal(
                    gift_name=signal.gift_name,
                    lot_number=signal.lot_number,
                    floor_price=signal.floor_price,
                    deal_price=signal.deal_price,
                    discount_pct=signal.discount_pct,
                    net_profit_ton=signal.net_profit_ton,
                    marketplace_url=signal.marketplace_url,
                    image_url=signal.image_url,
                    item_address=signal.item_address,
                    source=signal.source,
                    model=signal.model,
                    backdrop=signal.backdrop,
                    symbol=signal.symbol,
                    floor_basis=signal.floor_basis,
                    is_auction=signal.is_auction,
                    auction_end_ts=signal.auction_end_ts,
                    model_others=signal.model_others,
                    floor_sources=(
                        json.dumps(signal.floor_sources, ensure_ascii=False)
                        if signal.floor_sources
                        else None
                    ),
                    created_at=signal.created_at,
                )
            )

        if not notify:
            return
        if signal.is_auction and not self.settings.PUSH_AUCTIONS_ENABLED:
            return  # аукционы — только карточка в ленте, никаких сообщений в чат

        # HOT-лот уходит всем пользователям (PRO мгновенно, FREE +45с).
        # Анти-спам (правило владельца 13.12, «не спамить в 2 ночи»):
        #   1) тихие часы UTC — ночью HOT-пуши не шлются вообще;
        #   2) ОДИН пуш раз в PUSH_GLOBAL_COOLDOWN_SEC (30 мин), глобально;
        #      исключение — VIP-сделка маркета (не аукцион, флор >100,
        #      ниже флора, дисконт >=50%): пробивает очередь сразу;
        #   3) учет в таблице push_log — рестарт НЕ сбрасывает лимиты
        #      и при старте бота НИЧЕГО не перепушится: лоты, сохраненные
        #      в ленту пока бот был выключен, пуша не получают — пуши
        #      уходят только за лотами, найденными в этом проходе скана.
        # Карточки в ленте сохраняются ВСЕ независимо от пушей.
        if signal.is_hot and await self._push_allowed(signal):
            await self.db.record_push(signal.gift_name)
            async with self.db.session() as session:
                users = list((await session.execute(select(User))).scalars())
            await self.notifier.push_signal(signal, users)

        # Персональные алерты, подошедшие под триггеры.
        async with self.db.session() as session:
            matches = await self._match_alerts(session, signal)
        if matches:
            await self.notifier.push_alert_matches(signal, matches)

    def _is_vip_market_deal(self, signal: Signal) -> bool:
        """Исключение из 30-минутного кулдауна (правило владельца 13.12).

        СТРОГО все условия, иначе кулдаун обычный:
          1) НЕ аукцион — подарок на маркете по фикс-цене;
          2) флор коллекции > PUSH_VIP_MIN_FLOOR_TON (дорогая);
          3) цена НИЖЕ флора;
          4) дисконт >= PUSH_VIP_MIN_DISCOUNT_PCT («в -50%»).

        Исключение задаётся флором КОЛЛЕКЦИИ, а у снайпер-лота «ниже флора
        модели» floor_price — флор модели по площадкам (лот сам часто стоит
        выше коллекционного флора). Такой лот кулдаун не пробивает.
        """
        if signal.is_auction or is_model_floor_signal(signal):
            return False
        try:
            floor = float(signal.floor_price or 0.0)
            deal = float(signal.deal_price or 0.0)
            discount = float(signal.discount_pct or 0.0)
        except (TypeError, ValueError):
            return False
        if floor <= float(self.settings.PUSH_VIP_MIN_FLOOR_TON):
            return False
        if deal <= 0 or deal >= floor:
            return False
        return discount >= float(self.settings.PUSH_VIP_MIN_DISCOUNT_PCT)

    async def _push_allowed(self, signal: Signal) -> bool:
        """Общий фильтр HOT-пушей: тихие часы + кулдаун (+VIP-исключение).

        Сбой чтения БД = пуш нельзя (fail-closed: лучше пропустить,
        чем заспамить).
        """
        if self._in_quiet_hours():
            return False
        cooldown = float(self.settings.PUSH_GLOBAL_COOLDOWN_SEC)
        if cooldown <= 0:
            return True
        if self._is_vip_market_deal(signal):
            return True
        try:
            since = datetime.utcnow() - timedelta(seconds=cooldown)
            pushes = await self.db.push_count_since(since)
        except Exception:  # noqa: BLE001 — БД молчит = пуши молчат тоже
            logger.warning("Push cooldown check failed — skipping HOT push")
            return False
        return pushes == 0

    def _in_quiet_hours(self) -> bool:
        """Сейчас тихие часы (HOT-пуши молчат)? Окно может переходить через полночь."""
        start = int(self.settings.PUSH_QUIET_HOURS_UTC_START)
        end = int(self.settings.PUSH_QUIET_HOURS_UTC_END)
        if start == end:
            return False
        hour = datetime.utcnow().hour
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    async def _match_alerts(self, session: Any, signal: Signal) -> list[Alert]:
        """Ищет активные алерты, под которые попадает сигнал.

        Условия: подарок совпадает, цена лота <= max_price,
        дисконт сигнала >= min_discount.
        """
        stmt = (
            select(Alert)
            .where(
                active_alert_condition(self.settings.FREE_ALERTS_LIMIT),
                Alert.gift_name == signal.gift_name,
                Alert.max_price >= signal.deal_price,
                Alert.min_discount <= signal.discount_pct,
            )
            .options(selectinload(Alert.user))
        )
        return list((await session.execute(stmt)).scalars())


__all__ = [
    "Signal",
    "SniperEngine",
    "build_signal",
    "evaluate_lot",
    "is_feed_worthy",
    "is_model_floor_signal",
    "reprice_pricing",
]
