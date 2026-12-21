"""Тесты чистоты ленты: аукционы TonAPI не попадают в парсер,
устаревшие Portals-сделки удаляются перепроверкой, а живые лоты с
уехавшей ценой ПЕРЕСЧИТЫВАЮТ карточку под реальную цену маркета."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

from bot.models import SnipeSignal
from bot.services.market_api import MarketAPI
from bot.services.notifier import Notifier
from bot.services.sniper_engine import SniperEngine
from tests.conftest import make_settings

U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"
U3 = "33333333-3333-3333-3333-333333333333"


def _mk_settings(tmp_path):
    return make_settings(
        tmp_path,
        FEED_VERIFY_PRICE_TOLERANCE=0.05,
        FEED_VERIFY_INTERVAL_SEC=600,
    )


def test_tonapi_auction_not_parsed(tmp_path):
    """AuctionSale с «текущей ставкой» не должен выглядеть как сделка-фикс."""
    market = MarketAPI(_mk_settings(tmp_path))
    items = [
        {   # аукцион: price = текущая ставка 150 TON — в ленту НЕ попадает
            "address": "0:aaa",
            "sale": {"type": "AuctionSale", "price": {"value": 150_000_000_000},
                     "market": {"name": "Getgems Sales"}},
            "metadata": {"name": "Ion Gem #101"},
        },
        {   # обычная продажа
            "address": "0:bbb",
            "sale": {"type": "Sale", "price": {"value": 50_000_000_000},
                     "market": {"name": "Getgems Sales"}},
            "metadata": {"name": "Ion Gem #102"},
        },
        {   # без type (старый формат фикстур) = считаем фиксом
            "address": "0:ccc",
            "sale": {"price": {"value": 40_000_000_000},
                     "market": {"name": "Getgems Sales"}},
            "metadata": {"name": "Ion Gem #103"},
        },
    ]
    lots = market._parse_tonapi_items(items, "Ion Gem", {})
    assert [lot.price for lot in lots] == [50.0, 40.0]


async def _insert_signal(
    db,
    url: str,
    deal_price: float,
    *,
    source: str = "portals",
    floor_basis: str | None = None,
    gift: str = "Sharp Tongue",
    floor: float = 53.59,
    item_address: str | None = None,
    created_days_ago: float | None = None,
    is_auction: bool = False,
    auction_end_ts: float | None = None,
) -> None:
    kwargs: dict = {}
    if created_days_ago is not None:
        kwargs["created_at"] = datetime.utcnow() - timedelta(days=created_days_ago)
    async with db.session() as session:
        session.add(
            SnipeSignal(
                gift_name=gift,
                lot_number="#6344",
                floor_price=floor,
                deal_price=deal_price,
                discount_pct=3.0,
                net_profit_ton=0.44,
                marketplace_url=url,
                source=source,
                model="Sweet Berry",
                floor_basis=floor_basis,
                item_address=item_address,
                is_auction=is_auction,
                auction_end_ts=auction_end_ts,
                **kwargs,
            )
        )


async def _no_floors(monkeypatch, market: MarketAPI) -> None:
    """Флоров нет — сверка с текущим рынком ничего не удаляет."""

    async def fake_floors():
        return {}

    monkeypatch.setattr(market, "get_floors", fake_floors)


async def test_verify_feed_removes_stale_deals(tmp_path, db, monkeypatch):
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    for uuid in (U1, U2, U3):
        await _insert_signal(db, f"https://t.me/portals_market_bot/market?startapp=gift_{uuid}", 52.0)

    async def fake_fetch(item_id: str):
        return {
            U1: {"status": "listed", "price": "52.2"},   # живая, цена чуть уехала — карточка обновляется
            U2: {"status": "listed", "price": "150"},    # ушла в аукцион/подорожала за допуск
            U3: {"status": "sold"},                      # продан/снят
        }[item_id]

    monkeypatch.setattr(market, "fetch_portals_item", fake_fetch)
    removed = await engine.verify_feed()
    assert removed == 2

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert len(left) == 1
    # Карточка пересчитана под живую цену: 52.0 -> 52.2, дисконт и профит
    # от флора 53.59 (Portals-комиссия 2%): 2.6%, 0.24 TON.
    assert left[0].deal_price == 52.2
    assert left[0].discount_pct == 2.6
    assert left[0].net_profit_ton == 0.24


async def test_verify_feed_updates_card_on_price_drop(tmp_path, db, monkeypatch):
    """Продавец срезал цену за пределы допуска — сделка ЛУЧШЕ, карточку
    обновляем, а не удаляем: показывать 46, когда на маркете 45 (а завтра
    будет минус 100 TON), нельзя и прятать удачей тоже."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    await _insert_signal(db, f"https://t.me/portals_market_bot/market?startapp=gift_{U1}", 52.0)

    async def cheap(item_id: str):
        return {"status": "listed", "price": "40.0"}  # -23%: далеко за допуском

    monkeypatch.setattr(market, "fetch_portals_item", cheap)
    assert await engine.verify_feed() == 0  # ничего не удалено

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert len(left) == 1
    assert left[0].deal_price == 40.0
    assert left[0].discount_pct == 25.4
    assert left[0].net_profit_ton == 12.44  # 53.59*0.98 - 40 - 0.08


