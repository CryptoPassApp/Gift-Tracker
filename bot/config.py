"""Pydantic Settings — единая точка конфигурации бота, API и движка снайпера.

Все параметры читаются из переменных окружения / файла .env.
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки GiftTracker (переопределяются через .env)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------- Telegram ----------
    BOT_TOKEN: str = "123456789:PLACEHOLDER-TOKEN-REPLACE-ME"
    # @username бота — нужен для реферальных ссылок t.me/<bot>?start=ref_<id>.
    BOT_USERNAME: str = "GiftTracker_App"
    ADMIN_IDS: list[int] = Field(default_factory=list)
    MINI_APP_URL: str = "https://example.com/"

    # ---------- Database ----------
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/gift_tracker.db"

    # ---------- Market data source ----------
    # mock           — автономный генератор (работает без внешних API)
    # tonapi         — флоры с tonapi.io (fallback на mock при ошибке)
    # giftdataset    — реальные флоры TGMrkt/Getgems/Portals из публичного
    #                  датасета TelegramGifts + реальные лоты Getgems через TonAPI
    MARKET_SOURCE: str = "mock"
    TONAPI_BASE_URL: str = "https://tonapi.io/v2"
    TONAPI_KEY: str = ""
    # JSON-строка вида {"Plush Pepe": "EQ..."} — адреса коллекций в TON.
    TONAPI_COLLECTIONS: dict[str, str] = Field(default_factory=dict)

    # ---------- Реальный рынок (без токенов) ----------
    # Публичный датасет: флоры TGMrkt, Getgems, Portals, Fragment по всем
    # подаркам. Обновляется автоматически, не требует ключей.
    GIFTDATASET_URL: str = (
        "https://raw.githubusercontent.com/ssamy2/TelegramGiftsAssests/main/Gifts_Details.json"
    )
    GIFTDATASET_TTL_SEC: float = 120.0
    # База для models/{short_name}/prices.json — флоры по каждой модели
    # (атрибут Model), фону и символу внутри коллекции.
    GIFTDATASET_BASE_URL: str = "https://raw.githubusercontent.com/ssamy2/TelegramGiftsAssests/main/"
    # TTL кэша цен по атрибутам: датасет обновляется независимо от сканера.
    TRAIT_PRICES_TTL_SEC: float = 600.0
    # Санитарный потолок: флор модели не может быть выше флора коллекции
    # больше чем в N раз, иначе это ошибка данных, а не выгодный лот.
    TRAIT_FLOOR_MAX_RATIO: float = 8.0
    # Флор модели из датасета — часто зависший аск («желаемая цена»): лот
    # ниже него висит неделями непроданным. Реальный аск, увиденный краулером
    # getgems, понижает эталон модели — на ВСЁ время хранения, без TTL:
    # устаревший низкий аск стоит пропущенных сделок, а откат к зависшей
    # датасетной хотелке стоит фейковых «HOT LIQUIDATION -41%» (было: Stripes
    # 8888 живьём против датасетных 15300 после истечения TTL). Файл переживает
    # рестарт.
    MODEL_ASKS_FILE: str = "./data/model_asks.json"
    # Сколько страниц по 100 NFT забирать на коллекцию за один проход TonAPI.
    # Курсор страниц двигается по кругу, чтобы за несколько проходов обойти всю коллекцию.
    TONAPI_SCAN_PAGES: int = Field(default=5, ge=1, le=50)
    TONAPI_LISTINGS_TTL_SEC: float = 60.0
    # Сколько коллекций обходить за один проход: курсор двигается по кругу,
    # чтобы не вычитывать все 119 коллекций на каждом скане.
    TONAPI_COLLECTIONS_PER_SCAN: int = Field(default=6, ge=1, le=200)
    # Минимальный интервал между запросами к TonAPI (анонимный тариф ~1 rps).
    TONAPI_MIN_REQUEST_INTERVAL_SEC: float = 1.1
    # Пауза после 429: анонимный лимит может быть выбран на сутки вперёд,
    # поэтому не долбим API каждые 5 секунд, а ждём.
    TONAPI_COOLDOWN_ON_429_SEC: float = 600.0

    # ---------- Аукционы Fragment ----------
    # Страница коллекции filter=auction читается серверно (браузерный UA);
    # за один проход скрейпим N слагов, курсор двигается по кругу.
    FRAGMENT_SCAN_PER_PASS: int = Field(default=6, ge=1, le=60)
    FRAGMENT_LISTINGS_TTL_SEC: float = 120.0

    # ---------- Адреса коллекций ----------
    # Публичный реестр Tonkeeper: address + name для 115 из 123 gift-коллекций.
    # Ключ не нужен, поэтому адреса не зависят от лимитов TonAPI.
    GIFT_COLLECTIONS_URL: str = (
        "https://raw.githubusercontent.com/tonkeeper/ton-assets/main/accounts.json"
    )
    # Файл-кэш: имя подарка -> адрес TON-коллекции.
    GIFT_COLLECTIONS_FILE: str = "./data/gift_collections.json"
    # Реестр перечитывается каждые 6 часов: новые подарки получают адрес
    # в тот же день, а не через неделю.
    COLLECTION_INDEX_TTL_SEC: float = 21600.0
    COLLECTION_INDEX_RETRY_SEC: float = 900.0         # повтор после сетевой ошибки

    # ---------- Источники офферов (маркетплейсы) ----------
    # getgems — ссылки/флоры без ключей; tonnel и mrkt требуют токен сессии
    # (обе площадки за Cloudflare). Через запятую: getgems,tonnel,mrkt
    OFFER_SOURCES: str = "getgems"
    # JWT из WebApp-сессии Tonnel Network (t.me/tonnel_network_bot -> /api/auth)
    TONNEL_JWT: str = ""
    # Токен сессии MRKT: POST https://api.tgmrkt.io/api/v1/auth {initData} ->
    # {token} (36 символов). Живет ~8 минут — для 24/7 используй сервис
    # scripts/mrkt_token_service.py (MTProto-цикл, пишет mrkt_token.json).
    MRKT_AUTH_TOKEN: str = ""
    # Комиссия маркета MRKT при выходе через ордер-автобай (net-формула).
    MRKT_FEE: float = 0.05
    # TTL кэша маркет-ордеров MRKT (ставки покупателей меняются быстро).
    MRKT_ORDERS_TTL_SEC: float = 60.0
    # MTProto-сессия burner-аккаунта для сервиса автообновления токена
    # (scripts/mrkt_token_service.py). Ключи с my.telegram.org, вход — ТОЛЬКО
    # с burner-аккаунта, не с основного.
    MRKT_API_ID: int = 0
    MRKT_API_HASH: str = ""
    MRKT_PHONE: str = ""
    # Куда хук /api/internal/mrkt-init кладет готовые ордера-автобай
    # (скачанные сразу после минта токена; токен наружу не выходит).
    MRKT_BIDS_FILE: str = "./data/mrkt_bids.json"
    MRKT_TOKEN_FILE: str = "./data/mrkt_token.json"
    MRKT_TOKEN_FILE_MAX_AGE_SEC: float = 900.0

    # ---------- Portals (portals.tg) ----------
    # Публичные эндпоинты Mini App без ключа: /nfts/search (до 50 лотов
    # на страницу, цена, модель/фон/символ, floor_price) и
    # /collections/floors (123 флора). Первая страница = новейшие лоты;
    # дешёвые сидят глубже, поэтому листаем PORTALS_LISTINGS_PAGES страниц
    # с паузой между страницами (проверено 24.11: 6 страниц = ~244
    # уникальных лота, 429 не было при паузе 2с).
    PORTALS_API_BASE: str = "https://app.portals.tg/api"
    PORTALS_LISTINGS_LIMIT: int = Field(default=50, ge=1, le=50)
    PORTALS_LISTINGS_PAGES: int = Field(default=6, ge=1, le=30)
    PORTALS_LISTINGS_PAGE_DELAY_SEC: float = Field(default=2.0, ge=0.5, le=15.0)
    PORTALS_LISTINGS_TTL_SEC: float = 60.0
    PORTALS_FLOORS_TTL_SEC: float = 300.0

    # ---------- Portals: лот ниже соседних лотов своей модели ----------
    # Сделка «ниже флора коллекции» почти невозможна: самый дешёвый лот
    # всегда стоит ровно на флоре (20.12: 968 лотов Portals, ниже флора 8
    # штук и все на 1-2%). Рабочий сигнал снайпера — НОВЫЙ лот, который
    # встал ниже флора своей модели: Snoop Cigar #36974 (Happy Face) за
    # 20.21 при соседних лотах 27.89-28.99 (-24%), хотя флор коллекции
    # 19.48 — по коллекционному эталону он «дороже флора».
    # Источник — открытые эндпоинты Portals (без ключа): /collections/filters
    # (флор каждой модели, ~8к моделей за 12 запросов) и /nfts/search с
    # sort_by=price asc (самые дешёвые лоты). Два события:
    #   1) флор модели упал между двумя снимками таблицы — новый лот или
    #      снижение цены (все ~8к моделей раз в PORTALS_LADDER_TABLE_INTERVAL_SEC);
    #   2) обход «самые дешёвые лоты коллекции» — свежие андеркаты,
    #      пропущенные пока бот стоял (PORTALS_LADDER_SWEEP_PER_PASS коллекций за цикл).
    # Залежалые андеркаты (висят месяцами — это и есть цена модели, а
    # соседние лоты хочетки) сделкой не считаются: у них нет события, а
    # обход берёт лоты младше PORTALS_LADDER_SWEEP_FRESH_HOURS.
    # Минимум ДРУГИХ лотов модели, стоящих дороже: один сосед — не рынок.
    PORTALS_LADDER_MIN_OTHERS: int = Field(default=2, ge=1, le=10)
    PORTALS_LADDER_TABLE_INTERVAL_SEC: float = Field(default=120.0, ge=30.0)
    PORTALS_LADDER_TABLE_CHUNK: int = Field(default=12, ge=1, le=40)
    PORTALS_LADDER_SWEEP_PER_PASS: int = Field(default=1, ge=0, le=10)
    PORTALS_LADDER_SWEEP_FRESH_HOURS: float = Field(default=24.0, ge=0.0)
    PORTALS_LADDER_REQUEST_INTERVAL_SEC: float = Field(default=2.5, ge=1.0)
    PORTALS_LADDER_CYCLE_SLEEP_SEC: float = Field(default=5.0, ge=0.0)
    # Пауза всего сканера после 429: Portals делит лимит с обычным сканом.
    PORTALS_LADDER_COOLDOWN_ON_429_SEC: float = 600.0
    # Пуши и алерты по таким лотам (лента работает всегда). HOT-пуш
    # подчиняется общим правилам: порог 30%, не больше одного в 30 минут,
    # тихие часы. False = класс виден только в ленте Mini App.
    PORTALS_LADDER_PUSH: bool = True
    # Для сигнала обязателен minPrice модели из Getgems. Индекс может
    # включать сам лот Portals. Соседние лоты Portals и предложения
    # Fragment той же модели могут только снизить этот ориентир.
    # При наличии MODEL_SALE_MIN_POINTS продаж модели за окно ограничиваем
    # флор их средней ценой с допуском MODEL_SALE_TOLERANCE.
    # Одинокий лот на Fragment дороже остальных якорей в MODEL_FLOOR_MARKET_RATIO
    # раз — не рынок, а хотелка: тонкую книгу Portals он не подтверждает
    # (20.12: Magic Potion / Purple Rain — 10 000 на Fragment против 110).
    MODEL_SALE_WINDOW_DAYS: int = Field(default=14, ge=1, le=30)
    MODEL_SALE_MIN_POINTS: int = Field(default=3, ge=1, le=60)
    MODEL_SALE_TOLERANCE: float = Field(default=0.10, ge=0.0, le=0.5)
    MODEL_FLOOR_MARKET_RATIO: float = Field(default=3.0, ge=1.0, le=20.0)
    MODEL_FLOOR_CACHE_SEC: float = Field(default=600.0, ge=30.0)
    # Пауза между страницами Fragment для флора модели (страницы тяжёлые).
    FRAGMENT_MODEL_REQUEST_DELAY_SEC: float = Field(default=1.0, ge=0.3, le=10.0)

    # ---------- Getgems public API: флор модели по всем площадкам ----------
    # /collection/attributes/{address} отдаёт минимум активного аска каждой
    # Model, включая off-chain листинги Portals и MRKT из индекса Getgems.
    # Доступ — POST /auth/ton-proof ключом пустого служебного кошелька;
    # кошелёк только подписывает proof и не отправляет транзакции. Четыре
    # значения GETGEMS_AUTH_* задаются в приватном runtime .env. Без них
    # сигналы по флору модели fail-closed и пропускаются.
    GETGEMS_API_BASE: str = "https://api.getgems.io/public-api"
    GETGEMS_AUTH_SEED: str = ""           # hex, 32 байта — ключ подписи
    GETGEMS_AUTH_STATE_INIT: str = ""     # base64 BOC StateInit кошелька
    GETGEMS_AUTH_PUBLIC_KEY: str = ""     # hex, 32 байта
    GETGEMS_AUTH_ADDRESS: str = ""        # raw-адрес «0:…»
    GETGEMS_AUTH_DOMAIN: str = "getgems.io"
    # Идентификатор приложения в auth proof.
    GETGEMS_AUTH_APP: str = "GiftTracker"
    # Лимит сервиса — 400 запросов за 5 минут на клиента.
    GETGEMS_MIN_REQUEST_INTERVAL_SEC: float = Field(default=0.8, ge=0.5, le=5.0)
    GETGEMS_MODEL_FLOORS_TTL_SEC: float = Field(default=600.0, ge=30.0)

    # ---------- Живые флоры Getgems (public-api basic-info, без ключа) ----------
    # Датасет ssamy2 замораживается (последний коммит — 18.11), а рынок за
    # это время ушёл вверх на 30-70%: эталон ниже живого флора, лента
    # месяцами пустая («ниже флора» не бывает ничего). Перекрываем
    # getgems-флор датасета живьём через официальный public-api, ротацией
    # по коллекциям (basic-info отдаёт floor и sales_count, ключ не нужен).
    GETGEMS_FLOORS_TTL_SEC: float = 900.0       # сколько живёт флор одной коллекции
    GETGEMS_FLOORS_PER_PASS: int = Field(default=40, ge=1, le=80)
    GETGEMS_FLOORS_MIN_INTERVAL_SEC: float = Field(default=0.25, ge=0.15)

    # ---------- Аукционы Fragment: долгие/standby-лоты ----------
    # Fragment показывает standby-аукционы (торги не стартовали, таймер
    # «через год+»: Lunar Snake #200200). Правило владельца (13.12):
    # аукцион с остатком > AUCTION_LONG_REMAINING_DAYS пускаем в ленту
    # и пуш ТОЛЬКО при флоре коллекции > AUCTION_LONG_MIN_FLOOR_TON.
    # Применяется в движке (is_long_auction_junk) и при чистке ленты.

    # ---------- Лоты Fragment Fix-Price («For sale») ----------
    # Portals физически не имеет лотов ниже своего флора (Dec 13: 600 лотов,
    # min ratio 0.9987 — всё стоит на флоре), Getgems в скане тоже весь выше
    # флора. Единственный поток обычных (не-аукционных) лотов с маркета —
    # фиксы Fragment: у Ice Cream их 60 от 8 TON при флоре 7.35. Скрейп
    # сетки filter=sale, ротация по слагам — как аукционы.
    FRAGMENT_SALES_SCAN_PER_PASS: int = Field(default=12, ge=1, le=60)
    FRAGMENT_SALES_TTL_SEC: float = 120.0

    # ---------- Снапшот-эталон сделок ----------
    # «Сделка = лот ниже флора» невозможна, если эталон обновлять мгновенно:
    # самый дешёвый лот ВСЕГДА стоит ровно на своём флоре (проверено 11.12:
    # 248 лотов, min ratio ровно 1.0). Эталон фиксируется на
    # REFERENCE_FLOOR_TTL_SEC и обновляется по истечении — ловим новые
    # андеркаты (лот ниже флора на момент последнего снапшота), которые
    # рынок ещё не съел. 600с = окно сделки ~5-10 минут, как у снайперов.
    REFERENCE_FLOOR_TTL_SEC: float = Field(default=600.0, ge=60, le=7200)

    # ---------- Монетизация (Telegram Stars) ----------
    PRO_MONTH_STARS: int = 150
    PRO_LIFETIME_STARS: int = 999
    PRO_MONTH_DAYS: int = 30
    # Период фонового снятия истекших PRO-подписок (секунды).
    PRO_EXPIRY_CHECK_INTERVAL_SEC: int = Field(default=3600, gt=0)
    # Рефералка: сколько процентов от подписки приглашенного уходит
    # пригласившему днями PRO (30 дней * 15% = 5 дней за месяц друга).
    REFERRAL_REWARD_PCT: int = Field(default=15, ge=1, le=100)
    # Рефералка: сколько часов PRO сразу получает пригласивший за каждого
    # друга, который запустил бота по его ссылке (начисление в start.py,
    # идемпотентно через referral_rewards.payment_ref = "invite:<id>").
    # 0 = механика выключена.
    REFERRAL_INVITE_HOURS: float = Field(default=1.0, ge=0, le=720)
    # Куда ведет кнопка «Тех-поддержка» (саппорт-бот/акк; меняется в .env).
    SUPPORT_URL: str = "https://t.me/GiftTracker_App"
    # Лента сделок: сколько часов хранить snipe_signals (чистка в maintenance).
    # 7 суток, а не 24: иначе при каждом рестарте лента пустеет, если на рынке
    # сейчас нет сделок ниже флора (проверено 31.10: 0 строк после чистки 24ч).
    SNIPE_SIGNALS_RETENTION_HOURS: int = Field(default=168, ge=1)
    # Перепроверка ленты: раз в N секунд сверять недавние Portals-сделки с
    # живым лотом. Portals не отличает аукцион от продажи в /nfts/search,
    # а лот мог уйти в аукцион/подорожать/быть продан или подешеветь —
    # запись удаляется или ПЕРЕСЧИТЫВАЕТСЯ под живую цену. 5 минут:
    # цена в карточке не должна отставать от маркета, пока пользователь
    # листает ленту (было 600с — карточки врали на 1+ TON).
    FEED_VERIFY_INTERVAL_SEC: int = Field(default=300, ge=60)
    # Сверка ленты идёт в фоновой задаче, а не внутри прохода скана: запросы
    # к Portals выдерживают общий темп (иначе 429), и сверка занимает
    # минуты — проход скана не должен её ждать. False = сверка внутри скана.
    FEED_VERIFY_IN_BACKGROUND: bool = True
    FEED_VERIFY_PRICE_TOLERANCE: float = Field(default=0.05, ge=0, le=1.0)
    # Сколько карточек одного источника перепроверять за один проход.
    # Окно перепроверки = весь срок хранения сигналов (иначе карточка,
    # пережившая 48 часов, выпадала из проверки и висела до чистки —
    # зомби-аукционы 2025-го доживали неделю в ленте), а сеть гоняем
    # по кругу батчами: TonAPI — 1.1s/запрос, полный вычит за проход
    # при нескольких сотнях строк не влезает в интервал.
    FEED_VERIFY_MAX_PER_PASS: int = Field(default=40, ge=1, le=200)

    # ---------- Монетизация (крипта через Crypto Pay @CryptoBot) ----------
    # Токен приложения Crypto Pay: @CryptoBot -> Crypto Pay -> Create App.
    # Пусто = кнопки крипто-оплаты скрыты, работает только Stars.
    CRYPTO_PAY_TOKEN: str = ""
    CRYPTO_API_BASE: str = "https://pay.crypt.bot/api"
    CRYPTO_ASSET: str = "USDT"           # валюта инвойса (USDT = цена в $)
    CRYPTO_MONTH_USD: float = 3.0        # PRO месяц в USD (эквивалент 150 Stars)
    CRYPTO_LIFETIME_USD: float = 20.0    # PRO Lifetime в USD (эквивалент 999 Stars)
    # Период фонового опроса оплаченных крипто-инвойсов (секунды).
    CRYPTO_POLL_INTERVAL_SEC: int = Field(default=120, gt=0)

    # ---------- Ограничения FREE-тарифа ----------
    FREE_PUSH_DELAY_SEC: int = 45      # задержка пушей для FREE
    FREE_ALERTS_LIMIT: int = 1         # максимум активных алертов у FREE

    # ---------- Экономика арбитража ----------
    GETGEMS_FEE: float = 0.05          # комиссия маркетплейса Getgems (5%)
    PORTALS_FEE: float = 0.02          # комиссия маркетплейса Portals (2%)
    TONNEL_FEE: float = 0.025          # комиссия маркетплейса Tonnel (2.5%)
    TON_GAS: float = 0.08              # сетевая комиссия TON
    TON_USD_RATE: float = 1.23         # живой курс TON/USD (обновляется из TonAPI, дефолт 1.23)

    def fee_for_source(self, source: str | None) -> float:
        """Комиссия конкретного маркетплейса (Portals 2%, Tonnel 2.5%, Getgems и остальные 5%)."""
        src = (source or "").strip().lower()
        if src == "portals":
            return self.PORTALS_FEE
        if src == "tonnel":
            return self.TONNEL_FEE
        if src == "mrkt":
            return self.MRKT_FEE
        return self.GETGEMS_FEE

    # ---------- Движок снайпера ----------
    SNIPER_THRESHOLD_PCT: float = 15.0   # >= 15%  -> Snipe Alert
    HOT_THRESHOLD_PCT: float = 30.0      # >= 30%  -> Hot Liquidation
    SCAN_INTERVAL_SEC: float = 5.0       # период опроса рынка
    MARKET_CACHE_TTL_SEC: float = 5.0    # TTL in-memory кэша флоров
    FEED_HISTORY_LIMIT: int = 50         # сколько сигналов отдавать в ленту
    # Сколько лотов одной коллекции максимум в ленте: иначе Plush Pepe
    # (флор 6470 TON) вытесняет все дешёвые подарки из выдачи.
    FEED_MAX_PER_GIFT: int = Field(default=5, ge=1, le=50)
    # Минимальный чистый профит (TON) для ленты: после комиссии и газа лоты
    # с +0.03 TON — мусор, на маркетах комиссия съедает такую «прибыль».
    # (Проверено 01.11: понижение до «любого плюса» возвращает пыль
    # +0.02..0.15 TON — отклонено владельцем, порог не трогать.)
    FEED_MIN_PROFIT_TON: float = Field(default=0.2, ge=0)
    # Анти-спам HOT-пушей (правило владельца 13.12): ОДИН пуш раз в
    # 30 минут, глобально на весь бот. Учет в БД (push_log) — рестарт
    # не сбрасывает счетчик и не начинает новую пачку. Карточки в ленте
    # при этом сохраняются ВСЕ.
    PUSH_GLOBAL_COOLDOWN_SEC: float = Field(default=1800.0, ge=0)
    # Исключение из кулдауна (правило владельца 13.12): мега-сделка
    # реального маркета пробивает очередь сразу. Строго все условия:
    #   1) НЕ аукцион — подарок на маркете (фикс-цена, is_auction=False);
    #   2) флор коллекции > PUSH_VIP_MIN_FLOOR_TON (дорогая коллекция);
    #   3) цена НИЖЕ флора;
    #   4) дисконт >= PUSH_VIP_MIN_DISCOUNT_PCT («в -50% по правилу пушей»).
    # Вип-пуш тоже пишется в push_log (следующие 30 мин снова молчат).
    PUSH_VIP_MIN_FLOOR_TON: float = Field(default=100.0, ge=0)
    PUSH_VIP_MIN_DISCOUNT_PCT: float = Field(default=50.0, ge=0, le=100)
    # Аукционы в чат НЕ пушим вообще (правило владельца 20.12): почти любой
    # аукцион стартует ниже флора подарка, поэтому «HOT АУКЦИОН» — не сделка,
    # а шум. Ни HOT-рассылка, ни персональные алерты. Карточки остаются в
    # ленте Mini App за переключателем «Аукцион». True = прежние пуши.
    PUSH_AUCTIONS_ENABLED: bool = False
    # Тихие часы UTC: HOT-пуши НЕ шлются вообще. Ночь юзера ~UTC+2/+3:
    # окно 22:00–08:00 UTC закрывает 00:00–10:00 локального времени.
    # Карточки в ленте остаются все, персональные алерты не глушатся
    # (23.12: пачка «HOT АУКЦИОН» ушла в 01:50 ночи — юзер в ярости).
    PUSH_QUIET_HOURS_UTC_START: int = Field(default=22, ge=0, le=23)
    PUSH_QUIET_HOURS_UTC_END: int = Field(default=8, ge=0, le=23)
    # Долгие аукционы — витрина, а не сделка: если до конца торгов больше
    # N дней, пускаем лот в ленту/пуш только для дорогих коллекций
    # (флор > M TON). Иначе чат забивается «аукционами на год» по 2 TON.
    AUCTION_LONG_REMAINING_DAYS: float = Field(default=14.0, ge=0)
    AUCTION_LONG_MIN_FLOOR_TON: float = Field(default=70.0, ge=0)
    SEEN_LOTS_CACHE_SIZE: int = 500      # размер L1-кэша дедупликации лотов
    # Персистентная дедупликация в БД: не пушить один лот повторно после рестарта.
    SEEN_LOTS_RETENTION_DAYS: int = 7    # сколько дней хранить отметки о лотах

    # ---------- История флоров (24ч-изменение) ----------
    # Датасет отдает только текущий флор, историю копим сами: срез раз в
    # 30 минут, снимки живут 7 дней. Изменение показываем, только когда
    # самый старый снимок в окне 24ч старше 20 часов (иначе это не «24ч»).
    FLOOR_SNAPSHOT_INTERVAL_SEC: float = 1800.0
    FLOOR_CHANGE_MIN_AGE_HOURS: float = 20.0
    FLOOR_SNAPSHOT_RETENTION_DAYS: int = Field(default=7, ge=1)

    # ---------- Обслуживание SQLite ----------
    WAL_CHECKPOINT_INTERVAL_SEC: float = 300.0  # период PRAGMA wal_checkpoint

    # ---------- Логи ----------
    LOG_LEVEL: str = "INFO"              # DEBUG/INFO/WARNING/ERROR
    LOG_FORMAT: str = "text"             # text | json (структурные логи)

    # ---------- Heartbeat бота ----------
    # Файл-маркер живости: пишет бот, читают /api/health и Docker healthcheck.
    BOT_HEARTBEAT_FILE: str = "./data/bot_heartbeat.json"
    BOT_HEARTBEAT_INTERVAL_SEC: float = 30.0   # период записи
    BOT_HEARTBEAT_STALE_SEC: float = 120.0     # старше — считаем бота мертвым

    # ---------- Рассылка ----------
    BROADCAST_DELAY_SEC: float = 0.05    # троттлинг админ-рассылки
    NOTIFIER_CONCURRENCY: int = 25       # семафор параллельных отправок

    # ---------- API & Security ----------
    API_ALLOWED_ORIGINS: list[str] = Field(default_factory=lambda: ["*"])
    INIT_DATA_MAX_AGE_SEC: int = Field(default=86400, ge=0)  # 24h по спецификации Telegram (0 = отключить)
    DEMO_RATE_LIMIT_PER_MINUTE: int = Field(default=60, ge=1, le=1000)

    # ------------------------------------------------------------------
    # Валидаторы: переменные окружения приходят строками — парсим их.
    # ------------------------------------------------------------------
    @field_validator("ADMIN_IDS", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: Any) -> list[int]:
        """'123,456' или '123;456' -> [123, 456]."""
        if isinstance(value, str):
            parts = value.replace(";", ",").split(",")
            return [int(p.strip()) for p in parts if p.strip().isdigit()]
        if isinstance(value, (list, tuple)):
            return [int(v) for v in value]
        return []

    @field_validator("TONAPI_COLLECTIONS", mode="before")
    @classmethod
    def _parse_tonapi_collections(cls, value: Any) -> dict[str, str]:
        """JSON-строка -> dict. Молча игнорируем битые значения."""
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {}
            except (json.JSONDecodeError, TypeError):
                return {}
        if isinstance(value, dict):
            return value
        return {}

    @field_validator("MRKT_API_ID", mode="before")
    @classmethod
    def _parse_mrkt_api_id(cls, value: Any) -> int:
        """Пустая строка в .env -> 0 (сервис токена не настроен)."""
        if value is None or str(value).strip() == "":
            return 0
        try:
            return int(str(value).strip())
        except ValueError:
            return 0

    @field_validator("API_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_origins(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            if value.strip() == "*":
                return ["*"]
            return [p.strip() for p in value.split(",") if p.strip()]
        return value or ["*"]

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _parse_log_level(cls, value: Any) -> str:
        """Пустая строка в .env не должна ломать логирование — берем INFO."""
        if value is None:
            return "INFO"
        level = str(value).strip().upper()
        return level or "INFO"

    @field_validator("LOG_FORMAT", mode="before")
    @classmethod
    def _parse_log_format(cls, value: Any) -> str:
        """Неизвестный формат безопасно трактуем как текстовый."""
        fmt = str(value or "").strip().lower()
        return fmt if fmt in {"text", "json"} else "text"

    @property
    def plans(self) -> dict[str, dict[str, int | str]]:
        """Справочник тарифов PRO: payload инвойса -> цена и описание."""
        return {
            "pro_month": {
                "stars": self.PRO_MONTH_STARS,
                "title": "GiftTracker PRO — 1 месяц",
                "description": (
                    "Мгновенные пуши (0 сек вместо 45), безлимитные алерты, "
                    "диплинки Tonkeeper и фильтр дисконта на 30 дней."
                ),
            },
            "pro_lifetime": {
                "stars": self.PRO_LIFETIME_STARS,
                "title": "GiftTracker PRO — Lifetime",
                "description": (
                    "Пожизненный PRO: мгновенные пуши, безлимитные алерты "
                    "и все будущие функции. Оплата один раз."
                ),
            },
        }


@lru_cache
def get_settings() -> Settings:
    """Синглтон настроек (кэшируется на процесс)."""
    return Settings()
