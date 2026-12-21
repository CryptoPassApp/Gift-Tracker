"""Асинхронная база данных: SQLAlchemy 2.0 + aiosqlite (режим WAL).

Здесь же живут общие CRUD-хелперы (upsert пользователя, активация PRO),
используемые и ботом, и FastAPI.
"""
from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import AsyncIterator

from sqlalchemy import delete, event, func, or_, select, update
from sqlalchemy.orm import aliased
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from bot.config import Settings, get_settings
from bot.models import Alert, Base, CryptoPayment, FloorSnapshot, Payment, PushLog, ReferralReward, SeenLot, SnipeSignal, User

logger = logging.getLogger(__name__)


def create_engine_from_settings(settings: Settings | None = None) -> AsyncEngine:
    """Создает async-engine и вешает PRAGMA на каждое соединение SQLite."""
    settings = settings or get_settings()
    engine = create_async_engine(settings.DATABASE_URL, echo=False, future=True)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    return engine


async def init_db(engine: AsyncEngine) -> None:
    """Создает все таблицы, если их еще нет, и докатывает новые колонки.

    ``create_all`` не изменяет уже существующие таблицы, поэтому для
    свежих полей (image_url, item_address у snipe_signals) выполняется
    легковесная миграция через ALTER TABLE — SQLite ее поддерживает.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_patch_schema)
    logger.info("Database initialized (tables ensured)")


def _patch_schema(sync_connection) -> None:  # noqa: ANN001 — sqlalchemy callback
    """Добавляет отсутствующие колонки и чинит старые имена подарков."""
    from sqlalchemy import inspect, text

    inspector = inspect(sync_connection)
    migrations: dict[str, dict[str, str]] = {
        "snipe_signals": {
            "image_url": "ALTER TABLE snipe_signals ADD COLUMN image_url VARCHAR(512)",
            "item_address": "ALTER TABLE snipe_signals ADD COLUMN item_address VARCHAR(72)",
            "source": "ALTER TABLE snipe_signals ADD COLUMN source VARCHAR(16) DEFAULT 'getgems' NOT NULL",
            "model": "ALTER TABLE snipe_signals ADD COLUMN model VARCHAR(64)",
            "backdrop": "ALTER TABLE snipe_signals ADD COLUMN backdrop VARCHAR(64)",
            "symbol": "ALTER TABLE snipe_signals ADD COLUMN symbol VARCHAR(64)",
            "floor_basis": "ALTER TABLE snipe_signals ADD COLUMN floor_basis VARCHAR(96)",
            "model_others": "ALTER TABLE snipe_signals ADD COLUMN model_others INTEGER",
            "floor_sources": "ALTER TABLE snipe_signals ADD COLUMN floor_sources TEXT",
            "is_auction": "ALTER TABLE snipe_signals ADD COLUMN is_auction INTEGER DEFAULT 0 NOT NULL",
            "auction_end_ts": "ALTER TABLE snipe_signals ADD COLUMN auction_end_ts REAL",
        },
        "users": {
            "min_discount": "ALTER TABLE users ADD COLUMN min_discount REAL DEFAULT 0 NOT NULL",
            "referred_by": "ALTER TABLE users ADD COLUMN referred_by INTEGER",
            "referral_code": "ALTER TABLE users ADD COLUMN referral_code VARCHAR(16)",
            "is_banned": "ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0 NOT NULL",
            "ban_reason": "ALTER TABLE users ADD COLUMN ban_reason VARCHAR(256)",
        },
    }
    for table, columns in migrations.items():
        if not inspector.has_table(table):
            continue  # таблицу только что создал create_all со всеми колонками
        existing = {column["name"] for column in inspector.get_columns(table)}
        for column, ddl in columns.items():
            if column not in existing:
                sync_connection.execute(text(ddl))
                logger.info("Migrated %s: added column %s", table, column)

    # Персональные реферальные коды: UNIQUE-индекс (несколько NULL не конфликтуют).
    if inspector.has_table("users") and "referral_code" in {
        column["name"] for column in inspector.get_columns("users")
    }:
        sync_connection.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_referral_code ON users (referral_code)")
        )

    _rename_legacy_gifts(sync_connection)
    _migrate_getgems_urls(sync_connection)
    _purge_fake_model_signals(sync_connection)


def _purge_fake_model_signals(sync_connection) -> None:  # noqa: ANN001 — sqlalchemy callback
    """Удаляет фейковые сигналы, рассчитанные по неликвидным ценам моделей из датасета.

    Только базис ``model:`` (датасет). Снайпер-лоты ``model_floor:`` считаны
    с живых асков маркета и в чистку не попадают.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(sync_connection)
    if not inspector.has_table("snipe_signals"):
        return

    result = sync_connection.execute(
        text(
            "DELETE FROM snipe_signals WHERE floor_basis LIKE 'model:%' AND gift_name != 'Plush Pepe'"
        )
    )
    if result.rowcount:
        logger.info("Purged %d fake model signals from database", result.rowcount)