async def test_verify_feed_updates_floor_to_current_market(tmp_path, db, monkeypatch):
    """Флор уехал вслед за рынком — зачёркнутый эталон и дисконт на карточке
    обновляются (бот показывал 46, а на маркете флор уже 45)."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fresh_floors():
        return {
            "Mad Pumpkin": {
                "market_floors": {"getgems": 14.0, "portals": 13.99},
                "floor": 13.6,
            },
        }

    monkeypatch.setattr(market, "get_floors", fresh_floors)

    # Сверяем обе сделки по общему рыночному минимуму.
    await _insert_signal(
        db, "https://getgems.io/nft/0:aaa", 12.0,
        source="getgems", floor_basis="collection", gift="Mad Pumpkin", floor=15.0,
    )
    # Даже при неизменной цене на площадке.
    await _insert_signal(
        db, "https://getgems.io/nft/0:bbb", 12.0,
        source="getgems", floor_basis="collection", gift="Mad Pumpkin", floor=14.0,
    )
    assert await engine.verify_feed() == 0

    from sqlalchemy import select

    async with db.session() as session:
        left = {
            s.marketplace_url: s
            for s in (await session.execute(select(SnipeSignal))).scalars()
        }
    refreshed = left["https://getgems.io/nft/0:aaa"]
    assert refreshed.floor_price == 13.6
    assert refreshed.discount_pct == 11.8
    assert refreshed.net_profit_ton == 0.84
    second = left["https://getgems.io/nft/0:bbb"]
    assert second.floor_price == 13.6
    assert second.discount_pct == 11.8


async def test_verify_feed_keeps_rows_on_network_failure(tmp_path, db, monkeypatch):
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    await _insert_signal(db, f"https://t.me/portals_market_bot/market?startapp=gift_{U1}", 52.0)

    async def broken(item_id: str):
        return None  # API недоступен

    monkeypatch.setattr(market, "fetch_portals_item", broken)
    assert await engine.verify_feed() == 0

    from sqlalchemy import func, select

    async with db.session() as session:
        count = (await session.execute(select(func.count(SnipeSignal.id)))).scalar_one()
    assert count == 1  # наугад ничего не удаляем


async def test_verify_feed_removes_deal_above_current_floor(tmp_path, db, monkeypatch):
    """Рынок уехал вниз: сделка, пойманная ниже старого флора, выше нового — удаляется."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fallen_floors():
        return {
            "Mad Pumpkin": {
                "market_floors": {"getgems": 14.0, "portals": 13.99},
                "floor": 13.6,
            },
        }

    monkeypatch.setattr(market, "get_floors", fallen_floors)

    # ловили при флоре 30, рынок упал до 14: 25 TON выше нового флора — мусор
    await _insert_signal(
        db, "https://getgems.io/nft/0:aaa", 25.0,
        source="getgems", floor_basis="collection", gift="Mad Pumpkin", floor=30.0,
    )
    # свежая сделка ниже текущего флора — остаётся
    await _insert_signal(
        db, "https://getgems.io/nft/0:bbb", 12.0,
        source="getgems", floor_basis="collection", gift="Mad Pumpkin", floor=14.0,
    )
    # модельный базис перепроверяется тем же reference_price: эталон упал
    # до 14 (увиденные аски), карточка «-45%» — фейк вроде Yellow Hug
    await _insert_signal(
        db, "https://getgems.io/nft/0:ccc", 25.0,
        source="getgems", floor_basis="model:Yellow Hug", gift="Mad Pumpkin", floor=30.0,
    )
    # по этому подарку флоров нет — вслепую модельную карточку не трогаем
    await _insert_signal(
        db, "https://getgems.io/nft/0:ddd", 7500.0,
        source="getgems", floor_basis="model:Yellow Hug", gift="Plush Pepe", floor=25498.98,
    )

    removed = await engine.verify_feed()
    assert removed == 2

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert sorted(s.deal_price for s in left) == [12.0, 7500.0]


