"""Интеграционные тесты движка снайпера: scan_once, дедупликация, матчинг алертов."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from sqlalchemy import select

from bot.database import get_or_create_user
from bot.models import Alert, PushLog, SnipeSignal
from bot.services.market_api import Lot, MarketAPI
from bot.services.notifier import Notifier
from bot.services.sniper_engine import SniperEngine, evaluate_lot


class RecordingMarket:
    """Рынок-двойник: отдает заданные лоты, флоры берет из пресетов."""

    def __init__(self, lots, floors):
        self._lots = lots
        self._floors = floors
        self.calls = 0

    async def get_floors(self):
        self.calls += 1
        return self._floors

    async def get_listings(self):
        return self._lots


def preset_floors() -> dict:
    return {
        name: {"floor": 16.5, "change_24h": 1.0, "liquidity": {"label": "HIGH", "value": "high"}}
        for name in ("Plush Pepe", "Genie Lamp", "Heroic Helmet")
    }


def hot_lot(url="https://getgems.io/nft/0:x1") -> Lot:
    # 16.5 -> 10.0 = -39% (Hot Liquidation)
    return Lot(gift_name="Plush Pepe", lot_number="#11", price=10.0, marketplace_url=url,
               image_url="https://nft.fragment.com/collection/plushpepe.webp")


async def make_engine(db, settings, market) -> tuple[SniperEngine, Notifier]:
    notifier = Notifier(settings)
    return SniperEngine(market=market, db=db, notifier=notifier, settings=settings), notifier


class TestScanOnce:
    async def test_signal_persisted_with_media(self, db, settings):
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, _ = await make_engine(db, settings, market)

        signals = await engine.scan_once()
        assert len(signals) == 1
        assert signals[0].is_hot is True

        async with db.session() as session:
            rows = list((await session.execute(select(SnipeSignal))).scalars())
            assert len(rows) == 1
            assert rows[0].image_url == "https://nft.fragment.com/collection/plushpepe.webp"
            assert rows[0].discount_pct == 39.4

    async def test_same_lot_not_duplicated(self, db, settings):
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, _ = await make_engine(db, settings, market)

        await engine.scan_once()
        await engine.scan_once()
        await engine.scan_once()

        async with db.session() as session:
            rows = list((await session.execute(select(SnipeSignal))).scalars())
            assert len(rows) == 1, "дедупликация по marketplace_url не сработала"

    async def test_above_floor_lot_is_not_stored(self, db, settings):
        """Лот дороже флора не попадает в снайпер-ленту и не пушится."""
        from tests.test_monetization import FakeBot

        weak = Lot(gift_name="Genie Lamp", lot_number="#12", price=23.0,
                   marketplace_url="https://getgems.io/nft/0:w")  # 16.5 флор -> лот дороже: -39.4%
        market = RecordingMarket([weak], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        fake_bot = FakeBot()
        notifier.bind(fake_bot)  # type: ignore[arg-type]

        assert await engine.scan_once() == []
        await notifier.wait_pending()
        assert fake_bot.sent == []

        async with db.session() as session:
            rows = list((await session.execute(select(SnipeSignal))).scalars())
            assert rows == [], "наценка над флором не должна попадать в ленту"

    async def test_deal_without_profit_is_not_stored(self, db, settings):
        """Дисконт есть, но после комиссий профит <= 0 — это не сделка."""
        # Floor 10, deal 9.4 -> discount 6%, net = 9.5 - 9.4 - 0.08 = 0.02... ok
        # Floor 10, deal 9.45 -> net = 9.5 - 9.45 - 0.08 = -0.03 -> отсекается
        lot = Lot(gift_name="Plush Pepe", lot_number="#13", price=9.45,
                  marketplace_url="https://getgems.io/nft/0:p")
        floors = {"Plush Pepe": {"floor": 10.0, "change_24h": 0.0,
                                 "liquidity": {"label": "MED", "value": "med"}}}
        market = RecordingMarket([lot], floors)
        engine, _ = await make_engine(db, settings, market)

        assert await engine.scan_once() == []
        async with db.session() as session:
            assert list((await session.execute(select(SnipeSignal))).scalars()) == []

    async def test_hot_signal_pushed_to_all_users(self, db, settings, monkeypatch):
        from tests.test_monetization import FakeBot

        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        # Тест не зависит от реального времени суток: тихие часы выключаем.
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        fake_bot = FakeBot()
        notifier.bind(fake_bot)  # type: ignore[arg-type]

        async with db.session() as session:
            await get_or_create_user(session, {"id": 5001})
            await get_or_create_user(session, {"id": 5002})

        await engine.scan_once()
        await notifier.wait_pending()
        delivered = [text for _, text in fake_bot.sent] + [
            caption for _, _, caption in fake_bot.photos
        ]
        assert len(delivered) == 2

    async def test_personal_alert_match_notifies_owner(self, db, settings, monkeypatch):
        from tests.test_monetization import FakeBot

        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        # Тест не зависит от реального времени суток: тихие часы выключаем.
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        fake_bot = FakeBot()
        notifier.bind(fake_bot)  # type: ignore[arg-type]

        async with db.session() as session:
            owner = await get_or_create_user(session, {"id": 6001})
            # Триггер: цена <= 12 TON и дисконт >= 20% — лот (10 TON, -39%) подходит.
            session.add(Alert(user_id=owner.id, gift_name="Plush Pepe",
                              max_price=12.0, min_discount=20.0))
            # Чужой алерт не должен сработать.
            session.add(Alert(user_id=owner.id, gift_name="Heroic Helmet",
                              max_price=5.0, min_discount=15.0))

        await engine.scan_once()
        await notifier.wait_pending()
        # Один HOT-пуш + одно совпадение персонального алерта = 2 сообщения одному юзеру.
        delivered = [text for _, text in fake_bot.sent] + [
            caption for _, _, caption in fake_bot.photos
        ]
        assert len(delivered) == 2
        assert any("алерт" in text.lower() for text in delivered)


class TestModelAwareScan:
    """Оценка по флору конкретной модели + сохранение атрибутов NFT."""

    class ModelMarket(RecordingMarket):
        def __init__(self, lots, floors, references):
            super().__init__(lots, floors)
            self._references = references

        async def reference_price(self, lot, floors):
            return self._references[lot.lot_number]

    async def test_signal_uses_model_floor_and_keeps_traits(self, db, settings):
        lot = Lot(
            gift_name="Plush Pepe",
            lot_number="#1668",
            price=17500.0,
            marketplace_url="https://getgems.io/nft/0:model",
            model="Leonardo",
            backdrop="Light Olive",
            symbol="Firebird",
        )
        market = self.ModelMarket(
            [lot],
            {"Plush Pepe": {"floor": 6470.0, "change_24h": 0.0,
                            "liquidity": {"label": "HIGH", "value": "high"}}},
            {"#1668": (25500.0, "model:Leonardo")},
        )
        engine, _ = await make_engine(db, settings, market)

        signals = await engine.scan_once()
        assert len(signals) == 1
        assert signals[0].floor_price == 25500.0
        assert signals[0].floor_basis == "model:Leonardo"
        assert signals[0].is_hot is True

        async with db.session() as session:
            row = (await session.execute(select(SnipeSignal))).scalar_one()
            assert row.model == "Leonardo"
            assert row.backdrop == "Light Olive"
            assert row.symbol == "Firebird"
            assert row.floor_basis == "model:Leonardo"
            assert row.net_profit_ton > 0


class TestEngineLoop:
    async def test_run_cancels_cleanly(self, db, settings):
        import asyncio

        market = RecordingMarket([], preset_floors())
        engine, _ = await make_engine(db, settings, market)
        task = asyncio.create_task(engine.run())
        # Ждём первый проход явно: фиксированные 50мс под нагрузкой полного
        # прогона не гарантируют, что цикл успел дойти до get_floors.
        for _ in range(200):
            if market.calls >= 1:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert market.calls >= 1


class TestEvaluateReExport:
    def test_evaluate_lot_importable_from_engine(self):
        assert evaluate_lot is not None


# ---------------------------------------------------------------------------
# Аукционы: пуш только после подтверждения, что торги идут (03.12.2026 —
# «в чате аукцион есть, в ленте нет»: B-Day Candle пушнулся и через 3 мин
# перепроверка его удалила)
# ---------------------------------------------------------------------------

class AuctionMarket(RecordingMarket):
    """Рынок-двойник с проверкой аукционов Fragment и Getgems."""

    def __init__(
        self, lots, floors, *, frag_state=None, frag_bid=None,
        tonapi_item=None, auction_state=None,
    ):
        super().__init__(lots, floors)
        self.frag_state = frag_state
        self.frag_bid = frag_bid
        self.tonapi_item = tonapi_item
        self.auction_state = auction_state

    async def fetch_fragment_item_state(self, url):
        return self.frag_state

    async def fetch_fragment_item_bid(self, url):
        return self.frag_bid

    async def fetch_tonapi_item(self, addr):
        return self.tonapi_item

    async def getgems_auction_state(self, sale_addr):
        return self.auction_state


def auction_lot(*, source="fragment", price=10.0, item_address=None) -> Lot:
    if source == "fragment":
        url = "https://fragment.com/gift/heroichelmet-7"
    else:
        url = "https://getgems.io/nft/EQauction7"
    return Lot(
        gift_name="Heroic Helmet", lot_number="#7", price=price,
        marketplace_url=url, item_address=item_address, source=source,
        is_auction=True, auction_end_ts=time.time() + 3600,
    )


async def _run_scan(db, settings, market, monkeypatch):
    engine, notifier = await make_engine(db, settings, market)
    # Тест не зависит от реального времени суток: тихие часы выключаем.
    monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
    pushed = []

    async def fake_push(signal, users):
        pushed.append(signal)

    monkeypatch.setattr(notifier, "push_signal", fake_push)
    result = await engine.scan_once()
    async with db.session() as session:
        rows = list((await session.execute(select(SnipeSignal))).scalars())
    return result, rows, pushed


async def test_closed_auction_not_stored_and_not_pushed(db, settings, monkeypatch):
    """Аукцион уже закрыт (forsale) — в ленту и в чат не попадает вообще."""
    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state="forsale",
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert result == []
    assert rows == []
    assert pushed == []


async def test_live_auction_repriced_but_not_pushed(db, settings, monkeypatch):
    """Торги идут, ставка выросла 10 -> 11: карточка по живой цене, в чат ничего не уходит.

    Правило владельца (20.12): почти любой аукцион стартует ниже флора подарка,
    поэтому аукционы в чат не пушат — они остаются карточками в ленте Mini App.
    """
    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state="auction", frag_bid=11.0,
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert len(rows) == 1
    assert rows[0].deal_price == 11.0
    assert rows[0].discount_pct == 33.3  # (16.5 - 11) / 16.5
    assert pushed == []
    assert result and result[0].deal_price == 11.0


async def test_auction_pushes_only_when_enabled(db, settings, monkeypatch):
    """PUSH_AUCTIONS_ENABLED=True возвращает прежние пуши подтверждённых аукционов."""
    settings.PUSH_AUCTIONS_ENABLED = True
    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state="auction", frag_bid=11.0,
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert rows[0].deal_price == 11.0
    assert len(pushed) == 1


async def test_auction_does_not_trigger_personal_alert(db, settings, monkeypatch):
    """Персональный алерт на аукцион в чат тоже не уходит — только карточка."""
    from tests.test_monetization import FakeBot

    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state="auction", frag_bid=11.0,
    )
    engine, notifier = await make_engine(db, settings, market)
    monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
    fake_bot = FakeBot()
    notifier.bind(fake_bot)  # type: ignore[arg-type]

    async with db.session() as session:
        owner = await get_or_create_user(session, {"id": 7001})
        session.add(Alert(user_id=owner.id, gift_name="Heroic Helmet",
                          max_price=12.0, min_discount=20.0))

    await engine.scan_once()
    await notifier.wait_pending()
    assert fake_bot.sent == [] and fake_bot.photos == []
    async with db.session() as session:
        assert len(list((await session.execute(select(SnipeSignal))).scalars())) == 1


async def test_auction_bid_above_floor_not_stored(db, settings, monkeypatch):
    """Ставка перебила эталон — это не сделка: ни карточки, ни пуша."""
    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state="auction", frag_bid=17.0,
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert result == []
    assert rows == []
    assert pushed == []


async def test_auction_unknown_state_stored_without_push(db, settings, monkeypatch):
    """Проверить не смогли (сеть/разметка): карточка в ленте, но БЕЗ пуша."""
    market = AuctionMarket(
        [auction_lot()], preset_floors(), frag_state=None,
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert len(rows) == 1  # карточку не теряем
    assert pushed == []    # но алерт по неподтверждённому лоту не шлём


async def test_closed_getgems_auction_not_stored(db, settings, monkeypatch):
    """Getgems-аукцион: контракт не принимает ставки — в ленту не попадает."""
    market = AuctionMarket(
        [auction_lot(source="getgems", item_address="EQauction7")],
        preset_floors(),
        tonapi_item={"sale": {"address": "0:auc", "price": {"value": 10_000_000_000}}},
        auction_state={"accepting_bids": False, "last_bid_ton": 10.0},
    )
    result, rows, pushed = await _run_scan(db, settings, market, monkeypatch)
    assert result == []
    assert rows == []
    assert pushed == []


class TestPushAntiSpam:
    """Анти-спам пушей: 30-мин глобальный кулдаун в push_log (переживает
    рестарты), VIP-исключение для маркет-сделок и стартовый преймер."""

    def _floor_120(self) -> dict:
        return {
            "Plush Pepe": {"floor": 120.0, "change_24h": None, "liquidity": {"label": "HIGH", "value": "high"}},
        }

    def _vip_lot(self) -> Lot:
        # 120 -> 55 = -54.2%, фикс-цена (не аукцион) — VIP-исключение.
        return Lot(gift_name="Plush Pepe", lot_number="#77", price=55.0,
                   marketplace_url="https://getgems.io/nft/0:vip")

    async def test_vip_market_deal_breaks_cooldown(self, db, settings, monkeypatch):
        """VIP (маркет, флор>100, ниже флора, -50%+) пушится несмотря на кулдаун."""
        async with db.session() as session:
            session.add(PushLog(gift_name="Ice Cream"))  # свежий пуш 1 мин назад
        market = RecordingMarket([self._vip_lot()], self._floor_120())
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert len(pushed) == 1

    async def test_hot_auction_does_not_break_cooldown(self, db, settings, monkeypatch):
        """Аукцион НЕ является VIP даже с -50%: кулдаун держит."""
        async with db.session() as session:
            session.add(PushLog(gift_name="Ice Cream"))
        lot = Lot(gift_name="Plush Pepe", lot_number="#9", price=55.0,
                  marketplace_url="https://fragment.com/gift/plushpepe-9",
                  source="fragment", is_auction=True,
                  auction_end_ts=time.time() + 3600)
        market = RecordingMarket([lot], self._floor_120())
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert pushed == []

    async def test_cheap_market_deal_not_vip(self, db, settings, monkeypatch):
        """Флор 50 TON (<100) не VIP: кулдаун держит даже при -60%."""
        async with db.session() as session:
            session.add(PushLog(gift_name="Ice Cream"))
        floors = {"Plush Pepe": {"floor": 50.0, "change_24h": None, "liquidity": {"label": "HIGH", "value": "high"}}}
        market = RecordingMarket([hot_lot()], floors)
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert pushed == []

    async def test_second_hot_within_cooldown_silent(self, db, settings, monkeypatch):
        """Обычный HOT при свежем пуше в push_log молчит (кулаун глобальный)."""
        async with db.session() as session:
            session.add(PushLog(gift_name="Ice Cream"))
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert pushed == []

    async def test_cooldown_survives_engine_restart(self, db, settings, monkeypatch):
        """Рестарт движка НЕ сбрасывает кулдаун: новый инстанс читает push_log."""
        async with db.session() as session:
            session.add(PushLog(gift_name="Ice Cream"))
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)  # новый инстанс
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert pushed == []

    async def test_quiet_hours_block_push(self, db, settings, monkeypatch):
        """В тихие часы HOT-пуш не уходит вовсе."""
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: True)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine.scan_once()
        assert pushed == []

    async def test_startup_primer_blocks_repush(self, db, settings, monkeypatch):
        """После простоя лента с HOT-сделкой: старт НЕ перепушит её пачкой."""
        async with db.session() as session:
            session.add(SnipeSignal(
                gift_name="Plush Pepe", lot_number="#1", floor_price=16.5,
                deal_price=10.0, discount_pct=39.4, net_profit_ton=5.0,
                marketplace_url="https://getgems.io/nft/0:old",
                source="getgems", is_auction=False,
                created_at=datetime.utcnow() - timedelta(minutes=2),
            ))
        market = RecordingMarket([hot_lot()], preset_floors())
        engine, notifier = await make_engine(db, settings, market)
        monkeypatch.setattr(engine, "_in_quiet_hours", lambda: False)
        pushed = []
        async def fake_push(s, users):
            pushed.append(s)
        monkeypatch.setattr(notifier, "push_signal", fake_push)
        await engine._prime_push_log()  # старт бота
        await engine.scan_once()
        assert pushed == []  # кулдаун после прейма держит
