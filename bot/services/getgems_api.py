"""Официальный публичный API Getgems: общие флоры моделей и авторизация.

Getgems индексирует не только свои лоты. Off-chain подарки с Portals и MRKT
попадают в его книгу выставленных на продажу подарков. Endpoint
``/collection/attributes/{address}`` отдаёт минимальную цену по каждой модели;
это кросс-маркет anchor для снайпера, а не соседний лот на одной площадке.
(20.12: Popcorn на Portals 46.9 и на Fragment 35 при живой цене 25 на
Portals/MRKT — карточка «−28.6%» была фикцией.)

Доступ самостоятельный: ``POST /auth/ton-proof`` по ключу пустого служебного
кошелька выдаёт токен на 2 дня. Кошелёк ничего не отправляет в TON — ключ
только подписывает proof. Секрет хранится только в .env.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import math
import re
import time
from collections import deque
from typing import Any

import httpx

from bot.config import Settings

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Ed25519 (RFC 8032) — только подпись, без зависимостей
# ----------------------------------------------------------------------
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = 4 * pow(5, _P - 2, _P) % _P


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * _I % _P
    return _P - x if x % 2 else x


_B = (_xrecover(_BY) % _P, _BY)


def _edwards_add(p: tuple[int, int], q: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = p
    x2, y2 = q
    k = _D * x1 * x2 * y1 * y2 % _P
    return (
        (x1 * y2 + x2 * y1) * pow(1 + k, _P - 2, _P) % _P,
        (y1 * y2 + x1 * x2) * pow(1 - k, _P - 2, _P) % _P,
    )


def _scalar_mult(point: tuple[int, int], scalar: int) -> tuple[int, int]:
    result = (0, 1)
    while scalar:
        if scalar & 1:
            result = _edwards_add(result, point)
        point = _edwards_add(point, point)
        scalar >>= 1
    return result


def _expand(seed: bytes) -> tuple[int, bytes]:
    digest = hashlib.sha512(seed).digest()
    scalar = 2**254 + sum(2**i * ((digest[i >> 3] >> (i & 7)) & 1) for i in range(3, 254))
    return scalar, digest[32:]


def _encode_point(point: tuple[int, int]) -> bytes:
    x, y = point
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def ed25519_public_key(seed: bytes) -> bytes:
    """Публичный ключ для 32-байтового Ed25519 seed."""
    scalar, _ = _expand(seed)
    return _encode_point(_scalar_mult(_B, scalar))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Подпись Ed25519 (RFC 8032, детерминированная) 64 байта."""
    scalar, prefix = _expand(seed)
    public = _encode_point(_scalar_mult(_B, scalar))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    big_r = _encode_point(_scalar_mult(_B, r))
    k = int.from_bytes(hashlib.sha512(big_r + public + message).digest(), "little") % _L
    return big_r + ((r + k * scalar) % _L).to_bytes(32, "little")


def proof_digest(address: str, domain: str, timestamp: int, payload: str) -> bytes:
    """Дайджест TON Proof (спецификация TonConnect, ton-proof-item-v2)."""
    workchain, addr_hash = address.split(":")
    message = (
        b"ton-proof-item-v2/"
        + int(workchain).to_bytes(4, "big", signed=True)
        + bytes.fromhex(addr_hash)
        + len(domain.encode()).to_bytes(4, "little")
        + domain.encode()
        + int(timestamp).to_bytes(8, "little")
        + payload.encode()
    )
    return hashlib.sha256(b"\xff\xffton-connect" + hashlib.sha256(message).digest()).digest()


def ton_proof_body(
    seed: bytes, *, address: str, state_init: str, public_key: str, domain: str,
    timestamp: int, payload: str, app: str,
) -> dict[str, Any]:
    """Тело запроса ``POST /auth/ton-proof``."""
    signature = ed25519_sign(seed, proof_digest(address, domain, timestamp, payload))
    return {
        "address": address,
        "chain": "-239",
        "walletStateInit": state_init,
        "publicKey": public_key,
        "timestamp": int(timestamp),
        "domainLengthBytes": len(domain.encode()),
        "domainValue": domain,
        "signature": base64.b64encode(signature).decode(),
        "payload": payload,
        "authApplication": app,
    }


# ----------------------------------------------------------------------
# Адреса и имена
# ----------------------------------------------------------------------
def friendly_address(raw: str | None) -> str:
    """raw '0:<hex>' -> user-friendly 'EQ...' (base64url + crc16-xmodem)."""
    if not raw or ":" not in raw:
        return ""
    try:
        workchain, hex_part = raw.split(":", 1)
        wc = int(workchain)
        if wc not in (0, -1) or len(hex_part) != 64:
            return ""
        payload = bytes([0x11]) + (b"\xff" if wc == -1 else b"\x00") + bytes.fromhex(hex_part)
    except ValueError:
        return ""
    crc = 0
    for byte in payload:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return base64.urlsafe_b64encode(payload + crc.to_bytes(2, "big")).decode().rstrip("=")