async def test_verify_feed_keeps_deal_when_floors_unavailable(tmp_path, db, monkeypatch):
    """Флоры не получились — сверка с рынком молчит, вслепую не удаляем."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def broken_floors():
        raise RuntimeError("floors api down")

    monkeypatch.setattr(market, "get_floors", broken_floors)

    await _insert_signal(
        db, "https://getgems.io/nft/0:aaa", 25.0,
        source="getgems", floor_basis="collection", gift="Mad Pumpkin", floor=30.0,
    )
    assert await engine.verify_feed() == 0

    from sqlalchemy import func, select

    async with db.session() as session:
        count = (await session.execute(select(func.count(SnipeSignal.id)))).scalar_one()
    assert count == 1


async def test_verify_feed_removes_sold_getgems_deal(tmp_path, db, monkeypatch):
    """Getgems-лот куплен/снят (sale-объект исчез) — карточка удаляется."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_item(addr: str):
        # TonAPI: sale-объекта нет = лота нет на продаже
        return {} if addr == "EQ sold" else None

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://getgems.io/nft/EQsold", 52.0,
        source="getgems", item_address="EQ sold",
    )
    assert await engine.verify_feed() == 1

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert left == []


async def test_verify_feed_removes_getgems_auction(tmp_path, db, monkeypatch):
    """Лот конвертирован в аукцион — цена в sale это ставка, не сделка."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_item(addr: str):
        return {"sale": {"type": "AuctionSale", "price": {"value": 52_000_000_000}}}

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://getgems.io/nft/EQa", 52.0,
        source="getgems", item_address="EQa",
    )
    assert await engine.verify_feed() == 1


async def test_verify_feed_removes_getgems_price_drift(tmp_path, db, monkeypatch):
    """Продавец поднял цену за допуск — карточка со старой ценой врёт."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_item(addr: str):
        return {"sale": {"type": "Sale", "price": {"value": 150_000_000_000}}}

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://getgems.io/nft/EQb", 52.0,
        source="getgems", item_address="EQb",
    )
    assert await engine.verify_feed() == 1


