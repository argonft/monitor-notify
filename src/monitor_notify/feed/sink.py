"""Besleme sink'i: outbox, HTTP istemcisi ve teslim görevi tek çatı altında."""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import httpx

from .config import FeedConfig
from .delivery import FeedDispatcher, SetAsideCallback, run_feed_loop
from .outbox import FeedOutbox


class FeedSink:
    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        config: FeedConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        on_set_aside: SetAsideCallback | None = None,
    ) -> None:
        self.outbox = FeedOutbox(pool)
        self._on_set_aside = on_set_aside
        self._config = config
        self._transport = transport
        self._dispatcher: FeedDispatcher | None = None
        self._heartbeat_before_start = False

    def request_heartbeat(self) -> None:
        """Alıcıya "yaşıyorum" bildirimi ister; sıklık ``heartbeat_interval`` ile sınırlıdır."""
        if self._dispatcher is None:
            self._heartbeat_before_start = True
        else:
            self._dispatcher.request_heartbeat()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        client = httpx.AsyncClient(timeout=self._config.timeout_seconds, transport=self._transport)
        dispatcher = FeedDispatcher(
            self.outbox, client, self._config, on_set_aside=self._on_set_aside
        )
        if self._heartbeat_before_start:
            dispatcher.request_heartbeat()
        self._dispatcher = dispatcher
        task = asyncio.create_task(run_feed_loop(dispatcher, self._config), name="feed")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._dispatcher = None
            await client.aclose()
