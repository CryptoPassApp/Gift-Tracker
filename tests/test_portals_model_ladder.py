"""Снайпер Portals: лот ниже флора своей модели по площадкам.

Скрин конкурента 20.12: Snoop Cigar #36974 (Happy Face) за 20.21 при флоре
коллекции 19.48 — по коллекционному эталону он «дороже флора», а по флору
модели 27.89 это −24%. Эти тесты проверяют детектор (падение флора модели +
обход «самые дешёвые»), обязательный минимум Getgems с учётом Portals,
Fragment и недавних продаж (сосед на одной площадке — не флор: 20.12
Durov's Cap / Krueger «−40%» при соседях 999-3900 и торговле около 580),
подтверждение лота до пуша и сверку карточки с рынком.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from api.routes.gifts import _signal_to_dict, models_payload, query_feed
from bot.models import SnipeSignal
from bot.services.getgems_api import GetgemsAPI, friendly_address
from bot.services.market_api import Lot, MarketAPI, TraitPrices
from bot.services.notifier import Notifier, _floor_line
from bot.services.sniper_engine import Signal, SniperEngine, build_signal, is_model_floor_signal
from tests.conftest import make_settings

ITEM_URL = "https://t.me/portals_market_bot/market?startapp=gift_{id}"
DEAL_ID = "00000000-0000-0000-0000-000000036974"
OTHER_IDS = (
    "11111111-1111-1111-1111-111111111111",
    "22222222-2222-2222-2222-222222222222",
    "33333333-3333-3333-3333-333333333333",
)


def _iso(hours_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return moment.isoformat()


def _row(num, price, model="Happy Face", *, item_id=None, status="listed", listed_hours_ago=1.0, with_model=True):
    attrs = []
    if with_model:
        attrs.append({"type": "model", "value": model})
    attrs += [{"type": "backdrop", "value": "Seal Brown"}, {"type": "symbol", "value": "Full Moon"}]
    return {
        "id": item_id or f"00000000-0000-0000-0000-{num:012d}",
        "name": "Snoop Cigar",
        "price": str(price),
        "status": status,
        "external_collection_number": num,
        "attributes": attrs,
        "photo_url": f"https://nft.fragment.com/gift/snoopcigar-{num}.medium.jpg",
        "listed_at": _iso(listed_hours_ago) if listed_hours_ago is not None else "",
    }


def _happy_face_ladder(deal_price=20.21, second=27.89, *, deal_id=DEAL_ID, deal_hours_ago=1.0):
    """Скрин конкурента: лот и три соседа по модели (27.89 / 28.98 / 28.99)."""
    return [
        _row(36974, deal_price, item_id=deal_id, listed_hours_ago=deal_hours_ago),
        _row(1, second, item_id=OTHER_IDS[0]),
        _row(2, 28.98, item_id=OTHER_IDS[1]),
        _row(3, 28.99, item_id=OTHER_IDS[2]),
    ]


def _settings(tmp_path, **overrides) -> object:
    values = {
        "OFFER_SOURCES": "getgems,portals",
        "PORTALS_LADDER_REQUEST_INTERVAL_SEC": 1.0,
        "PORTALS_LADDER_TABLE_INTERVAL_SEC": 30.0,
        "PORTALS_LADDER_SWEEP_PER_PASS": 0,
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


async def _same_floor(gift_name, model, *, portals_ask=None, others=0):
    """Getgems и Fragment дороже Portals, эталон задают соседи на Portals.

    Подмена кросс-маркет сверки для тестов, где она не предмет проверки
    (детектор, движок, сверка). Реальную сборку эталона проверяет
    TestCrossMarketFloor на страницах Fragment без сети.
    """
    if portals_ask is None:
        return {"portals": None, "others": others, "ref": None, "by": None, "confirmed": False}
    return {
        "portals": round(float(portals_ask), 2), "others": others,
        "getgems": round(float(portals_ask) * 1.2, 2),
        "fragment": round(float(portals_ask) * 1.5, 2),
        "sale_cap": round(float(portals_ask), 2),
        "ref": round(float(portals_ask), 2), "by": "portals", "confirmed": True,
    }


def _market(settings) -> MarketAPI:
    market = MarketAPI(settings)
    market._catalog = {"Snoop Cigar": {}}
    market._portals_collections = {"snoopcigar": {"id": "col-1", "name": "Snoop Cigar"}}
    market._portals_collections_at = time.monotonic()
    market.model_floor_reference = _same_floor  # type: ignore[method-assign]
    return market


def _age_table(market: MarketAPI) -> None:
    """Два шага в тесте идут подряд — состариваем снимок до интервала обновления.

    Не дальше окна «свежей базы» (5 интервалов): просроченную базу сканер
    сравнивать не должен.
    """
    market._portals_model_table_at -= float(market.settings.PORTALS_LADDER_TABLE_INTERVAL_SEC) + 1.0


class _Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload
        self.text = ""

    def json(self) -> dict:
        return self._payload


def _install_portals(monkeypatch, handler) -> list[tuple[str, dict]]:
    """Подменяет HTTP Portals обработчиком handler(path, params) и убирает паузы."""
    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            path = url.split("/api", 1)[1]
            params = dict(params or {})
            calls.append((path, params))
            return handler(path, params)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("bot.services.market_api.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("bot.services.market_api.asyncio.sleep", no_sleep)
    return calls


def _table(floor) -> dict:
    return {"collections": {"snoopcigar": {"models": [{"name": "Happy Face", "floor_price": str(floor)}]}}}


# ---------------------------------------------------------------------------
# Детектор: лестница модели
# ---------------------------------------------------------------------------

class TestLadderLots:
    def test_lot_below_model_neighbours_is_an_undercut(self, settings):
        market = _market(settings)
        lots = market._ladder_lots(_happy_face_ladder())
        assert len(lots) == 1
        lot = lots[0]
        assert lot.price == 20.21
        assert lot.lot_number == "#36974"
        assert lot.model_ref_price == 27.89
        assert lot.model_ref_others == 3
        assert lot.source == "portals"
        assert lot.marketplace_url == ITEM_URL.format(id=DEAL_ID)

    def test_undercut_below_sniper_threshold_is_ignored(self, settings):
        market = _market(settings)
        assert market._ladder_lots(_happy_face_ladder(deal_price=25.0)) == []  # -10.4%

    def test_single_neighbour_is_not_a_market(self, settings):
        market = _market(settings)
        assert market._ladder_lots(_happy_face_ladder()[:2]) == []
        assert len(market._ladder_lots(_happy_face_ladder()[:3])) == 1  # два соседа — достаточно

    def test_tie_at_the_model_floor_is_not_a_deal(self, settings):
        market = _market(settings)
        rows = _happy_face_ladder(second=20.21)[:2]
        assert market._ladder_lots(rows) == []

    def test_only_the_cheapest_lot_and_only_listed_rows(self, settings):
        market = _market(settings)
        rows = _happy_face_ladder(second=27.89)
        rows.append(_row(9, 40.0, item_id="99999999-9999-9999-9999-999999999999"))
        rows.append(_row(10, 5.0, status="sold", item_id="88888888-8888-8888-8888-888888888888"))
        lots = market._ladder_lots(rows)
        assert [lot.price for lot in lots] == [20.21]

    def test_rows_without_model_are_skipped(self, settings):
        market = _market(settings)
        assert market._ladder_lots([_row(1, 20.0, with_model=False), _row(2, 30.0, with_model=False)]) == []


# ---------------------------------------------------------------------------
# Эталон: базис model_floor
# ---------------------------------------------------------------------------

class TestModelFloorReference:
    def _floors(self) -> dict:
        return {"Snoop Cigar": {"floor": 19.48, "market_floors": {"portals": 19.48}}}

    def _lot(self, **kwargs) -> Lot:
        values = {
            "gift_name": "Snoop Cigar", "lot_number": "#36974", "price": 20.21,
            "marketplace_url": ITEM_URL.format(id=DEAL_ID), "source": "portals", "model": "Happy Face",
        }
        values.update(kwargs)
        return Lot(**values)

    async def test_ladder_reference_is_used_for_any_collection(self, settings, monkeypatch):
        market = _market(settings)

        async def no_bids():
            return {}

        monkeypatch.setattr(market, "_mrkt_top_bids", no_bids)
        lot = self._lot(model_ref_price=27.89, model_ref_others=3)
        assert await market.reference_price(lot, self._floors()) == (27.89, "model_floor:Happy Face")

    async def test_lot_without_ladder_keeps_collection_floor_rule(self, settings, monkeypatch):
        """Прежнее правило не тронуто: без живой лестницы не-Pepe лот оценивается по коллекции."""
        market = _market(settings)

        async def no_bids():
            return {}

        monkeypatch.setattr(market, "_mrkt_top_bids", no_bids)
        reference, basis = await market.reference_price(self._lot(), self._floors())
        assert basis == "collection"
        assert reference == 19.48

    def test_signal_carries_basis_and_neighbours(self, settings):
        lot = self._lot(model_ref_price=27.89, model_ref_others=3)
        signal = build_signal(lot, 27.89, settings, floor_basis="model_floor:Happy Face")
        assert signal.model_others == 3
        assert signal.discount_pct == 27.5
        assert signal.net_profit_ton == 7.04
        assert signal.is_hot is False
        assert is_model_floor_signal(signal) is True
        assert is_model_floor_signal(build_signal(lot, 27.89, settings)) is False


# ---------------------------------------------------------------------------
# Детектор: падение флора модели между снимками таблицы
# ---------------------------------------------------------------------------

class TestFloorDropDetection:
    async def test_first_snapshot_is_only_a_baseline(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = _market(settings)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, _table(27.89)))
        assert await market.portals_ladder_step() == 0
        assert market.drain_portals_ladder_lots() == []
        assert [path for path, _ in calls] == ["/collections/filters"]
        assert market._portals_model_table == {"snoopcigar|Happy Face": 27.89}

    async def test_floor_drop_confirms_against_live_ladder(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = _market(settings)
        tables = [_table(27.89), _table(20.21)]
        calls: list[tuple[str, dict]] = []

        def handler(path, params):
            calls.append((path, params))
            if path == "/collections/filters":
                return _Resp(200, tables.pop(0))
            return _Resp(200, {"results": _happy_face_ladder()})

        _install_portals(monkeypatch, handler)
        await market.portals_ladder_step()          # снимок-база
        _age_table(market)
        assert await market.portals_ladder_step() == 1

        lots = market.drain_portals_ladder_lots()
        assert [(lot.price, lot.model_ref_price, lot.model_ref_others) for lot in lots] == [(20.21, 27.89, 3)]
        search = [params for path, params in calls if path == "/nfts/search"]
        assert search == [{
            "collection_ids": "col-1", "filter_by_models": "Happy Face",
            "sort_by": "price asc", "limit": 10,
        }]
        assert market.drain_portals_ladder_lots() == []  # очередь забирается один раз

    async def test_small_floor_move_requests_nothing(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = _market(settings)
        tables = [_table(27.89), _table(25.5)]      # -8.6%: ниже порога снайпера
        calls = _install_portals(
            monkeypatch, lambda path, params: _Resp(200, tables.pop(0) if path == "/collections/filters" else {})
        )
        await market.portals_ladder_step()
        _age_table(market)
        assert await market.portals_ladder_step() == 0
        assert [path for path, _ in calls] == ["/collections/filters"] * 2

    async def test_ladder_that_no_longer_undercuts_is_not_queued(self, tmp_path, monkeypatch):
        """Таблица отстала или сосед уже подешевел — живая лестница важнее снимка."""
        settings = _settings(tmp_path)
        market = _market(settings)
        tables = [_table(27.89), _table(20.21)]
        handler = lambda path, params: _Resp(  # noqa: E731
            200, tables.pop(0) if path == "/collections/filters" else {"results": _happy_face_ladder(second=21.5)}
        )
        _install_portals(monkeypatch, handler)
        await market.portals_ladder_step()
        _age_table(market)
        assert await market.portals_ladder_step() == 0

    async def test_stale_baseline_is_not_diffed(self, tmp_path, monkeypatch):
        """После долгого простоя «падения» — залежалые лоты, а не события."""
        settings = _settings(tmp_path)
        market = _market(settings)
        market._portals_model_table = {"snoopcigar|Happy Face": 27.89}
        market._portals_model_table_at = time.monotonic() - 3600.0
        calls = _install_portals(
            monkeypatch, lambda path, params: _Resp(200, _table(20.21) if path == "/collections/filters" else {})
        )
        assert await market.portals_ladder_step() == 0
        assert [path for path, _ in calls] == ["/collections/filters"]
        assert market._portals_model_table == {"snoopcigar|Happy Face": 20.21}

    async def test_rate_limit_pauses_scanner_and_keeps_baseline(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = _market(settings)
        tables = [_table(27.89), _table(20.21)]

        def handler(path, params):
            if path == "/collections/filters":
                return _Resp(200, tables.pop(0))
            return _Resp(429, {})

        calls = _install_portals(monkeypatch, handler)
        await market.portals_ladder_step()
        _age_table(market)
        assert await market.portals_ladder_step() == 0
        assert market._portals_in_cooldown() is True
        # Сверка оборвалась на лимите: база осталась прежней, падение не потеряно.
        assert market._portals_model_table == {"snoopcigar|Happy Face": 27.89}
        assert market.drain_portals_ladder_lots() == []
        assert await market._portals_get("/nfts/search", {}) is None
        assert len(calls) == 3  # четвёртый запрос не дошёл до сети

    async def test_disabled_source_does_nothing(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        settings.OFFER_SOURCES = "getgems"
        market = _market(settings)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {}))
        assert await market.portals_ladder_step() == 0
        assert calls == []


# ---------------------------------------------------------------------------
# Детектор: обход «самые дешёвые лоты коллекции»
# ---------------------------------------------------------------------------

class TestCheapestSweep:
    def _market(self, settings) -> MarketAPI:
        market = _market(settings)
        market._portals_model_table = {"snoopcigar|Happy Face": 20.21}
        market._portals_model_table_at = time.monotonic()
        settings.PORTALS_LADDER_TABLE_INTERVAL_SEC = 3600.0   # таблицу не трогаем
        settings.PORTALS_LADDER_SWEEP_PER_PASS = 1
        return market

    async def test_fresh_undercut_is_caught_without_a_snapshot_event(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = self._market(settings)
        rows = _happy_face_ladder()[:3]
        # Соседи выставлены неделю назад — событием является только новый лот.
        for old in rows[1:]:
            old["listed_at"] = _iso(24.0 * 7)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market.portals_ladder_step() == 1
        assert calls == [("/nfts/search", {"collection_ids": "col-1", "sort_by": "price asc", "limit": 50})]
        assert [lot.model_ref_others for lot in market.drain_portals_ladder_lots()] == [2]

    async def test_all_lots_stale_means_no_event(self, settings, monkeypatch):
        """Соседи и дешёвый лот стоят неделю: это цена модели, а не событие."""
        market = self._market(settings)
        rows = _happy_face_ladder(deal_hours_ago=24.0 * 7)
        _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market.portals_ladder_step() == 0

    async def test_stale_undercut_is_not_a_deal(self, tmp_path, monkeypatch):
        """Лот висит 10 дней — это цена модели, а не скидка (замер 20.12: Mini Oscar с августа)."""
        settings = _settings(tmp_path)
        market = self._market(settings)
        rows = _happy_face_ladder(deal_hours_ago=24.0 * 10)
        _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market.portals_ladder_step() == 0

    async def test_unknown_listing_time_is_not_fresh(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = self._market(settings)
        rows = _happy_face_ladder(deal_hours_ago=None)
        _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market.portals_ladder_step() == 0

    async def test_freshness_window_is_configurable(self, tmp_path, monkeypatch):
        settings = _settings(tmp_path)
        market = self._market(settings)
        settings.PORTALS_LADDER_SWEEP_FRESH_HOURS = 48.0
        rows = _happy_face_ladder(deal_hours_ago=30.0)
        _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market.portals_ladder_step() == 1

    async def test_sweep_cursor_follows_the_slug_when_catalog_grows(self, tmp_path, monkeypatch):
        """При старте каталог подарков догружается — обход не должен перескакивать на пройденное."""
        settings = _settings(tmp_path)
        market = _market(settings)
        market._catalog = {"Gift A": {}, "Gift B": {}}
        market._portals_collections = {
            "x": {"id": "col-x", "name": "Gift X"},
            "a": {"id": "col-a", "name": "Gift A"},
            "b": {"id": "col-b", "name": "Gift B"},
            "y": {"id": "col-y", "name": "Gift Y"},
        }
        market._portals_model_table = {"a|M": 1.0}
        market._portals_model_table_at = time.monotonic()
        settings.PORTALS_LADDER_TABLE_INTERVAL_SEC = 3600.0
        settings.PORTALS_LADDER_SWEEP_PER_PASS = 1
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": []}))

        await market.portals_ladder_step()                   # в каталоге только A и B -> обошли A
        market._catalog.update({"Gift X": {}, "Gift Y": {}})  # каталог догрузился, список вырос
        await market.portals_ladder_step()

        assert [params["collection_ids"] for _, params in calls] == ["col-a", "col-b"]

    async def test_lot_waiting_for_the_engine_is_not_counted_twice(self, settings, monkeypatch):
        market = self._market(settings)
        rows = _happy_face_ladder()[:3]
        _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": rows}))
        assert await market._portals_sweep_once() == 1
        assert await market._portals_sweep_once() == 0       # та же страница: лот уже в очереди
        assert len(market.drain_portals_ladder_lots()) == 1


# ---------------------------------------------------------------------------
# Движок: сохранение, подтверждение до пуша, чистка, сверка ленты
# ---------------------------------------------------------------------------

def _floors() -> dict:
    return {"Snoop Cigar": {"floor": 19.48, "market_floors": {"portals": 19.48}}}


def _ladder_lot(**overrides) -> Lot:
    values = {
        "gift_name": "Snoop Cigar", "lot_number": "#36974", "price": 20.21,
        "marketplace_url": ITEM_URL.format(id=DEAL_ID), "source": "portals", "model": "Happy Face",
        "model_ref_price": 27.89, "model_ref_others": 3,
        "model_ref_sources": {"portals": 27.89, "getgems": 29, "sale_cap": 29, "ref": 27.89, "confirmed": True},
    }
    values.update(overrides)
    return Lot(**values)


async def _engine(db, settings, monkeypatch, *, live_item=None):
    market = _market(settings)

    async def no_bids():
        return {}

    async def floors():
        return _floors()

    monkeypatch.setattr(market, "_mrkt_top_bids", no_bids)
    monkeypatch.setattr(market, "get_floors", floors)
    if live_item is not None:
        async def fetch_item(_item_id):
            return live_item

        monkeypatch.setattr(market, "fetch_portals_item", fetch_item)
    notifier = Notifier(settings)
    return SniperEngine(market=market, db=db, notifier=notifier, settings=settings), market


async def _rows(db) -> list[SnipeSignal]:
    async with db.session() as session:
        return list((await session.execute(select(SnipeSignal))).scalars())


class TestEngineModelFloor:
    async def test_lot_is_stored_with_model_floor_basis(self, db, settings, monkeypatch):
        engine, market = await _engine(
            db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"}
        )
        monkeypatch.setattr(
            market, "get_listings",
            lambda: _async([_ladder_lot()]),
        )
        signals = await engine.scan_once()
        assert len(signals) == 1
        assert signals[0].floor_basis == "model_floor:Happy Face"
        assert signals[0].floor_price == 27.89

        rows = await _rows(db)
        assert len(rows) == 1
        assert rows[0].deal_price == 20.21
        assert rows[0].floor_price == 27.89
        assert rows[0].model_others == 3
        assert rows[0].is_auction is False
        assert rows[0].source == "portals"

    @pytest.mark.parametrize("sources", [None, {"portals": 27.89, "fragment": 30, "confirmed": True},
                                         {"getgems": 21, "confirmed": True}])
    async def test_unconfirmed_queued_lot_never_reaches_feed_or_push(self, db, settings, monkeypatch, sources):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "18"})
        lot = _ladder_lot(price=18, model_ref_sources=sources)
        monkeypatch.setattr(market, "get_listings", AsyncMock(return_value=[lot]))
        assert await engine.scan_once() == []
        assert await _rows(db) == []
        assert await db.push_count_since(datetime.utcnow() - timedelta(hours=1)) == 0

    async def test_lot_bought_before_dispatch_is_not_stored(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "sold"})
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))
        assert await engine.scan_once() == []
        assert await _rows(db) == []

    async def test_price_change_is_rechecked_before_push(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "25.5"})
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))
        # Продавец поднял цену до -8.5% — сделка умерла, карточки нет.
        assert await engine.scan_once() == []
        assert await _rows(db) == []

    async def test_live_price_updates_the_card(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "19.0"})
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))
        signals = await engine.scan_once()
        assert signals[0].deal_price == 19.0
        assert (await _rows(db))[0].deal_price == 19.0

    async def _hot_dispatch(self, db, settings, monkeypatch, *, push_enabled: bool) -> int:
        settings.PORTALS_LADDER_PUSH = push_enabled
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "19.0"})
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))

        async def always_allowed(_signal):
            return True

        monkeypatch.setattr(engine, "_push_allowed", always_allowed)   # независимо от тихих часов
        signals = await engine.scan_once()
        assert signals[0].is_hot is True                               # 27.89 -> 19.0 = -31.9%
        return await db.push_count_since(datetime.utcnow() - timedelta(hours=1))

    async def test_hot_lot_is_pushed_under_common_rules(self, db, settings, monkeypatch):
        assert await self._hot_dispatch(db, settings, monkeypatch, push_enabled=True) == 1
        assert len(await _rows(db)) == 1

    async def test_push_switch_silences_the_class_but_keeps_the_feed(self, db, settings, monkeypatch):
        assert await self._hot_dispatch(db, settings, monkeypatch, push_enabled=False) == 0
        assert len(await _rows(db)) == 1

    async def test_still_valid_after_restart(self, db, settings, monkeypatch):
        """Чистка фейковых модельных сигналов не трогает живой базис model_floor."""
        engine, market = await _engine(
            db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"}
        )
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))
        await engine.scan_once()
        async with db.session() as session:
            # старый фейк: датасетный флор модели у не-Pepe коллекции
            session.add(SnipeSignal(
                gift_name="Ion Gem", lot_number="#7", floor_price=100.0, deal_price=50.0,
                discount_pct=50.0, net_profit_ton=45.0, marketplace_url="https://getgems.io/nft/0:x",
                floor_basis="model:Jamaica",
            ))
        await db.init()                 # повторная миграция = чистка фейков
        rows = await _rows(db)
        assert [(row.gift_name, row.floor_basis) for row in rows] == [("Snoop Cigar", "model_floor:Happy Face")]

    def test_model_floor_lot_never_bypasses_push_cooldown(self, settings):
        from bot.services.sniper_engine import reprice_pricing

        market = _market(settings)
        engine = SniperEngine(market=market, db=None, notifier=Notifier(settings), settings=settings)
        discount, profit = reprice_pricing(150.0, 70.0, source="portals", floor_basis="model_floor:X", settings=settings)
        signal = Signal(
            gift_name="Mighty Arm", lot_number="#1", floor_price=150.0, deal_price=70.0,
            discount_pct=discount, net_profit_ton=profit, marketplace_url="x", image_url=None,
            item_address=None, source="portals", is_hot=True, created_at=datetime.utcnow(),
            floor_basis="model_floor:Pizza Pump",
        )
        assert engine._is_vip_market_deal(signal) is False
        signal.floor_basis = "collection"
        assert engine._is_vip_market_deal(signal) is True


async def _async(value):
    return value


class TestGetgemsFixedSales:
    # Индекс продолжал отдавать sale за 3.09 даже после завершения контракта.
    NFT = "0:7a1f6b28c971af5e795d59587979b6420dd9504cbf20ff5ab66ba28ec69f4ea6"
    SALE = "0:d53a2b4389986eae80dc59ce002ed3c999367269be24f8dbb4925ca79d9ad915"

    def item(self):
        return {
            "address": self.NFT, "metadata": {"name": "Lol Pop #230156"},
            "sale": {"address": self.SALE, "market": {"name": "Getgems Sales"},
                     "price": {"value": "3090000000", "currency_type": "native"}},
        }

    def contract(self, **fields):
        return {"success": True, "decoded": {
            "is_complete": False, "full_price": "3090000000", "sold_at": 0,
            "nft_address": self.NFT, **fields,
        }}

    def responses(self, monkeypatch, market, *responses):
        monkeypatch.setattr(market, "_tonapi_wait", AsyncMock(return_value=True))
        get = AsyncMock(side_effect=[httpx.Response(200, json=r) if isinstance(r, dict) else r
                                     for r in responses])
        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        return get

    @pytest.mark.parametrize("fields,expected", [
        ({}, 3.09), ({"is_complete": True, "sold_at": 1788180149}, 0),
        ({"is_complete": True}, 0), ({"is_complete": "false"}, None),
        ({"full_price": "NaN"}, None), ({"nft_address": "0:" + "1" * 64}, None),
        ({"is_complete": None}, None), ({"sold_at": 123}, None),
    ])
    async def test_contract(self, settings, monkeypatch, fields, expected):
        market = _market(settings)
        get = self.responses(monkeypatch, market, self.contract(**fields))
        assert await market.getgems_fixed_price(self.SALE, friendly_address(self.NFT)) == expected
        assert get.await_args.args[0].endswith(f"/{self.SALE}/methods/get_fix_price_data_v4")

    async def test_legacy_contract(self, settings, monkeypatch):
        market = _market(settings)
        get = self.responses(monkeypatch, market, {"success": False, "exit_code": 11}, self.contract())
        assert await market.getgems_fixed_price(self.SALE, self.NFT) == 3.09
        assert get.await_args.args[0].endswith("/methods/get_sale_data")

    async def test_scan_ignores_closed_or_unknown_before_claim(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch)
        engine._last_feed_verify = time.monotonic()
        lots = market._parse_tonapi_items([self.item()], "Lol Pop", {})
        assert lots[0].getgems_sale_address == self.SALE
        monkeypatch.setattr(market, "get_floors", AsyncMock(return_value={"Lol Pop": {"floor": 7.4}}))
        monkeypatch.setattr(market, "get_listings", AsyncMock(return_value=lots))
        monkeypatch.setattr(market, "reference_price", AsyncMock(return_value=(7.4, "collection")))
        dispatch = AsyncMock()
        monkeypatch.setattr(engine, "_persist_and_dispatch", dispatch)
        self.responses(monkeypatch, market, self.contract(is_complete=True, sold_at=1788180149),
                       httpx.Response(429), httpx.ReadTimeout("timeout"),
                       self.contract(full_price="7000000000"), self.contract())
        for _ in range(4):
            assert await engine.scan_once() == []
            dispatch.assert_not_awaited()
            assert lots[0].marketplace_url not in engine._seen
        await engine.scan_once()
        dispatch.assert_awaited_once()

    async def test_lol_pop_stale_index_removed_only_on_confirmation(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch)
        addr = friendly_address(self.NFT)
        async with db.session() as session:
            session.add(SnipeSignal(
                gift_name="Lol Pop", lot_number="#230156", floor_price=7.4, deal_price=3.09,
                discount_pct=58.2, net_profit_ton=3.86, marketplace_url=f"https://getgems.io/nft/{addr}",
                source="getgems", model="Spectrum", floor_basis="collection", is_auction=False,
            ))
        monkeypatch.setattr(market, "fetch_tonapi_item", AsyncMock(return_value=self.item()))
        monkeypatch.setattr(market, "is_auction_sale", AsyncMock(return_value=False))
        self.responses(monkeypatch, market, httpx.Response(503), self.contract(full_price="2900000000"),
                       self.contract(is_complete=True, sold_at=1788180149))
        assert await engine.verify_feed() == 0
        assert (await _rows(db))[0].deal_price == 3.09
        assert await engine.verify_feed() == 0
        assert (await _rows(db))[0].deal_price == 2.9
        assert await engine.verify_feed() == 1
        assert await _rows(db) == []


class TestFeedVerification:
    async def _insert(self, db, *, deal=20.21, floor=27.89) -> None:
        async with db.session() as session:
            session.add(SnipeSignal(
                gift_name="Snoop Cigar", lot_number="#36974", floor_price=floor, deal_price=deal,
                discount_pct=27.5, net_profit_ton=7.04,
                marketplace_url=ITEM_URL.format(id=DEAL_ID), source="portals", model="Happy Face",
                floor_basis="model_floor:Happy Face", model_others=3, is_auction=False,
            ))

    async def _verify(self, db, settings, monkeypatch, ladder):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"})

        async def fetch_ladder(gift, model):
            assert (gift, model) == ("Snoop Cigar", "Happy Face")
            return ladder

        monkeypatch.setattr(market, "fetch_portals_model_ladder", fetch_ladder)
        await self._insert(db)
        removed = await engine.verify_feed()
        return removed, await _rows(db)

    async def test_live_undercut_is_kept(self, db, settings, monkeypatch):
        removed, rows = await self._verify(
            db, settings, monkeypatch,
            [(20.21, DEAL_ID), (27.89, OTHER_IDS[0]), (28.98, OTHER_IDS[1])],
        )
        assert removed == 0 and len(rows) == 1
        assert (rows[0].floor_price, rows[0].deal_price) == (27.89, 20.21)

    async def test_card_is_kept_when_ladder_is_unavailable(self, db, settings, monkeypatch):
        removed, rows = await self._verify(db, settings, monkeypatch, None)
        assert removed == 0 and len(rows) == 1

    async def test_cheaper_neighbour_removes_the_card(self, db, settings, monkeypatch):
        removed, rows = await self._verify(
            db, settings, monkeypatch,
            [(20.21, DEAL_ID), (21.5, OTHER_IDS[0]), (22.0, OTHER_IDS[1])],   # уже -6%
        )
        assert removed == 1 and rows == []

    async def test_lot_gone_from_ladder_removes_the_card(self, db, settings, monkeypatch):
        removed, rows = await self._verify(db, settings, monkeypatch, [(18.0, OTHER_IDS[0]), (19.0, OTHER_IDS[1])])
        assert removed == 1 and rows == []

    async def test_new_reference_reprices_the_card(self, db, settings, monkeypatch):
        removed, rows = await self._verify(
            db, settings, monkeypatch,
            [(20.21, DEAL_ID), (25.0, OTHER_IDS[0]), (26.0, OTHER_IDS[1])],
        )
        assert removed == 0 and len(rows) == 1
        assert rows[0].floor_price == 25.0
        assert rows[0].discount_pct == 19.2
        assert rows[0].net_profit_ton == 4.21

    async def test_no_neighbours_left_removes_the_card(self, db, settings, monkeypatch):
        removed, rows = await self._verify(db, settings, monkeypatch, [(20.21, DEAL_ID)])
        assert removed == 1 and rows == []


# ---------------------------------------------------------------------------
# Отдача наружу: пуш, API, карточка
# ---------------------------------------------------------------------------

class TestPresentation:
    def _signal(self) -> Signal:
        return Signal(
            gift_name="Snoop Cigar", lot_number="#36974", floor_price=27.89, deal_price=20.21,
            discount_pct=27.5, net_profit_ton=7.04, marketplace_url=ITEM_URL.format(id=DEAL_ID),
            image_url=None, item_address=None, source="portals", is_hot=False,
            created_at=datetime.utcnow(), model="Happy Face",
            backdrop="Seal Brown", symbol="Full Moon",
            floor_basis="model_floor:Happy Face", model_others=3,
        )

    def test_push_names_the_model_floor_and_neighbours(self):
        assert _floor_line(self._signal()) == (
            "📉 Флор модели Happy Face · других лотов: 3: <b>27.89 TON</b>"
        )

    def test_api_returns_neighbour_count(self):
        signal = self._signal()
        row = SnipeSignal(
            gift_name=signal.gift_name, lot_number=signal.lot_number, floor_price=signal.floor_price,
            deal_price=signal.deal_price, discount_pct=signal.discount_pct,
            net_profit_ton=signal.net_profit_ton, marketplace_url=signal.marketplace_url,
            source="portals", model="Happy Face", floor_basis=signal.floor_basis,
            model_others=signal.model_others, created_at=datetime.utcnow(),
        )
        payload = _signal_to_dict(row)
        assert payload["model_others"] == 3
        assert payload["floor_basis"] == "model_floor:Happy Face"
        assert payload["is_auction"] is False

    def test_push_names_the_anchors_of_the_floor(self):
        signal = self._signal()
        signal.floor_price = 700.0
        signal.floor_sources = {
            "portals": 999.0, "others": 3, "fragment": 700.0,
            "ref": 700.0, "by": "fragment", "confirmed": True,
        }
        assert _floor_line(signal) == (
            "📉 Флор модели Happy Face · по площадкам: <b>700 TON</b>\n"
            "Portals 999 · Fragment 700"
        )

    def test_push_says_when_the_floor_rests_on_sales(self):
        signal = self._signal()
        signal.floor_price = 24.2
        signal.floor_sources = {
            "portals": 27.89, "others": 3, "fragment": 30.0, "sale": 22.0,
            "ref": 24.2, "by": "sale", "confirmed": True,
        }
        assert _floor_line(signal) == (
            "📉 Флор модели Happy Face · по продажам: <b>24.2 TON</b>\n"
            "Portals 27.89 · Fragment 30 · ср. продажа 22"
        )

    def test_push_includes_getgems_and_latest_sales_without_average(self):
        signal = self._signal()
        signal.floor_sources = {
            "getgems": 27.89,
            "recent_sales": [{"date": "2026-12-19", "price": 24.4}, {"date": "2026-12-18", "price": 26}],
        }
        line = _floor_line(signal)
        assert "Getgems 27.89" in line
        assert "Последние продажи Fragment, TON: 24.4 (19.12) · 26 (18.12)" in line
        assert "ср. продажа" not in line

    def test_api_returns_floor_sources(self):
        row = SnipeSignal(
            gift_name="Snoop Cigar", lot_number="#36974", floor_price=27.89, deal_price=20.21,
            discount_pct=27.5, net_profit_ton=7.04, marketplace_url=ITEM_URL.format(id=DEAL_ID),
            source="portals", model="Happy Face", floor_basis="model_floor:Happy Face",
            model_others=3, created_at=datetime.utcnow(),
            floor_sources='{"portals": 27.89, "fragment": 30, "by": "portals"}',
        )
        assert _signal_to_dict(row)["floor_sources"] == {"portals": 27.89, "fragment": 30, "by": "portals"}
        row.floor_sources = "{not json"
        assert _signal_to_dict(row)["floor_sources"] is None
        row.floor_sources = None
        assert _signal_to_dict(row)["floor_sources"] is None


# ---------------------------------------------------------------------------
# Флор модели по площадкам: Getgems, Portals, Fragment и продажи
# ---------------------------------------------------------------------------

def _attributes(price="24.9708"):
    return {"success": True, "response": {"attributes": [
        {"traitType": "Backdrop", "values": [{"value": "Popcorn", "minPrice": "1"}]},
        {"traitType": "Model", "values": [
            {"value": "Popcorn", "minPrice": price, "minPriceNano": "24970800000", "count": 49},
            {"value": "Popcorn Deluxe", "minPrice": "5"},
        ]},
    ]}}


class TestGetgemsModelFloor:
    async def test_ton_proof_and_versioned_read_api(self, settings, monkeypatch):
        # Контрольная подпись тестового TON Proof v2 рассчитана независимо
        # через cryptography Ed25519. Все запросы остаются в MockTransport.
        monkeypatch.setattr(time, "time", lambda: 1700000000)
        settings.GETGEMS_AUTH_SEED = bytes(range(32)).hex()
        settings.GETGEMS_AUTH_PUBLIC_KEY = "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8"
        settings.GETGEMS_AUTH_ADDRESS = "0:" + "ab" * 32
        settings.GETGEMS_AUTH_STATE_INIT = "dGVzdA=="
        settings.GETGEMS_API_BASE = "https://api.getgems.io/public-api/v1/"
        address = "0:" + "cd" * 32
        collection = friendly_address(address)
        calls = []

        def respond(request):
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                body = json.loads(request.content)
                assert body["address"] == settings.GETGEMS_AUTH_ADDRESS
                assert body["publicKey"] == settings.GETGEMS_AUTH_PUBLIC_KEY
                assert body["walletStateInit"] == settings.GETGEMS_AUTH_STATE_INIT
                assert body["payload"] == "getgems-llm" and body["chain"] == "-239"
                assert body["domainValue"] == "getgems.io" and body["domainLengthBytes"] == 10
                assert body["authApplication"] == settings.GETGEMS_AUTH_APP
                assert body["timestamp"] == 1700000000
                assert body["signature"] == (
                    "aysQanLaC3rSbnlFcxLMe2mRxVgbds3Y9z6YfKkokyetDPQ8"
                    "ptdEFCXYAIN4AxvLYctOp1LlzswG0RInEIinAQ=="
                )
                return httpx.Response(200, json={"token": "test-token"})
            assert request.headers["Authorization"] == "test-token"
            return httpx.Response(200, json=_attributes())

        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
        api = GetgemsAPI(settings)
        floor = await api.model_floor("Ionic Dryer", "Popcorn", address=address)
        assert floor == {"floor": 24.9708, "count": 49, "source": "getgems", "collection": collection}
        assert await api.model_floor("Ionic Dryer", "Pop", address=address) is None
        assert (await api.model_floor("Ionic Dryer", "Popcorn Deluxe", address=address))["floor"] == 5
        assert calls == [
            ("POST", "/public-api/auth/ton-proof"),
            ("GET", f"/public-api/v1/collection/attributes/{collection}"),
        ]

    async def test_unauthorized_read_refreshes_token_once(self, settings, monkeypatch):
        for name in ("SEED", "PUBLIC_KEY", "STATE_INIT", "ADDRESS"):
            setattr(settings, "GETGEMS_AUTH_" + name, "test")
        api = GetgemsAPI(settings)
        api.token = AsyncMock(side_effect=["expired", "fresh"])
        api._wait_slot = AsyncMock(return_value=True)
        auth_headers = []

        def respond(request):
            auth_headers.append(request.headers["Authorization"])
            if len(auth_headers) == 1:
                return httpx.Response(401)
            return httpx.Response(200, json=_attributes())

        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
        result = await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest")
        assert result["floor"] == 24.9708
        assert auth_headers == ["expired", "fresh"]
        api.token.assert_awaited_with(force=True)

    async def test_no_credentials_no_requests(self, settings, monkeypatch):
        settings.GETGEMS_AUTH_SEED = ""
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected network request"))
        api = GetgemsAPI(settings)
        assert not api.configured
        assert await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest") is None

    @pytest.mark.parametrize("price", [None, "bad", "0", -1, True, "NaN", "Infinity"])
    async def test_no_other_trait_or_nano_fallback(self, settings, price):
        api = GetgemsAPI(settings)
        api._get = AsyncMock(return_value=_attributes(price))
        assert await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest") is None

    async def test_expired_floor_is_not_reused_on_error(self, settings):
        api = GetgemsAPI(settings)
        api._get = AsyncMock(side_effect=[_attributes(), None])
        assert await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest")
        api._model_floors_at["EQtest"] -= settings.GETGEMS_MODEL_FLOORS_TTL_SEC + 1
        assert await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest") is None
        assert await api.model_floor("Ionic Dryer", "Popcorn", address="EQtest") is None
        assert api._get.await_count == 2


def _sold(price, hours_ago):
    """Продажа модели на Fragment: (номер, TON, дата, статус)."""
    return (1, float(price), _iso(hours_ago), "sold")


def _stub_fragment_pages(monkeypatch, market, *, asks, sold_rows=None):
    """Страницы модели Fragment без сети; asks/sold_rows = None имитируют сбой страницы."""
    calls: list[tuple[str, bool]] = []

    async def fake_page(slug, model, *, sold: bool):
        calls.append((model, sold))
        rows = sold_rows if sold else asks
        return None if rows is None else list(rows)

    monkeypatch.setattr(market, "model_sales", AsyncMock(return_value=[]))
    monkeypatch.setattr(market, "_fetch_fragment_model_page", fake_page)
    return calls


class TestCrossMarketFloor:
    """Эталон модели — минимум асков по площадкам, не выше недавних продаж."""

    def _market(self, settings) -> MarketAPI:
        market = MarketAPI(settings)
        market._catalog = {
            "Snoop Cigar": {"fragment_slug": "snoopcigar"},
            "Durov's Cap": {"fragment_slug": "durovscap"},
        }
        market._getgems_api.model_floor = AsyncMock(return_value={"floor": 1000.0})
        market._portals_collections = {"snoopcigar": {"id": "col-1", "name": "Snoop Cigar"}}
        market._portals_collections_at = time.monotonic()
        return market

    async def test_diamond_ring_silver_lake_27938(self, settings, monkeypatch):
        """Следующий лот Portals и Getgems совпали на 68, сделки шли по 54–55."""
        gift, model = "Diamond Ring", "Silver Lake"
        settings.MARKET_SOURCE = "giftdataset"
        market = MarketAPI(settings)
        market._catalog = {gift: {"fragment_slug": "diamondring", "address": "EQring"}}
        market._store_portals_quotes("diamondring", {"models": [{"name": model, "floor_price": "56.03"}]})
        market.get_floors = AsyncMock(return_value={})
        market.dataset_model_images = AsyncMock(return_value={})
        market._getgems_api.model_prices = AsyncMock(return_value={model: 68})
        market._getgems_api.model_floor = AsyncMock(return_value={"floor": 68})
        quote, = (await models_payload(market, gift))["models"]
        assert quote["floor"] == 56.03 and quote["asks"] == {"portals": 56.03, "getgems": 68}

        lookup = market.model_sales
        _stub_fragment_pages(monkeypatch, market, asks=[(42, 125, "", "sale")])
        monkeypatch.setattr(market, "model_sales", lookup)
        keys = {"collection": gift, "model": model}
        sale = {**keys, "number": 27938, "price_ton": 55, "marketplace": "MRKT", "sold_at": _iso(1)}
        history = {**keys, "sales": [
            {**sale, "model": "Other", "price_ton": 90},
            {**sale, "collection": "Other", "price_ton": 80},
            {**sale, "number": 10250, "price_ton": 54.91, "marketplace": "Portals", "sold_at": _iso(25)},
            sale, sale, {**sale, "price_ton": 54.35, "marketplace": "Portals", "sold_at": _iso(22)},
            {**sale, "sold_at": _iso(-2)}, {**sale, "sold_at": _iso(4), "price_ton": None},
        ]}
        assert not market._parse_model_sales(history, "Other", model)
        assert not market._parse_model_sales(history, gift, "Other")
        post = AsyncMock(return_value=httpx.Response(200, json={"result": {"structuredContent": history}}))
        monkeypatch.setattr(httpx.AsyncClient, "post", post)

        rows = [{**_row(num, price, model), "name": gift}
                for num, price in [(27938, 56.03), (30875, 68), (3, 71.99), (4, 78)]]
        candidate, = market._ladder_lots(rows)
        assert candidate.model_ref_price == 68
        ref = await market.model_floor_reference(gift, model, portals_ask=68)
        assert [row["price"] for row in ref["recent_sales"]] == [55, 54.35, 54.91]
        assert ref["confirmed"] and ref["ref"] == ref["sale_cap"] == 54.75
        assert await market._ladder_deals(rows) == []
        rows[0]["price"] = "40"
        deal, = await market._ladder_deals(rows)
        assert deal.model_ref_price == 54.75
        line = _floor_line(build_signal(deal, 54.75, settings, floor_basis="model_floor:Silver Lake"))
        assert "Оценка перепродажи" in line and "MRKT 55" in line and "Portals 54.35" in line
        assert "продажи Fragment" not in line
        post.assert_awaited_once()
        assert post.await_args.kwargs["json"]["params"] == {
            "name": "recent_sales", "arguments": {**keys, "limit": 10},
        }

    def test_sale_cap_rejects_outlier_and_stale_history(self, settings):
        market = MarketAPI(settings)
        rows = [{"price": p, "date": _iso(i)[:10]} for i, p in enumerate((500, 55, 54), 1)]
        assert market._sale_limit(rows)["sale_cap"] == 55
        rows[2]["date"] = _iso(24 * 20)[:10]
        assert market._sale_limit(rows) == {}

    async def test_ionic_dryer_popcorn_3804(self, settings, monkeypatch):
        market = MarketAPI(settings)
        market._catalog = {"Ionic Dryer": {"fragment_slug": "ionicdryer", "address": "EQdryer"}}
        get = AsyncMock(return_value=_attributes())
        monkeypatch.setattr(market._getgems_api, "_get", get)
        _stub_fragment_pages(monkeypatch, market, asks=[(10294, 35.0, "", "sale")], sold_rows=[])
        rows = [
            {**_row(num, price, "Popcorn"), "name": "Ionic Dryer"}
            for num, price in [(3804, 24.68), (1, 46.9), (2, 48.0), (3, 50.0)]
        ]
        candidate, = market._ladder_lots(rows)
        assert candidate.lot_number == "#3804" and candidate.model_ref_price == 46.9
        ref = await market.model_floor_reference("Ionic Dryer", "Popcorn", portals_ask=46.9, others=3)
        assert ref["by"] == "getgems" and ref["ref"] == ref["getgems"] == 24.97
        assert ref["fragment"] == 35.0 and "recent_sales" not in ref
        signal = build_signal(candidate, ref["ref"], settings, floor_basis="model_floor:Popcorn")
        assert signal.discount_pct == 1.2
        assert await market._ladder_deals(rows) == []
        get.assert_awaited_once_with("/collection/attributes/EQdryer")

    @pytest.mark.parametrize("anchor", [None, 8.2, 9.0])
    async def test_lunar_snake_rorschach_193914(self, settings, monkeypatch, anchor):
        market = self._market(settings)
        market._catalog["Lunar Snake"] = {"fragment_slug": "lunarsnake"}
        market._getgems_api.model_floor.return_value = {"floor": anchor} if anchor else None
        _stub_fragment_pages(monkeypatch, market, asks=[(109568, 15.0, "", "sale")], sold_rows=[_sold(8.0, 96)])
        rows = [
            {**_row(num, price, "Rorschach"), "name": "Lunar Snake"}
            for num, price in [(193914, 8.20), (124125, 12.45), (95533, 12.49), (93992, 15.0)]
        ]
        lot, = market._ladder_lots(rows)
        assert lot.lot_number == "#193914" and lot.model_ref_price == 12.45
        assert await market._ladder_deals(rows) == []
        if anchor == 9.0:
            ref = await market.model_floor_reference("Lunar Snake", "Rorschach", portals_ask=12.45)
            assert build_signal(lot, ref["ref"], settings).discount_pct == 8.9

    async def test_floor_is_the_cheapest_of_the_markets(self, settings, monkeypatch):
        """Durov's Cap / Krueger 20.12: на Portals 999-3900 (хотелки), на Fragment 700."""
        market = self._market(settings)
        _stub_fragment_pages(monkeypatch, market, asks=[(1, 700.0, "", "sale")])
        ref = await market.model_floor_reference("Durov's Cap", "Krueger", portals_ask=999.0, others=3)
        assert ref == {
            "portals": 999.0, "others": 3, "getgems": 1000.0, "fragment": 700.0,
            "ref": 700.0, "by": "fragment", "confirmed": False,
        }

    async def test_lot_above_the_other_market_is_no_deal(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(monkeypatch, market, asks=[(1, 21.0, "", "sale")])
        # 20.21 против соседей 27.89 — -28%, против Fragment 21 — всего -3.8%.
        assert await market._ladder_deals(_happy_face_ladder()) == []

    async def test_deal_keeps_portals_floor_when_fragment_is_pricier(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(monkeypatch, market, asks=[(1, 30.0, "", "sale")],
                             sold_rows=[_sold(30, h) for h in (1, 2, 3)])
        deals = await market._ladder_deals(_happy_face_ladder())
        assert [(lot.price, lot.model_ref_price) for lot in deals] == [(20.21, 27.89)]
        assert deals[0].model_ref_sources["fragment"] == 30.0
        assert deals[0].model_ref_sources["by"] == "portals"

    async def test_recent_sales_cap_the_floor(self, settings, monkeypatch):
        """Соседи стоят 27.89, но модель продаётся по 22: лот за 18 — это -18%, а не -35%."""
        market = self._market(settings)
        _stub_fragment_pages(
            monkeypatch, market, asks=[(1, 30.0, "", "sale")],
            sold_rows=[_sold(22.0, hours) for hours in (5, 30, 50)],
        )
        deals = await market._ladder_deals(_happy_face_ladder(deal_price=18.0))
        assert [lot.model_ref_price for lot in deals] == [22.0]
        assert deals[0].model_ref_sources["by"] == "sale"
        assert deals[0].model_ref_sources["sale"] == 22.0

    async def test_sale_capped_floor_can_kill_the_deal(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(
            monkeypatch, market, asks=[(1, 30.0, "", "sale")],
            sold_rows=[_sold(21.0, hours) for hours in (5, 30, 50)],
        )
        # 20.21 против 21 — ниже порога.
        assert await market._ladder_deals(_happy_face_ladder()) == []

    async def test_few_or_old_sales_are_not_an_anchor(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(
            monkeypatch, market, asks=[(1, 30.0, "", "sale")],
            sold_rows=[_sold(10.0, 5), _sold(10.0, 30)],               # две продажи — мало
        )
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert ref["ref"] == 27.89 and "sale" not in ref
        _stub_fragment_pages(
            monkeypatch, market, asks=[(1, 30.0, "", "sale")],
            sold_rows=[_sold(10.0, hours) for hours in (20 * 24, 21 * 24, 22 * 24)],  # вне окна 14 дней
        )
        market._fragment_model_anchors.clear()
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert ref["ref"] == 27.89 and "sale" not in ref

    async def test_getgems_is_required_even_with_fragment_sales(self, settings, monkeypatch):
        market = self._market(settings)
        market._getgems_api.model_floor.return_value = None
        calls = _stub_fragment_pages(
            monkeypatch, market, asks=[(1, 35.0, "", "sale")],
            sold_rows=[_sold(30.0, hours) for hours in (1, 2, 3)],
        )
        assert await market._ladder_deals(_happy_face_ladder()) == []
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert ref is None and calls == []

    async def test_sales_survive_failure_of_the_ask_page(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(
            monkeypatch, market, asks=None, sold_rows=[_sold(30.0, hours) for hours in (5, 30, 50)]
        )
        deals = await market._ladder_deals(_happy_face_ladder())
        assert [(lot.price, lot.model_ref_price) for lot in deals] == [(20.21, 27.89)]
        assert deals[0].model_ref_sources["sale"] == 30.0

    async def test_getgems_without_recent_sales_does_not_confirm_discount(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(monkeypatch, market, asks=None)
        assert await market._ladder_deals(_happy_face_ladder()) == []
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert not ref["confirmed"] and ref["ref"] == 27.89 and "fragment" not in ref
        assert market._fragment_model_anchors[("Snoop Cigar", "Happy Face")]["failed"] is True

    async def test_anchors_are_cached_per_model(self, settings, monkeypatch):
        market = self._market(settings)
        calls = _stub_fragment_pages(monkeypatch, market, asks=[(1, 30.0, "", "sale")])
        await market._ladder_deals(_happy_face_ladder())
        await market._ladder_deals(_happy_face_ladder(deal_id=OTHER_IDS[0], deal_hours_ago=2.0))
        assert calls == [("Happy Face", False), ("Happy Face", True)]

    async def test_fragment_outlier_is_omitted_from_anchors(self, settings, monkeypatch):
        market = self._market(settings)
        _stub_fragment_pages(monkeypatch, market, asks=[(1, 900.0, "", "sale")])
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert not ref["confirmed"] and "fragment" not in ref
        # В пределах 3x (30 против 27.89) тот же аск — нормальное подтверждение.
        _stub_fragment_pages(monkeypatch, market, asks=[(1, 30.0, "", "sale")])
        market._fragment_model_anchors.clear()
        ref = await market.model_floor_reference("Snoop Cigar", "Happy Face", portals_ask=27.89)
        assert not ref["confirmed"] and ref["fragment"] == 30.0

    async def test_ladder_fetch_works_without_mocks(self, settings, monkeypatch):
        """Регрессия: лишний await перед синхронным поиском коллекции ронял
        сверку карточек model_floor (движок глотал ошибку — карточки не
        перепроверялись никогда)."""
        market = self._market(settings)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {"results": _happy_face_ladder()}))
        ladder = await market.fetch_portals_model_ladder("Snoop Cigar", "Happy Face")
        assert [price for price, _ in ladder] == [20.21, 27.89, 28.98, 28.99]
        assert [path for path, _ in calls] == ["/nfts/search"]


class _Page:
    def __init__(self, status: int, text: str):
        self.status_code = status
        self.text = text


def _install_fragment(monkeypatch, pages: dict[str | None, str]) -> list[tuple[str, dict]]:
    """Клиент Fragment без сети: страница выбирается по параметру filter."""

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            params = dict(params or {})
            seen.append((url, params))
            status, html = pages.get(params.get("filter"), (200, ""))
            return _Page(status, html)

    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr("bot.services.market_api.httpx.AsyncClient", FakeClient)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("bot.services.market_api.asyncio.sleep", no_sleep)
    return seen


_SALE_PAGE = (
    '<a href="/gift/snoopcigar-3804?sort=price_asc&filter=sale&attr%5BModel%5D=%5B%22Happy%20Face%22%5D" '
    'class="tm-grid-item"> <div class="tm-grid-item-thumb"> <img src="x" class="tm-grid-thumb"/> </div>'
    ' <div class="tm-grid-item-content">'
    ' <div class="tm-grid-item-desc wide-only"><div class="tm-timer-wrap js-timer-wrap"><time '
    'datetime="2026-12-23T11:09:29+00:00">2 days</time></div></div>'
    ' <div class="tm-grid-item-values">'
    ' <div class="tm-grid-item-value tm-value icon-before icon-ton">1,250</div>'
    ' <div class="tm-grid-item-status tm-status-avail">For sale</div>'
    ' </div> </div> </a>'
    '<a href="/gift/snoopcigar-9?filter=sale&amp;attr%5BModel%5D=%5B%22Happy+Face%22%5D" class="tm-grid-item">'
    ' <div class="tm-grid-item-values">'
    ' <div class="tm-grid-item-value tm-value icon-before icon-ton">980</div>'
    ' <div class="tm-grid-item-status tm-status-avail">For sale</div>'
    ' </div> </a>'
)
_SOLD_PAGE = (
    '<a href="/gift/snoopcigar-2163?filter=sold&attr%5BModel%5D=%5B%22Happy+Face%22%5D" class="tm-grid-item">'
    ' <div class="tm-grid-item-desc wide-only"><time datetime="2026-12-18T17:46:47+00:00">2 days</time></div>'
    ' <div class="tm-grid-item-values">'
    ' <div class="tm-grid-item-value tm-value icon-before icon-ton">7,500</div>'
    ' <div class="tm-grid-item-status tm-status-unavail">Sold</div>'
    ' </div> </a>'
    '<a href="/gift/snoopcigar-91?filter=sold&attr%5BModel%5D=%5B%22Happy+Face%22%5D" class="tm-grid-item">'
    ' <div class="tm-grid-item-values">'
    ' <div class="tm-grid-item-status tm-status-unavail">Sold</div>'
    ' </div> </a>'
)


class TestFragmentModelPage:
    def _market(self, settings) -> MarketAPI:
        market = MarketAPI(settings)
        market._catalog = {"Snoop Cigar": {"fragment_slug": "snoopcigar"}}
        return market

    async def test_model_filter_travels_as_a_json_array(self, settings, monkeypatch):
        """Голое имя в attr[Model] Fragment игнорирует — остаётся вся коллекция."""
        market = self._market(settings)
        seen = _install_fragment(monkeypatch, {"sale": (200, _SALE_PAGE), "sold": (200, _SOLD_PAGE)})

        anchors = await market._fetch_fragment_model_anchors("Snoop Cigar", "Happy Face")

        assert [(url, params) for url, params in seen] == [
            ("https://fragment.com/gifts/snoopcigar", {
                "attr[Model]": '["Happy Face"]', "filter": "sale", "sort": "price_asc"}),
            ("https://fragment.com/gifts/snoopcigar", {
                "attr[Model]": '["Happy Face"]', "filter": "sold", "sort": "ending"}),
        ]
        # «For sale» с таймером аукциона — всё ещё покупка по цене; проданные
        # без цены не считаются продажей.
        assert anchors["fragment"] == 980.0
        assert anchors["sales"] == [("2026-12-18", 7500.0)]

    async def test_unfiltered_wrong_model_and_wrong_status_are_ignored(self, settings, monkeypatch):
        market = self._market(settings)
        unfiltered = _SOLD_PAGE.replace("&attr%5BModel%5D=%5B%22Happy+Face%22%5D", "")
        wrong = _SOLD_PAGE.replace("Happy+Face", "Happy+Face+Deluxe")
        multiple = _SOLD_PAGE.replace("Happy+Face", "Happy+Face%22,%22Other")
        _install_fragment(monkeypatch, {
            "sale": (200, _SOLD_PAGE + _SALE_PAGE.replace("Happy", "Other")),
            "sold": (200, _SALE_PAGE + unfiltered + wrong + multiple + _SOLD_PAGE.replace("Sold", "Unavailable")),
        })
        anchors = await market._fetch_fragment_model_anchors("Snoop Cigar", "Happy Face")
        assert anchors["fragment"] == 0 and anchors["sales"] == anchors["recent_sales"] == []

    async def test_latest_three_sales_in_time_order(self, settings, monkeypatch):
        market = self._market(settings)
        sold = "".join(
            _SOLD_PAGE.replace("2163", str(i)).replace("7,500", price).replace("17:46", hour)
            for i, (price, hour) in enumerate([("70", "08:00"), ("24.4", "18:00"), ("35", "10:00"), ("38", "09:00")])
        )
        _install_fragment(monkeypatch, {"sold": (200, sold)})
        anchors = await market._fetch_fragment_model_anchors("Snoop Cigar", "Happy Face")
        assert anchors["recent_sales"] == [
            {"date": "2026-12-18", "price": price} for price in (24.4, 35, 38)
        ]

    async def test_page_failure_is_not_read_as_an_empty_market(self, settings, monkeypatch):
        market = self._market(settings)
        _install_fragment(monkeypatch, {"sale": (500, "err"), "sold": (500, "err")})
        assert await market._fetch_fragment_model_anchors("Snoop Cigar", "Happy Face") is None

    async def test_gift_without_fragment_slug_has_no_second_market(self, settings, monkeypatch):
        market = MarketAPI(settings)
        market._catalog = {"Snoop Cigar": {}}
        seen = _install_fragment(monkeypatch, {})
        assert await market._fetch_fragment_model_anchors("Snoop Cigar", "Happy Face") is None
        assert seen == []


class TestPortalsItemPacing:
    """Сверка ленты переспрашивает лот за лотом — без общего темпа Portals даёт 429."""

    async def test_item_fetch_waits_for_the_portals_pace(self, settings, monkeypatch):
        market = _market(settings)
        waits = []

        async def wait():
            waits.append(1)
            return True

        monkeypatch.setattr(market, "_portals_wait", wait)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {"status": "listed", "price": "5"}))
        assert await market.fetch_portals_item("abc") == {"status": "listed", "price": "5"}
        assert len(waits) == 1 and [path for path, _ in calls] == ["/nfts/abc"]

    async def test_cooldown_skips_the_network(self, settings, monkeypatch):
        market = _market(settings)

        async def cooling_down():
            return False

        monkeypatch.setattr(market, "_portals_wait", cooling_down)
        calls = _install_portals(monkeypatch, lambda path, params: _Resp(200, {}))
        assert await market.fetch_portals_item("abc") is None
        assert calls == []

    async def test_rate_limit_pauses_every_portals_request(self, settings, monkeypatch):
        market = _market(settings)
        _install_portals(monkeypatch, lambda path, params: _Resp(429, {}))
        assert await market.fetch_portals_item("abc") is None
        assert market._portals_in_cooldown() is True
        assert await market._portals_get("/nfts/search", {}) is None


async def _insert_card(db, *, sources: str | None = None) -> None:
    async with db.session() as session:
        session.add(SnipeSignal(
            gift_name="Snoop Cigar", lot_number="#36974", floor_price=27.89, deal_price=20.21,
            discount_pct=27.5, net_profit_ton=6.72, marketplace_url=ITEM_URL.format(id=DEAL_ID),
            source="portals", model="Happy Face", floor_basis="model_floor:Happy Face",
            model_others=3, is_auction=False, floor_sources=sources,
        ))


class TestEngineCrossMarket:
    async def _engine(self, db, settings, monkeypatch, *, asks, sold_rows=None, ladder=None, getgems=29.0):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"})
        monkeypatch.delattr(market, "model_floor_reference")        # настоящий сбор эталона
        result = {"floor": getgems} if getgems is not None else None
        monkeypatch.setattr(market._getgems_api, "model_floor", AsyncMock(return_value=result))
        market._catalog = {"Snoop Cigar": {"fragment_slug": "snoopcigar"}}
        if sold_rows is None:
            sold_rows = [_sold(30, h) for h in (1, 2, 3)]
        _stub_fragment_pages(monkeypatch, market, asks=asks, sold_rows=sold_rows)
        if ladder is not None:
            async def fetch_ladder(gift, model):
                return ladder

            monkeypatch.setattr(market, "fetch_portals_model_ladder", fetch_ladder)
        return engine

    async def test_card_keeps_its_anchors(self, db, settings, monkeypatch):
        sources = {
            "portals": 27.89, "others": 3, "getgems": 29.0, "fragment": 30.0, "ref": 27.89,
            "recent_sales": [{"date": "2026-12-19", "price": 24.4}],
            "by": "portals", "confirmed": True, "sale_cap": 29,
        }
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"})
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot(model_ref_sources=sources)]))

        signals = await engine.scan_once()

        assert signals[0].floor_sources == sources
        row = (await _rows(db))[0]
        assert json.loads(row.floor_sources) == sources
        assert _signal_to_dict(row)["floor_sources"] == sources

    async def test_old_card_gets_anchors_on_verification(self, db, settings, monkeypatch):
        """Карточка, сохранённая до кросс-маркет сверки, получает якори при сверке."""
        engine = await self._engine(
            db, settings, monkeypatch, asks=[(1, 30.0, "", "sale")],
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0]), (28.98, OTHER_IDS[1])],
        )
        await _insert_card(db)
        assert await engine.verify_feed() == 0
        row = (await _rows(db))[0]
        assert row.floor_price == 27.89
        assert json.loads(row.floor_sources)["fragment"] == 30.0

    async def test_new_sale_replaces_old_sources_at_unchanged_floor(self, db, settings, monkeypatch):
        sale = _sold(24.4, 1)
        engine = await self._engine(
            db, settings, monkeypatch, asks=[(1, 30.0, "", "sale")], sold_rows=[sale, _sold(30, 2), _sold(30, 3)],
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0])],
        )
        previous = {
            "ref": 27.89, "others": 1, "portals": 27.89, "getgems": 29.0, "fragment": 30.0,
            "confirmed": True, "by": "portals", "recent_sales": [{"date": "2025-01-01", "price": 40.0}],
        }
        await _insert_card(db, sources=json.dumps(previous))
        assert await engine.verify_feed() == 0
        row, = await _rows(db)
        assert row.floor_price == 27.89
        updated = _signal_to_dict(row)["floor_sources"]
        assert updated["recent_sales"][0] == {"date": sale[2][:10], "price": 24.4}
        assert updated["sale_cap"] == 28.13 and updated["confirmed"]

    async def test_removes_old_rorschach_card_without_getgems(self, db, settings, monkeypatch):
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "8.20"})
        monkeypatch.delattr(market, "model_floor_reference")
        monkeypatch.setattr(market._getgems_api, "model_floor", AsyncMock(return_value=None))
        ladder = [(8.2, DEAL_ID), (12.45, OTHER_IDS[0]), (12.49, OTHER_IDS[1])]
        monkeypatch.setattr(market, "fetch_portals_model_ladder", AsyncMock(return_value=ladder))
        async with db.session() as session:
            session.add(SnipeSignal(
                gift_name="Lunar Snake", lot_number="#193914", floor_price=12.45, deal_price=8.20,
                discount_pct=34.1, net_profit_ton=3.92, marketplace_url=ITEM_URL.format(id=DEAL_ID),
                source="portals", model="Rorschach", floor_basis="model_floor:Rorschach", model_others=8,
                is_auction=False, floor_sources='{"portals":12.45,"fragment":15,"confirmed":true}',
            ))
        assert await engine.verify_feed() == 1
        assert await _rows(db) == []

    async def test_no_repricing_from_fragment_without_getgems(self, db, settings, monkeypatch):
        engine = await self._engine(
            db, settings, monkeypatch, asks=[(1, 21.0, "", "sale")], getgems=None,
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0])],
        )
        await _insert_card(db, sources='{"getgems": 27.89, "confirmed": true, "sale_cap": 27.89}')
        assert await engine.verify_feed() == 0
        row, = await _rows(db)
        assert row.floor_price == 27.89 and json.loads(row.floor_sources)["getgems"] == 27.89

    async def test_verification_reprices_to_the_cheapest_market(self, db, settings, monkeypatch):
        engine = await self._engine(
            db, settings, monkeypatch, asks=[(1, 25.0, "", "sale")],
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0]), (28.98, OTHER_IDS[1])],
        )
        await _insert_card(db)
        assert await engine.verify_feed() == 0
        row = (await _rows(db))[0]
        assert (row.floor_price, row.discount_pct, row.net_profit_ton) == (25.0, 19.2, 4.21)
        assert json.loads(row.floor_sources)["by"] == "fragment"

    async def test_cheaper_getgems_removes_card_even_without_fragment(self, db, settings, monkeypatch):
        engine = await self._engine(
            db, settings, monkeypatch, asks=[], getgems=21.0,
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0]), (28.98, OTHER_IDS[1])],
        )
        await _insert_card(db, sources='{"ref": 27.89}')
        assert await engine.verify_feed() == 1
        assert await _rows(db) == []

    async def test_verification_keeps_cards_while_fragment_is_down(self, db, settings, monkeypatch):
        engine = await self._engine(
            db, settings, monkeypatch, asks=None,
            ladder=[(20.21, DEAL_ID), (27.89, OTHER_IDS[0]), (28.98, OTHER_IDS[1])],
        )
        await _insert_card(db)
        assert await engine.verify_feed() == 0
        assert len(await _rows(db)) == 1