async def test_verify_feed_keeps_live_getgems_deal(tmp_path, db, monkeypatch):
    """Лот стоит на продаже по той же цене — карточка остаётся."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def fake_item(addr: str):
        return {"sale": {"type": "Sale", "price": {"value": 52_200_000_000}}}

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://getgems.io/nft/EQc", 52.0,
        source="getgems", item_address="EQc",
    )
    # у карточки без item_address адрес берётся из ссылки — тоже живая:
    # TonAPI отвечает тем же fake_item, карточка остаётся
    await _insert_signal(
        db, "https://getgems.io/nft/EQd", 52.0,
        source="getgems", item_address=None,
    )
    assert await engine.verify_feed() == 0

    from sqlalchemy import func, select

    async with db.session() as session:
        count = (await session.execute(select(func.count(SnipeSignal.id)))).scalar_one()
    assert count == 2


# ---------------------------------------------------------------------------
# Зомби-карточки: окно перепроверки = весь срок хранения (было 48 часов)
# ---------------------------------------------------------------------------

BDAY_ADDR = "EQA8hbIQvFP7ps8UsdfJ8NrGijX29lkPsmMH6LY2yr1gUcgo"
BDAY_URL = f"https://getgems.io/nft/{BDAY_ADDR}"


async def test_verify_feed_removes_zombie_auction_older_than_window(tmp_path, db, monkeypatch):
    """B-Day Candle #247205 (прод 18.11.2026): Getgems-аукцион с end_time
    2025-12-08, карточке 6 дней, item_address пустой. Должна удалиться:
    окно перепроверки = retention, адрес берётся из marketplace_url,
    контракт подтверждает «ставки не принимаются»."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    calls: list[str] = []

    async def fake_item(addr: str):
        calls.append(addr)
        return {"sale": {"address": "0:17df9aec", "price": {"value": 3_000_000_000}}}

    async def auction_dead(sale_addr: str):
        return {
            "accepting_bids": False,
            "last_bid_ton": 3.0,
            "min_bid_ton": 1.0,
            "end_time": 1765220926,
        }

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    monkeypatch.setattr(market, "getgems_auction_state", auction_dead)
    await _insert_signal(
        db, BDAY_URL, 3.0,
        source="getgems", floor_basis="collection", gift="B-Day Candle", floor=5.0,
        item_address=None, created_days_ago=6.0, is_auction=True,
    )

    assert await engine.verify_feed() == 1
    # Адрес достали из ссылки: у старых аукционов item_address пустой.
    assert calls == [BDAY_ADDR]

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert left == []


async def test_verify_feed_removes_sold_getgems_deal_after_48h(db, tmp_path, monkeypatch):
    """Проданный фикс-лот старше 48 часов тоже чистится: окно = retention."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def fake_item(addr: str):
        return {}  # sale-объекта нет: продан/снят

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://getgems.io/nft/EQsold", 52.0,
        source="getgems", item_address="EQ sold", created_days_ago=5.0,
    )
    assert await engine.verify_feed() == 1

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert left == []


async def test_verify_feed_rotation_batch_covers_all(tmp_path, db, monkeypatch):
    """cap=2 при трёх сигналах: первый проход берёт двух старейших,
    второй — оставшийся; никто не отрезается limit'ом «свежих»."""
    settings = make_settings(
        tmp_path,
        FEED_VERIFY_PRICE_TOLERANCE=0.05,
        FEED_VERIFY_INTERVAL_SEC=600,
        FEED_VERIFY_MAX_PER_PASS=2,
    )
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    calls: list[str] = []

    async def fake_item(addr: str):
        calls.append(addr)
        return {}  # все сняты с продажи — все должны быть удалены за 2 прохода

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    for suffix, days in (("a", 6.0), ("b", 5.0), ("c", 4.0)):
        await _insert_signal(
            db, f"https://getgems.io/nft/EQ{suffix}", 52.0,
            source="getgems", gift=f"Gift {suffix.upper()}", floor=53.59,
            item_address=f"EQ{suffix}", created_days_ago=days,
        )

    assert await engine.verify_feed() == 2  # только два старейших за проход
    assert len(calls) == 2
    assert await engine.verify_feed() == 1  # третий не потерялся
    assert len(calls) == 3

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert left == []