def _migrate_getgems_urls(sync_connection) -> None:  # noqa: ANN001 — sqlalchemy callback
    """Нормализует адреса Getgems (0:hex -> EQ...) в сохраненных сигналах."""
    from sqlalchemy import inspect, text

    from bot.services.market_api import friendly_address

    inspector = inspect(sync_connection)
    if not inspector.has_table("snipe_signals"):
        return

    cursor = sync_connection.execute(
        text(
            "SELECT id, marketplace_url, item_address FROM snipe_signals "
            "WHERE source = 'getgems' AND (marketplace_url LIKE '%0:%' OR item_address LIKE '0:%')"
        )
    )
    rows = cursor.fetchall()
    updated = 0
    for row_id, m_url, i_addr in rows:
        new_url = m_url
        if m_url and "getgems.io/nft/" in m_url:
            base = m_url.split("?")[0]
            prefix, _, addr = base.partition("getgems.io/nft/")
            if addr and ":" in addr:
                new_url = f"{prefix}getgems.io/nft/{friendly_address(addr)}"
        new_addr = friendly_address(i_addr) if (i_addr and ":" in i_addr) else i_addr
        if new_url != m_url or new_addr != i_addr:
            sync_connection.execute(
                text("UPDATE snipe_signals SET marketplace_url = :url, item_address = :addr WHERE id = :id"),
                {"url": new_url, "addr": new_addr, "id": row_id},
            )
            updated += 1
    if updated:
        logger.info("Migrated %d Getgems signals to user-friendly EQ format", updated)


def _rename_legacy_gifts(sync_connection) -> None:  # noqa: ANN001 — sqlalchemy callback
    """Переводит выдуманные имена подарков (Magic Hat, ...) на канонические.

    Раньше пресеты назывались алиасами, которых нет у Telegram: алерты и
    история сигналов хранят именно их. Без миграции пользовательские алерты
    перестали бы срабатывать после перехода на реальные имена.
    """
    from sqlalchemy import inspect, text

    from bot.services.market_api import LEGACY_GIFT_ALIASES

    inspector = inspect(sync_connection)
    for table in ("alerts", "snipe_signals"):
        if not inspector.has_table(table):
            continue
        for old_name, new_name in LEGACY_GIFT_ALIASES.items():
            result = sync_connection.execute(
                text(f"UPDATE {table} SET gift_name = :new WHERE gift_name = :old"),
                {"new": new_name, "old": old_name},
            )
            if result.rowcount:
                logger.info(
                    "Migrated %s: gift_name %r -> %r (%d rows)",
                    table,
                    old_name,
                    new_name,
                    result.rowcount,
                )


def _ensure_sqlite_dir(url: str) -> None:
    """Создает родительский каталог файла SQLite, если его нет.

    SQLite не умеет создавать каталоги сам — без этого локальный запуск
    (вне Docker, где каталог создает Dockerfile) падает с
    'unable to open database file'.
    """
    prefix = "sqlite+aiosqlite:///"
    if not url.startswith(prefix):
        return
    raw_path = url[len(prefix):]
    if not raw_path or raw_path.startswith(":memory:"):
        return
    # Отрезаем query-параметры (?charset=...&echo=...).
    path_part = raw_path.split("?", 1)[0]
    if not path_part:
        return
    db_path = Path(path_part)
    if db_path.parent and str(db_path.parent) not in ("", "."):
        db_path.parent.mkdir(parents=True, exist_ok=True)