class TestBackgroundVerify:
    """Сверка с общим темпом Portals идёт минутами — проход скана её не ждёт."""

    async def test_scan_does_not_wait_and_never_stacks_verifications(self, db, settings, monkeypatch):
        settings.FEED_VERIFY_IN_BACKGROUND = True
        engine, market = await _engine(db, settings, monkeypatch)
        gate, started = asyncio.Event(), asyncio.Event()

        async def slow_verify():
            started.set()
            await gate.wait()
            return 0

        monkeypatch.setattr(engine, "verify_feed", slow_verify)
        monkeypatch.setattr(market, "get_listings", lambda: _async([]))

        await engine.scan_once()
        await started.wait()
        task = engine._verify_task
        assert task is not None and not task.done()
        engine._last_feed_verify -= 10_000                            # интервал истёк
        await engine.scan_once()                                     # поверх идущей сверки — нельзя
        assert engine._verify_task is task

        gate.set()
        await task
        engine._last_feed_verify -= 10_000
        await engine.scan_once()                                     # закончилась — запускается снова
        assert engine._verify_task is not task
        await engine._verify_task

    async def test_verify_failure_stays_inside_the_task(self, db, settings, monkeypatch):
        settings.FEED_VERIFY_IN_BACKGROUND = True
        engine, market = await _engine(db, settings, monkeypatch, live_item={"status": "listed", "price": "20.21"})

        async def broken():
            raise RuntimeError("db locked")

        monkeypatch.setattr(engine, "verify_feed", broken)
        monkeypatch.setattr(market, "get_listings", lambda: _async([_ladder_lot()]))
        assert len(await engine.scan_once()) == 1                   # сбой сверки не роняет скан
        await engine._verify_task
        assert engine._verify_task.done()