async def test_verify_feed_skips_signal_without_any_address(tmp_path, db, monkeypatch):
    """Адрес не достался ни из item_address, ни из ссылки — карточку не трогаем."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def fake_item(addr: str):
        raise AssertionError("fetch_tonapi_item не должен вызываться без адреса")

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    await _insert_signal(
        db, "https://example.com/no-nft-address", 52.0,
        source="getgems", item_address=None, created_days_ago=6.0,
    )
    assert await engine.verify_feed() == 0

    from sqlalchemy import func, select

    async with db.session() as session:
        count = (await session.execute(select(func.count(SnipeSignal.id)))).scalar_one()
    assert count == 1


# ---------------------------------------------------------------------------
# Fragment-аукцион: карточка живёт по ЖИВОЙ ставке (2026-11-25 — «2.0» в ленте
# против 59 TON на странице лота)
# ---------------------------------------------------------------------------

def test_fragment_page_bid_parsed(tmp_path):
    """Highest Bid — первое значение таблицы Highest Bid / Bid Step / Minimum Bid."""
    market = MarketAPI(_mk_settings(tmp_path))
    html = (
        '<table class="table tm-table tm-table-fixed"><thead><tr>'
        '<th>Highest Bid</th><th>Bid Step</th><th>Minimum Bid</th></tr></thead>'
        '<tbody><tr>'
        '<td><div class="table-cell"><div class="table-cell-value tm-value icon-before icon-ton">59</div>'
        '<div class="table-cell-desc">~ $55.10</div></div></td>'
        '<td><div class="table-cell"><div class="table-cell-value tm-value icon-before icon-ton">3</div></div></td>'
        '<td><div class="table-cell"><div class="table-cell-value tm-value icon-before icon-ton">62</div></div></td>'
        '</tr></tbody></table>'
    )
    assert market._parse_fragment_page_bid(html) == 59.0
    # без таблицы ставок — не гадаем
    assert market._parse_fragment_page_bid("<html>no bids</html>") is None


async def test_verify_feed_reprices_fragment_auction_on_bid(tmp_path, db, monkeypatch):
    """Ставку перебили 2.0 -> 59: карточка пересчитывается, а не висит старой."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def auction_state(_url: str):
        return "auction"

    async def live_bid(_url: str):
        return 59.0

    monkeypatch.setattr(market, "fetch_fragment_item_state", auction_state)
    monkeypatch.setattr(market, "fetch_fragment_item_bid", live_bid)
    await _insert_signal(
        db, "https://fragment.com/gift/astralshard-4430", 2.0,
        source="fragment", gift="Astral Shard", floor=132.57,
        is_auction=True, auction_end_ts=time.time() + 3600, created_days_ago=5.0,
    )

    assert await engine.verify_feed() == 0  # ничего не удаляем — ставка ещё ниже флора
    rows = await db.signals_for_verification("fragment", hours=24 * 7)
    assert len(rows) == 1
    assert rows[0].deal_price == 59.0
    assert rows[0].discount_pct == 55.5  # (132.57 - 59) / 132.57


async def test_verify_feed_removes_fragment_auction_when_bid_above_floor(
    tmp_path, db, monkeypatch
):
    """Ставка перебила эталон — карточка больше не сделка, удаляется."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def auction_state(_url: str):
        return "auction"

    async def live_bid(_url: str):
        return 59.0

    monkeypatch.setattr(market, "fetch_fragment_item_state", auction_state)
    monkeypatch.setattr(market, "fetch_fragment_item_bid", live_bid)
    await _insert_signal(
        db, "https://fragment.com/gift/astralshard-4430", 2.0,
        source="fragment", gift="Astral Shard", floor=50.0,
        is_auction=True, auction_end_ts=time.time() + 3600, created_days_ago=5.0,
    )

    assert await engine.verify_feed() == 1
    assert await db.signals_for_verification("fragment", hours=24 * 7) == []


async def test_verify_feed_keeps_getgems_when_fetch_fails(tmp_path, db, monkeypatch):
    """TonAPI недоступен — вслепую getgems-карточки не удаляем."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)

    async def broken(addr: str):
        return None

    monkeypatch.setattr(market, "fetch_tonapi_item", broken)
    await _insert_signal(
        db, "https://getgems.io/nft/EQe", 52.0,
        source="getgems", item_address="EQe",
    )
    assert await engine.verify_feed() == 0


