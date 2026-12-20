"""Тесты аукционов: краулер делит фиксы и аукционы, Getgems-аукцион
становится сигналом is_auction=True (и не отравляет флоры), Fragment-сетка
парсится по таймеру и ставке, истёкшие аукционы чистятся перепроверкой."""
from __future__ import annotations

import time
from collections import deque
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from bot.models import SnipeSignal
from bot.services.market_api import GIFT_PRESETS, MarketAPI, Lot
from bot.services.notifier import Notifier
from bot.services.sniper_engine import SniperEngine, build_signal, is_long_auction_junk
from tests.conftest import make_settings


def _mk_settings(tmp_path):
    return make_settings(tmp_path, FEED_VERIFY_INTERVAL_SEC=600)


# ---------------------------------------------------------------------------
# Краулер: разделение фиксов и аукционов по интерфейсу контракта
# ---------------------------------------------------------------------------

async def test_split_auction_sales_separates_by_interface(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))

    async def fake_bulk(client, addresses):
        return {
            "0:aaa": ["nft_auction_v1"],
            "0:bbb": ["nft_sale_getgems_v3"],
        }

    market._bulk_sale_interfaces = fake_bulk
    items = [
        {"address": "0:aaa", "sale": {"address": "0:aaa", "price": {"value": 2_000_000_000}}},
        {"address": "0:bbb", "sale": {"address": "0:bbb", "price": {"value": 5_000_000_000}}},
    ]
    fixed, auctions = await market._split_auction_sales(None, items)
    assert [it["address"] for it in fixed] == ["0:bbb"]
    assert [it["address"] for it in auctions] == ["0:aaa"]


async def test_split_auction_sales_fail_open_on_bulk_failure(tmp_path):
    """Сбой _bulk: ничего не режем — аукционы уйдут на следующем проходе."""
    market = MarketAPI(_mk_settings(tmp_path))

    async def broken_bulk(client, addresses):
        return None

    market._bulk_sale_interfaces = broken_bulk
    items = [{"address": "0:aaa", "sale": {"address": "0:aaa", "price": {"value": 2_000_000_000}}}]
    fixed, auctions = await market._split_auction_sales(None, items)
    assert len(fixed) == 1 and auctions == []


# ---------------------------------------------------------------------------
# Парсер Getgems-аукционов: is_auction, без отравления флоров
# ---------------------------------------------------------------------------