class TestCalculatorFloors:
    async def test_live_prices_survive_historical_low_in_api(self, settings, monkeypatch):
        settings.MARKET_SOURCE = "giftdataset"
        market = MarketAPI(settings)
        market._catalog = {"Lunar Snake": {"address": "EQsnake"}}
        market._model_asks = {"Lunar Snake": {"Rorschach": {"floor": 6.9, "ts": 0.0}}}
        market._store_portals_quotes("lunarsnake", {"models": [{"name": "Rorschach", "floor_price": "8.20"}]})
        monkeypatch.setattr(market, "get_floors", AsyncMock(return_value={"Lunar Snake": {"floor": 7.58}}))
        monkeypatch.setattr(market, "dataset_model_images", AsyncMock(return_value={}))
        monkeypatch.setattr(market._getgems_api, "model_prices", AsyncMock(return_value={"Rorschach": 8.5}))
        data = await models_payload(market, "Lunar Snake")
        assert data["source"] == "market"
        assert [(m["name"], m["floor"]) for m in data["models"]] == [("Rorschach", 8.2)]
        assert market._observed_model_floor("Lunar Snake", "Rorschach") == 6.9

    async def test_api_skips_legacy_signals_before_collection_limit(self, db, settings):
        await _insert_card(db, sources='{"getgems": 28, "confirmed": true, "sale_cap": 28}')
        async with db.session() as session:
            for i, sources in enumerate([None, "invalid", '{"getgems": 68, "confirmed": true}',
                                         '{"getgems": 9, "confirmed": true, "sale_cap": 28}',
                                         '{"portals": 27.89, "fragment": 30, "confirmed": true}']):
                session.add(SnipeSignal(
                    gift_name="Snoop Cigar", lot_number=f"#{i}", floor_price=27.89, deal_price=20.21,
                    discount_pct=27.5, net_profit_ton=6.72, marketplace_url=f"legacy-{i}",
                    source="portals", model="Happy Face", floor_basis="model_floor:Happy Face",
                    model_others=3, is_auction=False, floor_sources=sources,
                ))
        visible = await query_feed(db, settings, per_gift_limit=1)
        assert [row.lot_number for row in visible] == ["#36974"]
        assert len(await _rows(db)) == 6

    async def test_new_portals_collections_join_catalog_and_ladder(self, settings):
        market = MarketAPI(settings)
        market._catalog = {}
        market._portals_collections = {
            "luckylocket": {"id": "1", "name": "Lucky Locket"},
            "mythmask": {"id": "2", "name": "Myth Mask"},
            "hoarsehorse": {"id": "3", "name": "Hoarse Horse"},
        }
        market._portals_floors = {"Lucky Locket": 19.31, "Myth Mask": 120.0, "Hoarse Horse": 200.0}
        market._portals_floors_at = time.monotonic()
        for _ in range(2):  # датасет пересобирает каталог чаще, чем Portals обновляет цены
            floors = market._parse_giftdataset_floors({"upgraded": [
                {"full_name": "Ionic Dryer", "short_name": "ionic_dryer", "floor_price_ton": 20},
            ]})
            await market._merge_portals_floors(floors)
            assert set(market._portals_gift_slugs()) == set(market._portals_collections)
            for slug, item in market._portals_collections.items():
                name = item["name"]
                assert market._gift_by_slug(slug) == name
                assert market.get_catalog()[name]["fragment_slug"] == slug
                assert floors[name]["floor"] == market._portals_floors[name]

    @pytest.mark.parametrize("gift,model,slug", [
        ("Ionic Dryer", "Popcorn", "ionicdryer"),
        ("Restless Jar", "Popcorn", "restlessjar"),
        ("Snoop Cigar", "Happy Face", "snoopcigar"),
        ("Durov’s Cap", "Krueger", "durovscap"),
        ("Myth Mask", "Example", "mythmask"),
    ])
    async def test_models_use_cheaper_live_ask_and_refresh(self, settings, gift, model, slug):
        settings.MARKET_SOURCE = "giftdataset"
        market = MarketAPI(settings)
        market._catalog = {gift: {"address": "EQtest", "models_path": "models/test/prices.json"}}
        market._dataset_trait_prices = AsyncMock(return_value=TraitPrices(
            models={model: 99, "Unlisted": 120}, backdrops={"Black": 20},
        ))
        market._getgems_api.model_prices = AsyncMock(return_value={model.upper(): 24.9708, "Extra": 12})
        market._portals_get = AsyncMock(return_value={"collections": {slug: {"models": [
            {"name": model, "floor_price": "35"}, {"name": "Other", "floor_price": "8"},
            {"name": "Unlisted", "floor_price": None}, {"name": "Bad", "floor_price": "inf"},
        ]}}})
        prices = await market.get_trait_prices(gift)
        assert prices.models == {model: 24.97, "Extra": 12, "Other": 8}
        assert prices.backdrops == {"Black": 20}
        market._portals_get.assert_awaited_once_with("/collections/filters", {"short_names": slug})
        market._getgems_api.model_prices.assert_awaited_once_with(gift, address="EQtest")
        market._store_portals_quotes(slug, {"models": [{"name": model, "floor_price": "24.68"}]})
        assert (await market.get_trait_prices(gift)).models == {model: 24.68, "Extra": 12}
        assert market._portals_get.await_count == 1

    async def test_no_stale_model_prices_after_delisting_or_outage(self, settings):
        settings.MARKET_SOURCE = "giftdataset"
        settings.GETGEMS_AUTH_SEED = ""
        market = MarketAPI(settings)
        market._catalog = {"Snoop Cigar": {"address": "EQtest"}}
        market._portals_model_table = {"snoopcigar|Happy Face": 35}
        market._store_portals_quotes("snoopcigar", {"models": []})
        assert await market.get_trait_prices("Snoop Cigar") is None
        market._portals_model_quotes["snoopcigar"] = (0, {"Happy Face": 35})
        market._portals_get = AsyncMock(return_value=None)
        assert await market.get_trait_prices("Snoop Cigar") is None

    async def test_same_named_models_do_not_share_floors(self, settings):
        settings.MARKET_SOURCE = "giftdataset"
        market = MarketAPI(settings)
        market._catalog = {"Ionic Dryer": {"address": "EQdryer"}, "Restless Jar": {"address": "EQjar"}}
        market._getgems_api._get = AsyncMock(side_effect=[_attributes(), _attributes("9.18")])
        for slug in ("ionicdryer", "restlessjar"):
            market._store_portals_quotes(slug, {"models": []})
        assert (await market.get_trait_prices("Ionic Dryer")).models["Popcorn"] == 24.97
        assert (await market.get_trait_prices("Restless Jar")).models["Popcorn"] == 9.18
        floor = await market._getgems_api.model_floor("Ionic Dryer", "Popcorn", address="EQdryer")
        assert floor["floor"] == 24.9708 and market._getgems_api._get.await_count == 2


class TestFrontendFloorLabels:
    """Карточка называет якори флора; фильтр «С моделью» убран."""

    HTML = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text(encoding="utf-8")

    def test_with_model_filter_is_gone(self):
        assert "id: 'rare'" not in self.HTML
        assert "filters.rare" not in self.HTML
        assert "state.filter === 'rare'" not in self.HTML

    def test_feed_and_stats_exclude_unverified_model_floors(self):
        assert ".map(normalize).filter(hasModelFloorAnchor)" in self.HTML
        assert "sources?.confirmed === true" in self.HTML and "floor <= anchor" in self.HTML

    def test_card_carries_and_names_the_anchors(self):
        assert self.HTML.count("floor_sources: raw.floor_sources || null,") == 2   # обе нормализации
        assert "Below Resale Estimate" in self.HTML and "Below Recent Sales" in self.HTML
        assert "floor <= cap" in self.HTML and "/api/gifts/model-sales?" in self.HTML
        assert "anchorsLine" in self.HTML
        assert "sources.getgems" in self.HTML
        assert "sources.recent_sales.slice(0, 3)" in self.HTML
        assert "Latest Fragment sales" in self.HTML and "recentSalesLine +" in self.HTML