async def test_tonapi_auction_interface_dropped(tmp_path):
    """TonAPI больше не отдает sale.type — аукцион опознаём по интерфейсу
    sale-контракта (nft_auction_v1 против nft_sale_getgems_v3/v4)."""
    market = MarketAPI(_mk_settings(tmp_path))

    async def fake_bulk(self, client, addresses):
        return {
            "0:aaa": ["nft_auction_v1"],          # аукцион под видом фикса
            "0:bbb": ["nft_sale_getgems_v3"],     # честный фикс
            "0:ccc": ["nft_sale_getgems_v4"],     # честный фикс
        }

    market._bulk_sale_interfaces = fake_bulk.__get__(market, type(market))
    items = [
        {"address": "0:i1", "sale": {"address": "0:aaa", "price": {"value": "2600000000"}}},
        {"address": "0:i2", "sale": {"address": "0:bbb", "price": {"value": "50000000000"}}},
        {"address": "0:i3", "sale": {"address": "0:ccc", "price": {"value": "250000000000"}}},
        {"address": "0:i4", "sale": {}},  # без адреса — не проверить, не режем
        {"address": "0:i5"},              # без sale — мимо фильтра
    ]
    fixed, auctions = await market._split_auction_sales(None, items)  # client не нужен: _bulk заменён
    # Аукцион больше не выбрасывается, а уходит в отдельный поток алертов.
    assert [it["address"] for it in fixed] == ["0:i2", "0:i3", "0:i4", "0:i5"]
    assert [it["address"] for it in auctions] == ["0:i1"]


async def test_tonapi_bulk_failure_fail_open(tmp_path):
    """Сбой _bulk — фильтр ничего не режет (лента не опустошается)."""
    market = MarketAPI(_mk_settings(tmp_path))

    async def broken(self, client, addresses):
        return None

    market._bulk_sale_interfaces = broken.__get__(market, type(market))
    items = [{"address": "0:i1", "sale": {"address": "0:aaa", "price": {"value": "1"}}}]
    fixed, auctions = await market._split_auction_sales(None, items)
    assert [it["address"] for it in fixed] == ["0:i1"]
    assert auctions == []


