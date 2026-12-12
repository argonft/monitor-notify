"""Besleme teslimi: outbox'tan tek istekle alıcıya, geri çekilmeli yeniden deneme.

Aynı anda en fazla bir istek uçuştadır: ``run_feed_loop`` tek görevdir ve her turda
bir ``run_once`` çağırır. Her denemede kuyruk yeniden okunur; böylece başarısız
bir partinin ürünü bu arada değiştiyse son hali gider.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import httpx

from .config import FeedConfig
from .outbox import PendingEnvelope

logger = logging.getLogger(__name__)


class FeedDeliveryError(RuntimeError):
    """Teslim başarısız; mesaj token'ı ve yanıt gövdesini asla taşımaz."""

    def __init__(self, message: str, status: int | None = None, envelopes: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.envelopes = envelopes


class OutboxPort(Protocol):
    async def pending(self, limit: int, max_bytes: int) -> list[PendingEnvelope]: ...

    async def mark_delivered(self, sent: Sequence[PendingEnvelope]) -> None: ...


class Dispatcher(Protocol):
    async def run_once(self) -> int: ...


class FeedDispatcher:
    def __init__(
        self,
        outbox: OutboxPort,
        client: httpx.AsyncClient,
        config: FeedConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._outbox = outbox
        self._client = client
        self._config = config
        self._clock = clock
        self._heartbeat_requested = False
        self._last_success: float | None = None

    def request_heartbeat(self) -> None:
        """Heartbeat ister; ``run_once`` yalnızca aralık dolduysa gönderir."""
        self._heartbeat_requested = True

    async def run_once(self) -> int:
        """Bir parti (ya da heartbeat) gönderir; gönderilen zarf sayısını döner."""
        batch = await self._outbox.pending(self._config.batch_size, self._config.max_batch_bytes)
        if not batch:
            if self._heartbeat_requested:
                await self._heartbeat()
            return 0
        await self._post("[" + ",".join(e.body for e in batch) + "]", len(batch))
        await self._outbox.mark_delivered(batch)
        self._heartbeat_requested = False
        return len(batch)

    async def _heartbeat(self) -> None:
        if not self._heartbeat_due():
            self._heartbeat_requested = False
            return
        await self._post("[]", 0)
        self._heartbeat_requested = False

    def _heartbeat_due(self) -> bool:
        last = self._last_success
        return last is None or self._clock() - last >= self._config.heartbeat_interval

    async def _post(self, envelopes_json: str, count: int) -> None:
        body = '{"envelopes":' + envelopes_json + "}"
        try:
            response = await self._client.post(
                self._config.endpoint,
                content=body.encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self._config.token}",
                    "Content-Type": "application/json",
                },
            )
        except httpx.HTTPError as error:
            raise FeedDeliveryError(
                f"Alıcıya ulaşılamadı ({type(error).__name__}).", None, count
            ) from None
        if not response.is_success:
            raise FeedDeliveryError(
                f"Alıcı isteği reddetti (HTTP {response.status_code}).",
                response.status_code,
                count,
            )
        self._last_success = self._clock()


async def run_feed_loop(
    dispatcher: Dispatcher,
    config: FeedConfig,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Teslim döngüsü: hatada üstel bekler, dolu partiden sonra beklemeden devam eder."""
    backoff = config.min_backoff_seconds
    while True:
        try:
            sent = await dispatcher.run_once()
        except Exception as error:
            status = error.status if isinstance(error, FeedDeliveryError) else None
            count = error.envelopes if isinstance(error, FeedDeliveryError) else 0
            logger.warning(
                "Besleme gönderilemedi (HTTP %s, %d zarf); %.0f sn sonra yeniden denenecek. [%s]",
                status if status is not None else "-",
                count,
                backoff,
                type(error).__name__,
            )
            await sleep(backoff)
            backoff = min(backoff * 2, config.max_backoff_seconds)
            continue
        backoff = config.min_backoff_seconds
        if sent >= config.batch_size:
            continue
        await sleep(config.poll_interval_seconds)