def name_key(name: str) -> str:
    """Ключ имени подарка: нормализует типографские апострофы и множественное число."""
    words = re.sub(r"[^a-z0-9 ]+", " ", name.lower().replace("’", "'")).split()
    if words and len(words[-1]) > 3 and words[-1].endswith("s"):
        words[-1] = words[-1][:-1]
    return " ".join(words)


def _response(data: dict[str, Any] | None) -> dict[str, Any]:
    if not data or data.get("success") is False:
        return {}
    response = data.get("response")
    return response if isinstance(response, dict) else {}


class GetgemsAPI:
    """Клиент Getgems API: TON Proof, адреса подарков и флоры моделей."""

    TOKEN_REFRESH_SEC = 36 * 3600.0
    WINDOW_REQUESTS = 320
    WINDOW_SEC = 300.0
    COOLDOWN_SEC = 60.0
    COLLECTIONS_TTL_SEC = 6 * 3600.0

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # У Read API путь версионирован, у TON Proof — нет.
        self._base = settings.GETGEMS_API_BASE.rstrip("/").removesuffix("/v1")
        self._token = ""
        self._token_at = 0.0
        self._stamps: deque[float] = deque()
        self._request_lock = asyncio.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0
        self._collections: dict[str, str] = {}
        self._collections_at = 0.0
        self._model_floors: dict[str, dict[str, dict[str, Any]]] = {}
        self._model_floors_at: dict[str, float] = {}
        self._model_floor_failures: dict[str, float] = {}

    @property
    def configured(self) -> bool:
        return all(value.strip() for value in (
            self.settings.GETGEMS_AUTH_SEED, self.settings.GETGEMS_AUTH_STATE_INIT,
            self.settings.GETGEMS_AUTH_PUBLIC_KEY, self.settings.GETGEMS_AUTH_ADDRESS,
            self.settings.GETGEMS_AUTH_DOMAIN, self.settings.GETGEMS_AUTH_APP,
        ))

    async def token(self, *, force: bool = False) -> str | None:
        """Действующий токен (кэш); None — авторизация не настроена/не удалась."""
        if not self.configured:
            return None
        now = time.monotonic()
        if not force and self._token and now - self._token_at < self.TOKEN_REFRESH_SEC:
            return self._token
        self._token = ""
        address = self.settings.GETGEMS_AUTH_ADDRESS.strip()
        if not friendly_address(address):
            logger.error("Getgems auth requires a raw wallet address")
            return None
        try:
            seed = bytes.fromhex(self.settings.GETGEMS_AUTH_SEED.strip())
            public_key = bytes.fromhex(self.settings.GETGEMS_AUTH_PUBLIC_KEY.strip())
        except ValueError:
            logger.error("Getgems auth key is not valid hex")
            return None
        if len(seed) != 32 or len(public_key) != 32 or ed25519_public_key(seed) != public_key:
            logger.error("Getgems auth seed/public key mismatch")
            return None
        body = ton_proof_body(
            seed,
            address=address,
            state_init=self.settings.GETGEMS_AUTH_STATE_INIT.strip(),
            public_key=public_key.hex(),
            domain=self.settings.GETGEMS_AUTH_DOMAIN,
            timestamp=int(time.time()),
            payload="getgems-llm",
            app=self.settings.GETGEMS_AUTH_APP,
        )
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                headers={"User-Agent": "GiftTracker/1.0", "Accept": "application/json"},
            ) as client:
                resp = await client.post(f"{self._base}/auth/ton-proof", json=body)
        except httpx.HTTPError as exc:
            logger.warning("Getgems auth failed (%s)", exc)
            return None
        token = ""
        if resp.status_code == 200:
            try:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("token"), str):
                    token = data["token"].strip()
            except ValueError:
                token = ""
        if not token:
            logger.warning("Getgems auth rejected: HTTP %s", resp.status_code)
            return None
        self._token, self._token_at = token, time.monotonic()
        logger.info("Getgems API token issued")
        return token

    async def _wait_slot(self) -> bool:
        """Глобальный темп + скользящее окно; безопасно для параллельных задач."""
        async with self._request_lock:
            now = time.monotonic()
            if now < self._cooldown_until:
                return False
            while self._stamps and now - self._stamps[0] >= self.WINDOW_SEC:
                self._stamps.popleft()
            delay = max(0.0, self._next_request_at - now)
            if len(self._stamps) >= self.WINDOW_REQUESTS:
                delay = max(delay, self._stamps[0] + self.WINDOW_SEC - now)
            if delay > 0:
                await asyncio.sleep(delay)
            now = time.monotonic()
            self._stamps.append(now)
            self._next_request_at = now + float(self.settings.GETGEMS_MIN_REQUEST_INTERVAL_SEC)
            return True

    async def _get(self, path: str, **params: Any) -> dict[str, Any] | None:
        """GET с авторизацией; None — лимит/ошибка/недоступность."""
        if not self.configured or not await self._wait_slot():
            return None
        token = await self.token()
        if not token:
            return None
        url = f"{self._base}/v1{path}"
        try:
            async with httpx.AsyncClient(
                timeout=25.0, headers={"Authorization": token, "Accept": "application/json"}
            ) as client:
                resp = await client.get(url, params=params)
                if resp.status_code == 401:
                    token = await self.token(force=True)
                    if not token:
                        return None
                    if not await self._wait_slot():
                        return None
                    resp = await client.get(url, params=params, headers={"Authorization": token})
        except httpx.HTTPError as exc:
            logger.debug("Getgems %s failed (%s)", path, exc)
            return None
        if resp.status_code == 402:
            self._cooldown_until = time.monotonic() + self.COOLDOWN_SEC
            logger.warning("Getgems Read API access inactive or expired (HTTP 402)")
            return None
        if resp.status_code == 429:
            self._cooldown_until = time.monotonic() + self.COOLDOWN_SEC
            logger.warning("Getgems API rate limited — pause for %.0fs", self.COOLDOWN_SEC)
            return None
        if resp.status_code != 200:
            logger.debug("Getgems %s HTTP %s", path, resp.status_code)
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    async def gift_collections(self) -> dict[str, str]:
        """Индекс Getgems: нормализованное имя подарка -> EQ-адрес коллекции."""
        now = time.monotonic()
        if self._collections and now - self._collections_at < self.COLLECTIONS_TTL_SEC:
            return self._collections
        result: dict[str, str] = {}
        cursor: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {"limit": 100}
            if cursor:
                params["after"] = cursor
            data = await self._get("/gifts/collections", **params)
            response = _response(data)
            items = response.get("items")
            if not isinstance(items, list):
                break
            for item in items:
                if isinstance(item, dict) and item.get("address") and item.get("name"):
                    result.setdefault(name_key(str(item["name"])), str(item["address"]))
            next_cursor = response.get("cursor")
            cursor = str(next_cursor) if next_cursor else None
            if not cursor or not items:
                break
        if result:
            self._collections, self._collections_at = result, now
        return self._collections

    async def collection_address(self, gift_name: str, known: str | None = None) -> str | None:
        """EQ-адрес коллекции: известный адрес из каталога, иначе индекс Getgems."""
        if known and ":" not in known:
            return known.strip() or None
        friendly = friendly_address(known)
        if friendly:
            return friendly
        return (await self.gift_collections()).get(name_key(gift_name))

    async def model_floor(
        self, gift_name: str, model: str, *, address: str | None = None
    ) -> dict[str, Any] | None:
        """Минимальный активный ask модели по Getgems (включая Portals и MRKT).

        None означает сбой/отсутствие данных; вызывающий не должен выдавать
        соседний ask одной площадки за подтверждённый кросс-маркет флор.
        """
        if not model or not model.strip():
            return None
        collection = await self.collection_address(gift_name, address)
        if not collection:
            return None
        models = await self._collection_models(collection)
        found = (models or {}).get(model.strip().casefold())
        if not found:
            return None
        return {"floor": found["floor"], "count": found["count"], "source": "getgems", "collection": collection}

    async def model_prices(self, gift_name: str, *, address: str | None = None) -> dict[str, float]:
        """Все цены для калькулятора из того же снимка, что и для снайпера."""
        collection = await self.collection_address(gift_name, address)
        models = await self._collection_models(collection) if collection else None
        return {row["name"]: row["floor"] for row in (models or {}).values()}

    async def _collection_models(self, collection: str) -> dict[str, dict[str, Any]] | None:
        now = time.monotonic()
        failed_at = self._model_floor_failures.get(collection)
        ttl = float(self.settings.GETGEMS_MODEL_FLOORS_TTL_SEC)
        cached_at = self._model_floors_at.get(collection)
        if cached_at is None or now - cached_at >= ttl:
            if failed_at is not None and now - failed_at < self.COOLDOWN_SEC:
                return None
            data = await self._get(f"/collection/attributes/{collection}")
            attributes = _response(data).get("attributes")
            if not isinstance(attributes, list):
                self._model_floor_failures[collection] = time.monotonic()
                return None
            models: dict[str, dict[str, Any]] = {}
            for group in attributes:
                if not isinstance(group, dict) or group.get("traitType") != "Model":
                    continue
                values = group.get("values")
                if not isinstance(values, list):
                    continue
                for row in values:
                    if not isinstance(row, dict) or not isinstance(row.get("value"), str):
                        continue
                    price = row.get("minPrice")
                    if isinstance(price, bool):
                        continue
                    try:
                        floor = float(price)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(floor) and floor > 0 and row["value"].strip():
                        count = row.get("count")
                        models[row["value"].strip().casefold()] = {
                            "name": row["value"].strip(),
                            "floor": floor,
                            "count": count if isinstance(count, int) else 0,
                        }
            if not models:
                self._model_floor_failures[collection] = time.monotonic()
                return None
            self._model_floors[collection] = models
            self._model_floors_at[collection] = time.monotonic()
            self._model_floor_failures.pop(collection, None)
        return self._model_floors.get(collection)