async def test_verify_feed_removes_auction_contract(tmp_path, db, monkeypatch):
    """Пойманная «сделка» оказалась ставкой аукциона (sale.type пуст) —
    контракт nft_auction_v1 выдаёт: карточка удаляется."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def fake_item(addr: str):
        return {"sale": {"address": "0:auction1", "price": {"value": 2_600_000_000}}}

    async def auction_yes(sale_addr: str):
        return True

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    monkeypatch.setattr(market, "is_auction_sale", auction_yes)
    await _insert_signal(
        db, "https://getgems.io/nft/EQauc", 2.6,
        source="getgems", item_address="EQauc",
    )
    assert await engine.verify_feed() == 1

    from sqlalchemy import select

    async with db.session() as session:
        left = list((await session.execute(select(SnipeSignal))).scalars())
    assert left == []


async def test_verify_feed_keeps_when_interface_unknown(tmp_path, db, monkeypatch):
    """Интерфейс не узнали (сеть/лимиты) — карточку вслепую не удаляем."""
    settings = _mk_settings(tmp_path)
    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)

    async def fake_item(addr: str):
        return {"sale": {"address": "0:x", "price": {"value": 52_000_000_000}}}

    async def unknown(sale_addr: str):
        return None

    monkeypatch.setattr(market, "fetch_tonapi_item", fake_item)
    monkeypatch.setattr(market, "is_auction_sale", unknown)
    await _insert_signal(
        db, "https://getgems.io/nft/EQx", 52.0,
        source="getgems", item_address="EQx",
    )
    assert await engine.verify_feed() == 0

    from sqlalchemy import func, select

    async with db.session() as session:
        count = (await session.execute(select(func.count(SnipeSignal.id)))).scalar_one()
    assert count == 1


async def test_feed_excludes_ended_auction_without_background_cleanup(db, settings):
    from api.routes.gifts import query_feed

    for n, end in enumerate((time.time() - 10, time.time() + 600, None)):
        await _insert_signal(db, f"https://fragment.com/gift/icecream-{n}", 10,
                             source="fragment", is_auction=True, auction_end_ts=end)
    for kind in (None, "auction"):
        rows = await query_feed(db, settings, kind=kind)
        assert len(rows) == 2
        assert all(s.auction_end_ts is None or s.auction_end_ts > time.time() for s in rows)


async def test_mrkt_bid_must_be_fresh_and_profitable(db, settings, monkeypatch):
    from api.routes.gifts import query_feed
    from unittest.mock import AsyncMock

    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)
    url = "https://getgems.io/nft/item"
    await _insert_signal(db, url, 10, source="getgems", floor_basis="mrkt_bid", floor=20)
    bids = {"Sharp Tongue": {"price": 14.0}}
    monkeypatch.setattr(market, "_mrkt_top_bids", AsyncMock(return_value=bids))
    assert not await query_feed(db, settings, market=market)
    assert await engine.verify_feed() == 0
    row, = await query_feed(db, settings, market=market)
    assert row.floor_price == 14.0 and row.discount_pct == 28.6
    assert row.net_profit_ton == 3.22
    bids.clear()
    assert not await query_feed(db, settings, market=market)
    assert await engine.verify_feed() == 1
    await _insert_signal(db, url, 10, source="getgems", floor_basis="mrkt_bid", floor=20)
    bids["Sharp Tongue"] = {"price": 10.1}
    assert await engine.verify_feed() == 1


async def test_seen_cache_tracks_pruning_and_confirmed_delisting(db, settings, monkeypatch):
    from sqlalchemy import update
    from unittest.mock import AsyncMock
    from bot.models import SeenLot

    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)
    url = f"https://t.me/portals_market_bot/market?startapp=gift_{U1}"
    assert await engine._claim_lot(url)
    assert not await engine._claim_lot(url)
    async with db.session() as session:
        await session.execute(update(SeenLot).values(seen_at=datetime.utcnow() - timedelta(days=10)))
    assert await db.prune_seen_lots(7) == 1
    assert await engine._claim_lot(url)
    await _insert_signal(db, url, 12)
    from bot.services.market_api import Lot
    market._portals_cache = [Lot("Sharp Tongue", "#6344", 12, url, source="portals")]
    monkeypatch.setattr(market, "fetch_portals_item", AsyncMock(return_value={"status": "sold"}))
    assert await engine.verify_feed() == 1
    assert market._portals_cache == []
    assert await engine._claim_lot(url)
    assert not await engine._claim_lot(url)


async def test_getgems_deadline_and_extension_survive_unchanged_bid(db, settings, monkeypatch):
    from api.routes.gifts import query_feed
    from unittest.mock import AsyncMock

    market = MarketAPI(settings)
    engine = SniperEngine(market, db, Notifier(settings), settings)
    await _no_floors(monkeypatch, market)
    await _insert_signal(db, "https://getgems.io/nft/EQabc", 12, source="getgems", is_auction=True)
    monkeypatch.setattr(market, "fetch_tonapi_item",
                        AsyncMock(return_value={"sale": {"address": "EQsale"}}))
    for hours in (1, 2):
        end = int(time.time() + 3600 * hours)
        monkeypatch.setattr(market, "getgems_auction_state", AsyncMock(return_value={
            "accepting_bids": True, "last_bid_ton": 12, "end_time": end,
        }))
        assert await engine.verify_feed() == 0
        row, = await query_feed(db, settings, kind="auction")
        assert row.auction_end_ts == end