class Database:
    """Фасад над движком и фабрикой сессий — один экземпляр на процесс."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        _ensure_sqlite_dir(self.settings.DATABASE_URL)
        self.engine: AsyncEngine = create_engine_from_settings(self.settings)
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession
        )
        # Время последнего снимка флоров (прореживаем запись в floor_snapshots).
        self._last_floor_snapshot_at: datetime | None = None
        self.seen_revision = 0

    async def init(self) -> None:
        await init_db(self.engine)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def dispose(self) -> None:
        await self.engine.dispose()

    # ------------------------------------------------------------------
    # Дедупликация лотов (переживает рестарт процесса)
    # ------------------------------------------------------------------
    async def claim_seen_lot(self, url: str) -> bool:
        """Атомарно «застолбить» лот.

        Возвращает ``True`` только первому вызову для данного URL:
        ``INSERT ... ON CONFLICT DO NOTHING`` в SQLite. Благодаря этому
        после рестарта бот не пушит те же лоты повторно.
        """
        async with self.session() as session:
            stmt = (
                sqlite_insert(SeenLot)
                .values(url=url, seen_at=datetime.utcnow())
                .on_conflict_do_nothing(index_elements=["url"])
            )
            result = await session.execute(stmt)
            return bool(result.rowcount)

    async def prune_seen_lots(self, retention_days: int | None = None) -> int:
        """Удаляет отметки старше срока хранения; возвращает число строк."""
        days = self.settings.SEEN_LOTS_RETENTION_DAYS if retention_days is None else retention_days
        if days <= 0:
            return 0
        cutoff = datetime.utcnow() - timedelta(days=days)
        async with self.session() as session:
            # Пока карточка в ленте, повторная публикация того же URL не нужна.
            active = select(SnipeSignal.id).where(SnipeSignal.marketplace_url == SeenLot.url).exists()
            result = await session.execute(delete(SeenLot).where(SeenLot.seen_at < cutoff, ~active))
            pruned_seen = int(result.rowcount or 0)
        if pruned_seen:
            self.seen_revision += 1
        # Журнал пушей держим 3 дня: хватит для кулдауна (30 мин) и
        # часового потолка, таблица не растёт бесконечно.
        push_cutoff = datetime.utcnow() - timedelta(days=3)
        async with self.session() as session:
            result = await session.execute(delete(PushLog).where(PushLog.created_at < push_cutoff))
            pruned_push = int(result.rowcount or 0)
        return pruned_seen + pruned_push

    # ------------------------------------------------------------------
    # Анти-спам пушей (переживает рестарты)
    # ------------------------------------------------------------------
    async def push_gift_last_at(self, gift_name: str) -> datetime | None:
        """Время последнего HOT-пуша по подарку (None — ещё не пушлся)."""
        async with self.session() as session:
            row = (
                await session.execute(
                    select(PushLog.created_at)
                    .where(PushLog.gift_name == gift_name)
                    .order_by(PushLog.created_at.desc(), PushLog.id.desc())
                    .limit(1)
                )
            ).first()
        return row[0] if row else None

    async def push_count_since(self, since: datetime) -> int:
        """Сколько HOT-пушей ушло с момента ``since`` (часовой потолок)."""
        async with self.session() as session:
            row = (
                await session.execute(
                    select(func.count(PushLog.id)).where(PushLog.created_at >= since)
                )
            ).first()
        return int(row[0] or 0)

    async def record_push(self, gift_name: str) -> None:
        """Фиксирует HOT-пуш в журнале."""
        async with self.session() as session:
            session.add(PushLog(gift_name=gift_name))

    async def last_hot_signal_created_at(self) -> datetime | None:
        """Время самой свежей HOT-сделки в ленте (дисконт >= 30%).

        Для стартового прейма push_log: пока бот был выключен, лента
        копила HOT-лоты — первый скан после включения не должен
        перепушить их пачкой.
        """
        async with self.session() as session:
            row = (
                await session.execute(
                    select(SnipeSignal.created_at)
                    .where(SnipeSignal.discount_pct >= 30.0)
                    .order_by(SnipeSignal.created_at.desc(), SnipeSignal.id.desc())
                    .limit(1)
                )
            ).first()
        return row[0] if row else None

    # ------------------------------------------------------------------
    # История флоров (изменение за 24ч)
    # ------------------------------------------------------------------
    async def record_floor_snapshot(
        self, floors: dict[str, float], min_interval_sec: float = 1800.0
    ) -> int:
        """Пишет срез флоров, если с прошлого прошло не меньше интервала."""
        values = {name: float(floor) for name, floor in floors.items() if floor and floor > 0}
        if not values:
            return 0
        now = datetime.utcnow()
        if self._last_floor_snapshot_at is not None:
            elapsed = (now - self._last_floor_snapshot_at).total_seconds()
            if elapsed < min_interval_sec:
                return 0
        self._last_floor_snapshot_at = now
        async with self.session() as session:
            session.add_all(
                FloorSnapshot(gift_name=name, floor=floor, created_at=now)
                for name, floor in values.items()
            )
        return len(values)

    async def floor_changes(
        self,
        current: dict[str, float],
        *,
        window_hours: float = 24.0,
        min_age_hours: float = 20.0,
    ) -> dict[str, float | None]:
        """Изменение флора за окно в % относительно самого старого снимка.

        Возвращает ``None``, если история короче ``min_age_hours``: показывать
        «▲ 0.0%» на данных пятиминутной давности — это выдумка, а не анализ.
        """
        now = datetime.utcnow()
        cutoff = now - timedelta(hours=window_hours)
        min_age = now - timedelta(hours=min_age_hours)
        async with self.session() as session:
            rows = (
                await session.execute(
                    select(
                        FloorSnapshot.gift_name,
                        FloorSnapshot.floor,
                        FloorSnapshot.created_at,
                    )
                    .where(FloorSnapshot.created_at >= cutoff)
                    .order_by(FloorSnapshot.created_at.asc())
                )
            ).all()

        oldest: dict[str, tuple[float, datetime]] = {}
        for gift_name, floor, created_at in rows:
            oldest.setdefault(gift_name, (float(floor), created_at))

        result: dict[str, float | None] = {}
        for name, value in current.items():
            base = oldest.get(name)
            if base is None or base[1] > min_age or base[0] <= 0:
                result[name] = None
                continue
            result[name] = round((value - base[0]) / base[0] * 100, 1)
        return result

    async def prune_floor_snapshots(self, retention_days: int = 7) -> int:
        """Удаляет снимки старше срока хранения; возвращает число строк."""
        if retention_days <= 0:
            return 0
        cutoff = datetime.utcnow() - timedelta(days=retention_days)
        async with self.session() as session:
            result = await session.execute(
                delete(FloorSnapshot).where(FloorSnapshot.created_at < cutoff)
            )
            return int(result.rowcount or 0)

    async def feed_stats(self, retention_hours: int = 168) -> dict[str, object]:
        """Честная телеметрия ленты для /api/health и «Проверить связь».

        ``total`` — все сделки в окне хранения, ``last_deal_min_ago`` — сколько
        минут назад появилась последняя (None, если лента пуста). Именно эти
        цифры отличают «сканер жив, но рынок без сделок» от «лента умерла».
        """
        from sqlalchemy import func

        cutoff = datetime.utcnow() - timedelta(hours=retention_hours)
        async with self.session() as session:
            total = (
                await session.execute(
                    select(func.count(SnipeSignal.id)).where(SnipeSignal.created_at >= cutoff)
                )
            ).scalar_one()
            last_created = (
                await session.execute(select(func.max(SnipeSignal.created_at)))
            ).scalar_one()
        last_deal_min_ago: float | None = None
        if last_created is not None:
            last_created_naive = (
                last_created.replace(tzinfo=None) if last_created.tzinfo else last_created
            )
            last_deal_min_ago = round(
                (datetime.utcnow() - last_created_naive).total_seconds() / 60, 1
            )
        return {
            "retention_hours": retention_hours,
            "total": int(total),
            "last_deal_min_ago": last_deal_min_ago,
        }

    async def signals_for_verification(
        self, source: str, hours: int = 48, *, oldest_first: bool = False
    ) -> list[SnipeSignal]:
        """Сигналы источника для перепроверки за окно ``hours``.

        ``oldest_first`` — старейшие первыми: перепроверка ленты берет их
        ротационными батчами, и без этого зомби-лот из 2025-го отрезался бы
        limit'ом «свежих 200» и проверялся бы в последнюю очередь.
        """
        cutoff = datetime.utcnow() - timedelta(hours=hours)
        order = SnipeSignal.created_at.asc() if oldest_first else SnipeSignal.created_at.desc()
        async with self.session() as session:
            result = await session.execute(
                select(SnipeSignal)
                .where(SnipeSignal.source == source, SnipeSignal.created_at >= cutoff)
                .order_by(order, SnipeSignal.id.asc() if oldest_first else SnipeSignal.id.desc())
                .limit(200)
            )
            rows = list(result.scalars().all())
            for row in rows:
                session.expunge(row)
            return rows

    async def delete_snipe_signal(self, signal_id: int, *, release_url: bool = False) -> bool:
        """Удаляет запись ленты (лот изменился/продан); True если удалена."""
        async with self.session() as session:
            signal = await session.get(SnipeSignal, signal_id)
            if signal is None:
                return False
            await session.delete(signal)
            if release_url:
                await session.execute(delete(SeenLot).where(SeenLot.url == signal.marketplace_url))
        return True

    async def update_auction_end(self, signal_id: int, end_ts: float) -> None:
        """Обновить дедлайн независимо от изменения ставки."""
        async with self.session() as session:
            await session.execute(
                update(SnipeSignal)
                .where(SnipeSignal.id == signal_id, SnipeSignal.is_auction.is_(True))
                .values(auction_end_ts=end_ts)
            )

    async def update_snipe_signal_pricing(
        self,
        signal_id: int,
        *,
        deal_price: float,
        discount_pct: float,
        net_profit_ton: float,
        floor_price: float | None = None,
        floor_sources: str | None = None,
    ) -> bool:
        """Обновляет цены карточки после живой перепроверки лота.

        Лот жив, но цена на маркете уехала (продавец снизил или чуть
        поднял): карточка должна показывать реальную цену, а не
        замороженную на момент скана. ``floor_price`` обновляется, когда
        уехал сам эталон (флор коллекции/модели); ``floor_sources`` — JSON
        якорей флора модели, каким он получился на сверке. True — строка найдена.
        """
        async with self.session() as session:
            signal = await session.get(SnipeSignal, signal_id)
            if signal is None:
                return False
            signal.deal_price = round(float(deal_price), 2)
            signal.discount_pct = round(float(discount_pct), 1)
            signal.net_profit_ton = round(float(net_profit_ton), 2)
            if floor_price is not None:
                signal.floor_price = round(float(floor_price), 2)
            if floor_sources is not None:
                signal.floor_sources = floor_sources
        return True

    async def prune_snipe_signals(self, retention_hours: int = 24) -> int:
        """Чистит ленту сделок (snipe_signals) старше срока хранения.

        Лента — «живая» витрина: сделки старше суток не имеют ценности,
        а таблица растет при каждом скане (иначе бесконечный рост).
        Дедупликация пушей живет в отдельной ``seen_lots`` и не страдает.
        """
        if retention_hours <= 0:
            return 0
        cutoff = datetime.utcnow() - timedelta(hours=retention_hours)
        async with self.session() as session:
            result = await session.execute(
                delete(SnipeSignal).where(SnipeSignal.created_at < cutoff)
            )
            deleted = int(result.rowcount or 0)
        if deleted:
            logger.info("Pruned %d snipe_signal(s) older than %dh", deleted, retention_hours)
        return deleted

    # ------------------------------------------------------------------
    # Жизненный цикл PRO
    # ------------------------------------------------------------------
    async def expire_pro_subscriptions(self, now: datetime | None = None) -> int:
        """Снимает ``is_pro`` у истекших подписок; возвращает число юзеров.

        Lifetime-подписки хранят дату 9999-12-31 и под условие не попадают.
        Ленивая проверка в ``get_or_create_user`` остается, но фоновая джоба
        гарантирует, что истекший PRO теряет права даже без визита в бота.
        """
        moment = now or datetime.utcnow()
        async with self.session() as session:
            result = await session.execute(
                update(User)
                .where(
                    User.is_pro.is_(True),
                    User.pro_expires_at.is_not(None),
                    User.pro_expires_at <= moment,
                )
                .values(is_pro=False)
            )
            expired = int(result.rowcount or 0)
        if expired:
            logger.info("Expired PRO subscriptions downgraded: %d", expired)
        return expired

    # ------------------------------------------------------------------
    # Крипто-платежи (Crypto Pay @CryptoBot)
    # ------------------------------------------------------------------
    async def create_crypto_invoice(
        self, invoice_id: int, user_id: int, plan: str, asset: str, amount: float
    ) -> bool:
        """Запоминает созданный инвойс; False — такой invoice_id уже есть."""
        async with self.session() as session:
            existing = await session.get(CryptoPayment, invoice_id)
            if existing is not None:
                return False
            session.add(
                CryptoPayment(
                    invoice_id=invoice_id,
                    user_id=user_id,
                    plan=plan,
                    asset=asset,
                    amount=amount,
                    status="active",
                )
            )
        return True

    @staticmethod
    async def mark_crypto_paid(session: AsyncSession, invoice_id: int) -> CryptoPayment | None:
        """Захватить активный счёт в той же транзакции, где начисляется PRO."""
        result = await session.execute(
            update(CryptoPayment)
            .where(CryptoPayment.invoice_id == invoice_id, CryptoPayment.status == "active")
            .values(status="paid", paid_at=datetime.utcnow())
        )
        if result.rowcount != 1:
            return None
        return await session.get(CryptoPayment, invoice_id)

    async def active_crypto_invoices(self) -> list[CryptoPayment]:
        """Все инвойсы в статусе ``active`` — кандидаты на перепроверку."""
        async with self.session() as session:
            result = await session.execute(
                select(CryptoPayment).where(CryptoPayment.status == "active")
            )
            return list(result.scalars().all())

    async def get_crypto_invoice(self, invoice_id: int) -> CryptoPayment | None:
        """Один инвойс по id (для кнопки «Я уже оплатил»)."""
        async with self.session() as session:
            return await session.get(CryptoPayment, invoice_id)

    async def user_by_id(self, user_id: int) -> User | None:
        """Пользователь по внутреннему id (нужен синхронизации платежей)."""
        async with self.session() as session:
            return await session.get(User, user_id)

    # ------------------------------------------------------------------
    # Обслуживание SQLite
    # ------------------------------------------------------------------
    async def checkpoint_wal(self, mode: str = "TRUNCATE") -> dict[str, int] | None:
        """Выполняет ``PRAGMA wal_checkpoint`` (по умолчанию с усечением WAL).

        Возвращает служебные счетчики SQLite ``busy/log/checkpointed``
        или ``None`` для не-SQLite баз. ``busy=1`` означает, что в момент
        вызова были активные читатели — следующий запуск повторит попытку.
        """
        normalized = (mode or "TRUNCATE").upper()
        if normalized not in _ALLOWED_CHECKPOINT_MODES:
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
        if not self.settings.DATABASE_URL.startswith("sqlite"):
            return None

        async with self.engine.begin() as conn:
            result = await conn.exec_driver_sql(f"PRAGMA wal_checkpoint({normalized})")
            row = result.fetchone()
        if row is None:
            return None
        return {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}


_ALLOWED_CHECKPOINT_MODES = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}


# ----------------------------------------------------------------------
# Общие CRUD-хелперы
# ----------------------------------------------------------------------

async def get_or_create_user(session: AsyncSession, tg_user: dict) -> User:
    """Находит пользователя по telegram_id или создает нового.

    ``tg_user`` — словарь из Telegram (from_user / initData payload):
    обязателен ключ ``id``, опциональны ``username`` и ``first_name``.
    """
    telegram_id = int(tg_user["id"])
    user = (
        await session.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()

    username = tg_user.get("username")
    first_name = tg_user.get("first_name")

    if user is None:
        user = User(
            telegram_id=telegram_id,
            username=username,
            first_name=first_name,
            is_pro=False,
        )
        session.add(user)
        await session.flush()
        logger.info("New user registered: %s (%s)", telegram_id, username or first_name or "")
    else:
        user.last_active_at = datetime.utcnow()
        # Обновляем displayName-поля, если пользователь сменил их в Telegram.
        if username is not None and user.username != username:
            user.username = username
        if first_name is not None and user.first_name != first_name:
            user.first_name = first_name

    # Автоматическое понижение истекшей PRO-подписки.
    if user.is_pro and user.pro_expires_at is not None and user.pro_expires_at <= datetime.utcnow():
        user.is_pro = False
        logger.info("PRO expired for user %s", telegram_id)

    return user


async def activate_pro(session: AsyncSession, user: User, plan: str, month_days: float = 30) -> None:
    """Активирует/продлевает PRO согласно тарифу."""
    now = datetime.utcnow()
    lifetime = plan == "pro_lifetime"

    if lifetime:
        user.is_pro = True
        user.pro_expires_at = datetime(9999, 12, 31, 23, 59, 59)
    elif user.is_pro and user.pro_expires_at and user.pro_expires_at.year == 9999:
        # Покупка месяца поверх Lifetime не должна падать на переполнении даты.
        user.is_pro = True
    else:
        # Продление суммируется, если текущая подписка еще активна.
        base = user.pro_expires_at if (user.is_pro and user.pro_expires_at and user.pro_expires_at > now) else now
        user.is_pro = True
        user.pro_expires_at = base + timedelta(days=month_days)


def active_alert_condition(free_limit: int):
    """После PRO временно оставляем первые N алертов пользователя по порядку создания."""
    other = aliased(Alert)
    first_ids = (
        select(other.id)
        .where(other.user_id == Alert.user_id, other.is_active.is_(True))
        .order_by(other.created_at, other.id)
        .limit(max(0, free_limit))
        .correlate(Alert)
    )
    pro = Alert.user.has(
        User.is_pro.is_(True)
        & or_(User.pro_expires_at.is_(None), User.pro_expires_at > datetime.utcnow())
    )
    return Alert.is_active.is_(True) & or_(pro, Alert.id.in_(first_ids))


async def count_active_alerts(session: AsyncSession, user: User, free_limit: int | None = None) -> int:
    if free_limit is None:
        free_limit = get_settings().FREE_ALERTS_LIMIT
    result = await session.execute(
        select(func.count(Alert.id)).where(Alert.user_id == user.id, active_alert_condition(free_limit))
    )
    return int(result.scalar_one())


async def award_referral(
    session: AsyncSession,
    referred_user: User,
    payment_ref: str,
    source: str,
    settings: Settings | None = None,
) -> tuple[User, float] | None:
    """Начисляет пригласившему награду за оплату PRO приглашенным.

    Возвращает ``(referrer, days)`` или ``None``, если начислять не за что:
    юзер без пригласившего, самореферал или этот платеж уже засчитан.

    Защита (в связке с start.py): ``referred_by`` ставится один раз и только
    по реальному deep-link, самореферал отклонен, ``payment_ref`` уникален —
    повторная доставка того же платежа не дает второй бонус.
    """
    if not referred_user.referred_by:
        return None
    referrer = await session.get(User, referred_user.referred_by)
    if referrer is None or referrer.id == referred_user.id:
        return None

    existing = (
        await session.execute(
            select(ReferralReward).where(ReferralReward.payment_ref == payment_ref)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None

    from sqlalchemy import func
    from math import ceil

    settings = settings or get_settings()
    days = float(ceil(settings.PRO_MONTH_DAYS * settings.REFERRAL_REWARD_PCT / 100))
    session.add(
        ReferralReward(
            referrer_user_id=referrer.id,
            referred_user_id=referred_user.id,
            payment_ref=payment_ref,
            days_awarded=days,
            source=source,
        )
    )
    # Дни поверх текущей подписки (Lifetime-юзер останется Lifetime —
    # его подписка и так вечная, дублировать нечего).
    await activate_pro(session, referrer, "pro_month", month_days=days)
    logger.info(
        "Referral reward: referrer=%s +%gd PRO (from user %s, %s)",
        referrer.telegram_id,
        days,
        referred_user.telegram_id,
        payment_ref,
    )
    return referrer, days


async def award_referral_invite(
    session: AsyncSession,
    referred_user: User,
    settings: Settings | None = None,
) -> tuple[User, float] | None:
    """Начисляет пригласившему +REFERRAL_INVITE_HOURS часов PRO за факт приглашения.

    Вызывается из start.py в момент привязки ``referred_by`` по deep-link —
    час начисляется сразу, без покупок приглашенного. Идемпотентно:
    ``payment_ref = "invite:<referred_user.id>"`` уникален на уровне таблицы
    (уникальный индекс), поэтому повторный /start того же юзера второй час
    не дает; самореферал и юзер без пригласившего отсечены.

    Возвращает ``(referrer, hours)`` или ``None``.
    """
    if not referred_user.referred_by:
        return None
    referrer = await session.get(User, referred_user.referred_by)
    if referrer is None or referrer.id == referred_user.id:
        return None

    payment_ref = f"invite:{referred_user.id}"
    existing = (
        await session.execute(
            select(ReferralReward).where(ReferralReward.payment_ref == payment_ref)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None

    settings = settings or get_settings()
    hours = float(settings.REFERRAL_INVITE_HOURS)
    if hours <= 0:
        return None
    session.add(
        ReferralReward(
            referrer_user_id=referrer.id,
            referred_user_id=referred_user.id,
            payment_ref=payment_ref,
            days_awarded=hours / 24.0,
            source="invite",
        )
    )
    # Час поверх текущей подписки (Lifetime-юзеру даты не двигаем —
    # activate_pro сам не даст переполнения 9999-года).
    await activate_pro(session, referrer, "pro_month", month_days=hours / 24.0)
    logger.info(
        "Referral invite reward: referrer=%s +%.2fh PRO (from user %s)",
        referrer.telegram_id,
        hours,
        referred_user.telegram_id,
    )
    return referrer, hours


async def referral_stats(session: AsyncSession, user: User) -> tuple[int, float]:
    """Сколько юзеров пригласил пользователь и суммарно заработанных дней."""
    from sqlalchemy import func

    invited = (
        await session.execute(
            select(func.count(User.id)).where(User.referred_by == user.id)
        )
    ).scalar_one()
    earned = (
        await session.execute(
            select(func.coalesce(func.sum(ReferralReward.days_awarded), 0.0)).where(
                ReferralReward.referrer_user_id == user.id
            )
        )
    ).scalar_one()
    return int(invited), float(earned)


# Персональные реферальные коды: случайные, НЕ привязаны к telegram_id —
# ссылку можно шарить, не светя свой айди. Алфавит без 0/O/1/I, чтобы код
# не читался двояко при перепечатке.
REFERRAL_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
REFERRAL_CODE_LENGTH = 8


async def ensure_referral_code(session: AsyncSession, user: User) -> str | None:
    """Персональный реферальный код пользователя (создается при первом запросе).

    Выдается лениво и живет в ``users.referral_code`` (UNIQUE). На старые
    ссылки ``ref_<telegram_id>`` не влияет — ``resolve_referral`` понимает
    оба формата.
    """
    if user.referral_code:
        return user.referral_code
    for _ in range(10):
        code = "".join(
            secrets.choice(REFERRAL_CODE_ALPHABET) for _ in range(REFERRAL_CODE_LENGTH)
        )
        taken = (
            await session.execute(select(User.id).where(User.referral_code == code))
        ).scalar_one_or_none()
        if taken is None:
            user.referral_code = code
            await session.flush()
            return code
    # 10 коллизий подряд невозможны на практике (30^8 вариантов) — зовём
    # вызывающего строить легаси-ссылку по telegram_id.
    logger.warning("Referral code generation failed for user %s", user.telegram_id)
    return None


async def resolve_referral(session: AsyncSession, raw_payload: str, for_user: User) -> User | None:
    """Находит пригласившего по payload deep-link.

    Понимает оба формата: ``ref_<CODE>`` (персональный код, регистр не важен)
    и ``ref_<telegram_id>`` (легаси-ссылки, уже разосланные юзерам).
    Самореферал и неизвестный код дают ``None``.
    """
    if not raw_payload.startswith("ref_"):
        return None
    raw = raw_payload[4:]
    if not raw:
        return None
    if raw.isdigit():
        referrer = (
            await session.execute(select(User).where(User.telegram_id == int(raw)))
        ).scalar_one_or_none()
    else:
        referrer = (
            await session.execute(select(User).where(User.referral_code == raw.upper()))
        ).scalar_one_or_none()
    if referrer is None or referrer.telegram_id == for_user.telegram_id:
        return None
    return referrer


__all__ = [
    "Database",
    "init_db",
    "create_engine_from_settings",
    "get_or_create_user",
    "activate_pro",
    "award_referral_invite",
    "active_alert_condition",
    "count_active_alerts",
    "ensure_referral_code",
    "resolve_referral",
    "Alert",
    "FloorSnapshot",
    "Payment",
    "SeenLot",
    "SnipeSignal",
    "User",
]