def test_getgems_auction_lot_is_marked(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    items = [
        {
            "address": "0:ccc",
            "metadata": {"name": "Mousse Cake #91552"},
            "sale": {"price": {"value": 2_000_000_000}, "market": {"name": "Getgems Sales"}},
        },
        {
            "address": "0:ddd",
            "metadata": {"name": "Mousse Cake #44"},
            "sale": {"price": {"value": 3_000_000_000}, "market": {"name": "Marketapp Marketplace"}},
        },
        {
            "address": "0:eee",
            "metadata": {"name": "Mousse Cake #55"},
            "sale": {"price": {"value": 4_000_000_000}},  # маркет не указан — аукцион Getgems
        },
    ]
    lots = market._parse_tonapi_auction_items(
        items, "Mousse Cake", GIFT_PRESETS["Mousse Cake"]
    )
    assert [lot.lot_number for lot in lots] == ["#91552", "#55"]
    lot = lots[0]
    assert lot.is_auction is True
    assert lot.price == 2.0
    assert lot.source == "getgems"
    assert "getgems.io/nft/" in lot.marketplace_url
    # Ставка аукциона НЕ попадает в сэмплы цен и флоры (рот-баг среза пагинации).
    assert "Mousse Cake" not in market._price_samples


def test_fixed_lots_still_ignore_auction_type(tmp_path):
    """Обратная совместимость: фикс-парсер аукционы не берёт (старый формат)."""
    market = MarketAPI(_mk_settings(tmp_path))
    items = [
        {"address": "0:aaa", "metadata": {"name": "Ion Gem #101"},
         "sale": {"type": "AuctionSale", "price": {"value": 150_000_000_000},
                  "market": {"name": "Getgems Sales"}}},
    ]
    assert market._parse_tonapi_items(items, "Ion Gem", {}) == []


# ---------------------------------------------------------------------------
# Fragment: парсер аукционной сетки по таймеру и ставке
# ---------------------------------------------------------------------------

def _fragment_item(num: str, price: str, *, with_timer: bool, iso: str | None) -> str:
    timer = (
        f'<div class="tm-timer-wrap js-timer-wrap">'
        f'<div class="tm-timer"><time datetime="{iso}" data-relative="short-text">17 hours left</time>'
        f" left</div></div>"
        if with_timer
        else ""
    )
    status = "<span class='thin-only'>Auction</span>" if with_timer else "Available"
    return (
        f'<a href="/gift/moussecake-{num}?filter=auction" class="tm-grid-item">'
        f'<img src="https://nft.fragment.com/gift/moussecake-{num}.medium.jpg" class="tm-grid-thumb"/>'
        f'<div class="tm-grid-item-num thin-only">#{num}</div>'
        f'<div class="tm-grid-item-content">'
        f'<div class="tm-grid-item-desc wide-only">{timer}</div>'
        f'<div class="tm-grid-item-values">'
        f'<div class="tm-grid-item-value tm-value icon-before icon-ton">{price}</div>'
        f'<div class="tm-grid-item-status tm-status-avail">{status}</div>'
        f"</div></div></a>"
    )


def test_fragment_auction_page_parse(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    future_iso = (datetime.now(timezone.utc) + timedelta(hours=17)).isoformat()
    html = (
        _fragment_item("77789", "10", with_timer=True, iso=future_iso)
        + _fragment_item("44255", "250", with_timer=False, iso=None)  # не активный
    )
    lots = market._parse_fragment_auction_page(html, "Mousse Cake", "moussecake")
    assert len(lots) == 1
    lot = lots[0]
    assert lot.lot_number == "#77789"
    assert lot.price == 10.0
    assert lot.source == "fragment"
    assert lot.is_auction is True
    assert lot.auction_end_ts and lot.auction_end_ts > time.time()
    assert lot.marketplace_url == "https://fragment.com/gift/moussecake-77789"
    assert lot.image_url == "https://nft.fragment.com/gift/moussecake-77789.webp"


def test_fragment_expired_timer_is_skipped(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    html = _fragment_item("1001", "3", with_timer=True, iso=past_iso)
    assert market._parse_fragment_auction_page(html, "Mousse Cake", "moussecake") == []


# ---------------------------------------------------------------------------
# Сигнал и чистка истёкших аукционов
# ---------------------------------------------------------------------------

def test_build_signal_carries_auction_flags(tmp_path):
    settings = _mk_settings(tmp_path)
    lot = Lot(
        gift_name="Mousse Cake",
        lot_number="#91552",
        price=2.0,
        marketplace_url="https://fragment.com/gift/moussecake-91552",
        source="fragment",
        is_auction=True,
        auction_end_ts=1750000000.0,
    )
    signal = build_signal(lot, 5.58, settings)
    assert signal is not None
    assert signal.is_auction is True
    assert signal.auction_end_ts == 1750000000.0
    payload = signal.as_dict()
    assert payload["is_auction"] is True
    assert payload["auction_end_ts"] == 1750000000.0


async def test_verify_feed_removes_expired_auction(tmp_path, db, monkeypatch):
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {}

    async def fake_fetch(item_address):
        return None  # сеть не отвечает — сетевой путь ничего не решает

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_tonapi_item", fake_fetch)

    async def fake_page_state(url: str):
        return None  # страница лота не прочитана — не решает

    monkeypatch.setattr(market, "fetch_fragment_item_state", fake_page_state)

    async with db.session() as session:
        session.add(
            SnipeSignal(
                gift_name="Mousse Cake", lot_number="#1", floor_price=5.58,
                deal_price=2.0, discount_pct=64.0, net_profit_ton=3.0,
                marketplace_url="https://fragment.com/gift/moussecake-1",
                source="fragment", is_auction=True,
                auction_end_ts=time.time() - 60,  # истёк — удаляется без сети
            )
        )
        session.add(
            SnipeSignal(
                gift_name="Mousse Cake", lot_number="#2", floor_price=5.58,
                deal_price=2.5, discount_pct=55.0, net_profit_ton=2.7,
                marketplace_url="https://fragment.com/gift/moussecake-2",
                source="fragment", is_auction=True,
                auction_end_ts=time.time() + 3600,  # ещё идёт — остаётся
            )
        )
    await engine.verify_feed()
    async with db.session() as session:
        urls = {
            row.marketplace_url
            for row in (await session.execute(select(SnipeSignal))).scalars()
        }
    assert urls == {"https://fragment.com/gift/moussecake-2"}


async def test_verify_feed_removes_auction_when_live_bid_is_unprofitable(tmp_path, db, monkeypatch):
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {
            "Ion Gem": {
                "market_floors": {"getgems": 80.0},
                "floor": 80.0,
            }
        }

    async def fake_fetch(item_address):
        return {"sale": {"address": "0:sale1", "price": {"value": int(79.0 * 1e9)}}}

    async def fake_is_auction(sale_address):
        return True

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_tonapi_item", fake_fetch)
    monkeypatch.setattr(market, "is_auction_sale", fake_is_auction)

    async def fake_auction_state(sale_address):
        return None  # состояние контракта не подтверждено — решает проверка цены

    monkeypatch.setattr(market, "getgems_auction_state", fake_auction_state)

    async with db.session() as session:
        session.add(
            SnipeSignal(
                gift_name="Ion Gem", lot_number="#8", floor_price=80.0,
                deal_price=60.0, discount_pct=25.0, net_profit_ton=15.92,
                marketplace_url="https://getgems.io/nft/EQTest", source="getgems",
                item_address="EQTest", is_auction=True,
            )
        )

    assert await engine.verify_feed() == 1
    async with db.session() as session:
        rows = (await session.execute(select(SnipeSignal))).scalars().all()
    assert rows == []


async def test_verify_feed_keeps_live_getgems_auction(tmp_path, db, monkeypatch):
    """Аукционная карточка НЕ удаляется по факту «это аукцион»: живая ставка
    ниже эталона и с достаточной прибылью остаётся в ленте."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {
            "Ion Gem": {
                "market_floors": {"getgems": 80.0},
                "floor": 80.0,
            }
        }

    async def fake_fetch(item_address):
        return {  # живой аукцион: TonAPI отвечает sale без type
            "sale": {"address": "0:sale1", "price": {"value": int(60.0 * 1e9)}},
        }

    async def fake_is_auction(sale_address):
        return True  # интерфейс nft_auction_v1 — но карточка сама is_auction

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_tonapi_item", fake_fetch)
    monkeypatch.setattr(market, "is_auction_sale", fake_is_auction)

    async def fake_auction_state(sale_address):
        return None  # состояние контракта не подтверждено — карточку не трогаем

    monkeypatch.setattr(market, "getgems_auction_state", fake_auction_state)

    async with db.session() as session:
        session.add(
            SnipeSignal(
                gift_name="Ion Gem", lot_number="#7", floor_price=80.0,
                deal_price=50.0, discount_pct=37.5, net_profit_ton=25.0,
                marketplace_url="https://getgems.io/nft/EQTest", source="getgems",
                item_address="EQTest", is_auction=True,
            )
        )
    await engine.verify_feed()
    async with db.session() as session:
        rows = (await session.execute(select(SnipeSignal))).scalars().all()
    assert len(rows) == 1
    # Ставка выросла 50 -> 60: карточка обновилась под живую ставку.
    assert rows[0].deal_price == 60.0


# ---------------------------------------------------------------------------
# Состояние Getgems-аукциона из sale-контракта (get_sale_data)
# ---------------------------------------------------------------------------

def _sale_data_payload(decoded=None, *, success=True, exit_code=0, stack=None):
    return {"success": success, "exit_code": exit_code, "decoded": decoded, "stack": stack}


def _decoded_state(*, magic=0x415543, end=False, end_time=4102444800, is_canceled=False):
    """decoded-объект TonAPI: будущий end_time, последняя ставка 60 TON."""
    return {
        "magic": magic,
        "end": end,
        "end_time": end_time,
        "last_bid": hex(60_000_000_000),
        "min_bid": hex(60_000_000_000),
        "is_canceled": is_canceled,
    }


def _stack_entries(*, end="0x0", end_time="0x6621093a", last_bid=None, canceled="0x0"):
    """Сырой стек get_sale_data: 20 позиций, числа аргументом перекрывают дефолт."""
    vals: list[str | None] = [None] * 20
    vals[0] = "0x415543"  # маркер AUC
    vals[1] = end         # end?
    vals[2] = end_time    # end_time
    vals[6] = last_bid or hex(60_000_000_000)  # last_bid
    vals[16] = hex(60_000_000_000)             # min_bid
    vals[19] = canceled    # is_canceled?
    return [
        {"type": "num", "num": v} if v is not None else {"type": "cell", "cell": "b5ee9c72"}
        for v in vals
    ]


def test_sale_data_state_accepting(tmp_path):
    """Торги идут: end?/is_canceled? нет, время не вышло — ставки принимаются."""
    market = MarketAPI(_mk_settings(tmp_path))
    state = market._parse_sale_data_state(
        _sale_data_payload(_decoded_state()), now=1_700_000_000
    )
    assert state is not None
    assert state["accepting_bids"] is True
    assert state["last_bid_ton"] == 60.0
    assert state["min_bid_ton"] == 60.0


def test_sale_data_state_closed_when_time_passed(tmp_path):
    """Граница включительная: now >= end_time => ставки не принимаются
    (dispatch контракта отклоняет раньше помощников)."""
    market = MarketAPI(_mk_settings(tmp_path))
    state = market._parse_sale_data_state(
        _sale_data_payload(_decoded_state(end_time=1_700_000_000)), now=1_700_000_000
    )
    assert state["accepting_bids"] is False


def test_sale_data_state_closed_by_flags(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    assert market._parse_sale_data_state(
        _sale_data_payload(_decoded_state(end=True)), now=0
    )["accepting_bids"] is False
    assert market._parse_sale_data_state(
        _sale_data_payload(_decoded_state(is_canceled=True)), now=0
    )["accepting_bids"] is False


def test_sale_data_state_fail_safe(tmp_path):
    """Невалидный/чужой ответ = None («не знаем»), а не «закрыт»."""
    market = MarketAPI(_mk_settings(tmp_path))
    assert market._parse_sale_data_state({}, 0) is None
    assert market._parse_sale_data_state({"success": False, "exit_code": 0}, 0) is None
    assert market._parse_sale_data_state({"success": True, "exit_code": 11}, 0) is None  # v4 getter
    assert market._parse_sale_data_state(
        _sale_data_payload(_decoded_state(magic=0xDEAD)), 0
    ) is None
    assert market._parse_sale_data_state(
        {"success": True, "exit_code": 0, "decoded": None, "stack": []}, 0
    ) is None


def test_sale_data_state_stack_fallback(tmp_path):
    """Без decoded — те же флаги читаются из сырого стека по позициям."""
    market = MarketAPI(_mk_settings(tmp_path))
    open_state = market._parse_sale_data_state(
        _sale_data_payload(stack=_stack_entries()), now=1_700_000_000
    )
    assert open_state["accepting_bids"] is True
    assert open_state["last_bid_ton"] == 60.0
    closed = market._parse_sale_data_state(
        _sale_data_payload(stack=_stack_entries(end="-0x1")), now=1_700_000_000
    )
    assert closed["accepting_bids"] is False


# ---------------------------------------------------------------------------
# Fragment: индивидуальная страница лота — статус торгов
# ---------------------------------------------------------------------------

def _fragment_item_page(*, status: str, has_bid_panel: bool = False,
                        has_bid_btn: bool = False, hidden_form: bool = False) -> str:
    parts = [f'<span class="tm-section-header-status tm-status-avail">{status}</span>']
    if has_bid_panel:
        parts.append('<div class="tm-main-info"><div class="tm-section-header">Minimum Bid</div></div>')
    if has_bid_btn:
        parts.append('<button class="btn btn-primary js-place-bid-btn" data-bid-amount="315">Place bid</button>')
    if hidden_form:
        parts.append('<div class="tm-block js-place-bid-form" style="display:none"></div>')
    return "".join(parts)


def test_fragment_item_state_auction(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    html = _fragment_item_page(status="Available", has_bid_panel=True, has_bid_btn=True)
    assert market._parse_fragment_item_state(html) == "auction"


def test_fragment_item_state_on_auction(tmp_path):
    """Текущая разметка Fragment: «On auction» вместо «Available» (2026-11-25).

    Со старым парсером живой аукцион давал None → карточка не перепроверялась
    и висела с ценой на момент находки (Astral Shard #4430: «2.0» против 59).
    """
    market = MarketAPI(_mk_settings(tmp_path))
    html = _fragment_item_page(status="On auction", has_bid_panel=True, has_bid_btn=True)
    assert market._parse_fragment_item_state(html) == "auction"
    # «On auction» без панели ставки — недоказанный статус, не гадаем
    assert market._parse_fragment_item_state(_fragment_item_page(status="On auction")) is None


def test_fragment_item_state_ambiguous(tmp_path):
    """Слабые признаки не решают: Available без кнопки ставки, пустая страница."""
    market = MarketAPI(_mk_settings(tmp_path))
    assert market._parse_fragment_item_state(_fragment_item_page(status="Available")) is None
    assert market._parse_fragment_item_state("<html></html>") is None
    # скрытая форма есть даже на проданных страницах — это не «торги идут»
    sold_html = _fragment_item_page(status="Sold", hidden_form=True)
    assert market._parse_fragment_item_state(sold_html) == "sold"


def test_fragment_item_state_forsale(tmp_path):
    market = MarketAPI(_mk_settings(tmp_path))
    assert market._parse_fragment_item_state(_fragment_item_page(status="For sale")) == "forsale"


# ---------------------------------------------------------------------------
# Перепроверка ленты: закрытые/невыгодные аукционы чистятся
# ---------------------------------------------------------------------------

async def _add_auction_signal(db, *, url: str, source: str, deal_price: float,
                              item_address: str | None, end_ts: float | None = None) -> None:
    async with db.session() as session:
        session.add(
            SnipeSignal(
                gift_name="Ion Gem", lot_number="#9", floor_price=80.0,
                deal_price=deal_price, discount_pct=25.0, net_profit_ton=15.92,
                marketplace_url=url, source=source, item_address=item_address,
                is_auction=True, auction_end_ts=end_ts,
            )
        )


async def test_verify_feed_removes_getgems_auction_closed_by_contract(tmp_path, db, monkeypatch):
    """Контракт подтвердил end?/время вышло — ставки не принимаются, карточку чистим."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {}

    async def fake_fetch(item_address):
        return {"sale": {"address": "0:sale1", "price": {"value": int(76.0 * 1e9)}}}

    async def closed_state(sale_address):
        return {"accepting_bids": False, "last_bid_ton": 76.0,
                "min_bid_ton": 80.0, "end_time": 1_700_000_000}

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_tonapi_item", fake_fetch)
    monkeypatch.setattr(market, "getgems_auction_state", closed_state)

    await _add_auction_signal(db, url="https://getgems.io/nft/EQclosed",
                              source="getgems", deal_price=60.0, item_address="EQclosed")
    assert await engine.verify_feed() == 1
    async with db.session() as session:
        rows = (await session.execute(select(SnipeSignal))).scalars().all()
    assert rows == []


async def test_verify_feed_updates_getgems_auction_from_contract_bid(tmp_path, db, monkeypatch):
    """Торги идут — последняя ставка приходит с контракта, карточка живёт по ней."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {}

    async def fake_fetch(item_address):
        return {"sale": {"address": "0:sale1", "price": {"value": int(60.0 * 1e9)}}}

    async def open_state(sale_address):
        return {"accepting_bids": True, "last_bid_ton": 66.0,
                "min_bid_ton": 60.0, "end_time": None}

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_tonapi_item", fake_fetch)
    monkeypatch.setattr(market, "getgems_auction_state", open_state)

    await _add_auction_signal(db, url="https://getgems.io/nft/EQopen",
                              source="getgems", deal_price=60.0, item_address="EQopen")
    assert await engine.verify_feed() == 0
    async with db.session() as session:
        rows = (await session.execute(select(SnipeSignal))).scalars().all()
    assert len(rows) == 1
    assert rows[0].deal_price == 66.0


async def test_verify_feed_fragment_page_removes_only_confirmed(tmp_path, db, monkeypatch):
    """Fragment: удаляется только при явном статусе страницы (Sold/For sale);
    открытые и сбойные страницы карточки не трогают."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_floors():
        return {}

    future = time.time() + 3600

    async def page_state(url: str):
        if url.endswith("moussecake-1"):
            return "sold"
        if url.endswith("moussecake-2"):
            return "auction"
        return None

    monkeypatch.setattr(market, "get_floors", fake_floors)
    monkeypatch.setattr(market, "fetch_fragment_item_state", page_state)

    await _add_auction_signal(db, url="https://fragment.com/gift/moussecake-1",
                              source="fragment", deal_price=50.0, item_address=None, end_ts=future)
    await _add_auction_signal(db, url="https://fragment.com/gift/moussecake-2",
                              source="fragment", deal_price=50.0, item_address=None, end_ts=future)
    await _add_auction_signal(db, url="https://fragment.com/gift/moussecake-3",
                              source="fragment", deal_price=50.0, item_address=None, end_ts=future)

    assert await engine.verify_feed() == 1
    async with db.session() as session:
        urls = {s.marketplace_url for s in (await session.execute(select(SnipeSignal))).scalars()}
    assert urls == {
        "https://fragment.com/gift/moussecake-2",
        "https://fragment.com/gift/moussecake-3",
    }


class TestLongAuctionJunk:
    """Правило владельца 13.12: аукцион с остатком >14 дней пускаем только
    при флоре коллекции >70 TON — иначе это витрина, а не сделка."""

    def _signal(self, settings, *, end_in_days: float, floor: float, deal: float = 5.0):
        lot = Lot(
            gift_name="Ice Cream",
            lot_number="#1",
            price=deal,
            marketplace_url="https://fragment.com/gift/icecream-1",
            source="fragment",
            is_auction=True,
            auction_end_ts=time.time() + end_in_days * 86400,
        )
        return build_signal(lot, floor, settings, floor_basis="collection")

    def test_long_cheap_auction_is_junk(self, settings):
        assert is_long_auction_junk(self._signal(settings, end_in_days=30, floor=7.0), settings) is True

    def test_long_expensive_auction_allowed(self, settings):
        assert is_long_auction_junk(self._signal(settings, end_in_days=30, floor=100.0), settings) is False

    def test_short_auction_allowed(self, settings):
        assert is_long_auction_junk(self._signal(settings, end_in_days=3, floor=7.0), settings) is False

    def test_fixed_price_not_affected(self, settings):
        lot = Lot(
            gift_name="Ice Cream",
            lot_number="#2",
            price=5.0,
            marketplace_url="https://getgems.io/nft/0:x",
            source="getgems",
        )
        signal = build_signal(lot, 7.0, settings, floor_basis="collection")
        assert is_long_auction_junk(signal, settings) is False
