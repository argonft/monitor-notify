"""Besleme teslimi: outbox'tan tek istekle alıcıya, geri çekilmeli yeniden deneme.

Aynı anda en fazla bir istek uçuştadır: ``run_feed_loop`` tek görevdir ve her turda
bir ``run_once`` çağırır. Her denemede kuyruk yeniden okunur; böylece başarısız
bir partinin ürünü bu arada değiştiyse son hali gider.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import httpx

from .config import FeedConfig
from .outbox import PendingEnvelope

logger = logging.getLogger(__name__)


#: Aynı isteğin yeniden denenmesiyle asla düzelmeyen yanıtlar: alıcı gövdeyi bütün olarak
#: doğrular, bu yüzden tek bozuk (422) ya da aşırı büyük (413) zarf partiyi sonsuza dek tıkar.
_REJECTED_STATUSES = frozenset({413, 422})


#: Kendiliğinden düzelebilen 4xx'ler; kalan 4xx (401, 403, 404 gibi) yapılandırma
#: hatasıdır, insan müdahalesi ister.
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 429})


def _log_level(status: int | None) -> int:
    """Teslim hatasının log düzeyi: kalıcı 4xx ERROR, geri kalan WARNING."""
    if status is None or not 400 <= status < 500:
        return logging.WARNING
    if status in _TRANSIENT_CLIENT_STATUSES or status in _REJECTED_STATUSES:
        return logging.WARNING
    return logging.ERROR


class FeedDeliveryError(RuntimeError):
    """Teslim başarısız; mesaj token'ı ve yanıt gövdesini asla taşımaz."""

    def __init__(self, message: str, status: int | None = None, envelopes: int = 0) -> None:
        super().__init__(message)
        self.status = status
        self.envelopes = envelopes


#: Ayrılan zarfı çağırana bildirir: ``(external_id, kind, HTTP durumu)``. Alıcı her şeyi
#: reddediyorsa (sözleşme kayması) yalnızca ERROR logu kalmasın, çağıran uyarı verebilsin.
SetAsideCallback = Callable[[str, str, int], Awaitable[None]]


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
        on_set_aside: SetAsideCallback | None = None,
    ) -> None:
        self._outbox = outbox
        self._on_set_aside = on_set_aside
        self._client = client
        self._config = config
        self._clock = clock
        self._heartbeat_requested = False
        self._last_success: float | None = None
        self._limit = config.batch_size

    def request_heartbeat(self) -> None:
        """Heartbeat ister; ``run_once`` yalnızca aralık dolduysa gönderir."""
        self._heartbeat_requested = True

    async def run_once(self) -> int:
        """Bir parti (ya da heartbeat) gönderir; gönderilen zarf sayısını döner.

        Alıcı partiyi 422/413 ile reddederse parti yarıya indirilip hemen yeniden denenir;
        tek zarfa inip yine reddedilen zarf, alıcı boş partiyi kabul ediyorsa ayrılır
        (teslim edilmiş işaretlenir, ERROR loglanır) ve sıradakine geçilir. Boş partiyi de
        reddeden alıcı bozuktur: hiçbir şey ayrılmaz, hata fırlatılır (geri çekilme).
        Başarı parti boyutunu yapılandırılana döndürür.
        """
        while True:
            batch = await self._outbox.pending(self._limit, self._config.max_batch_bytes)
            if not batch:
                if self._heartbeat_requested:
                    await self._heartbeat()
                return 0
            try:
                await self._post("[" + ",".join(e.body for e in batch) + "]", len(batch))
            except FeedDeliveryError as error:
                if error.status not in _REJECTED_STATUSES:
                    raise
                if len(batch) > 1:
                    self._limit = len(batch) // 2
                else:
                    await self._probe_receiver(error)
                    await self._set_aside(batch[0], error.status or 0)
                continue
            await self._outbox.mark_delivered(batch)
            self._limit = self._config.batch_size
            self._heartbeat_requested = False
            return len(batch)

    async def _probe_receiver(self, rejection: FeedDeliveryError) -> None:
        """Tek zarfı ayırmadan önce alıcıyı boş partiyle yoklar (sözleşme kayması koruması).

        Alıcı boş partiyi de reddediyorsa (2xx dışı) ya da ulaşılamıyorsa sorun zarfta değil
        alıcıdadır: ilk reddin durumuyla ``FeedDeliveryError`` fırlatılır, zarf kuyrukta kalır.
        """
        try:
            await self._post("[]", 0)
        except FeedDeliveryError as error:
            if error.status is not None:
                logger.error(
                    "Alıcı boş partiyi de reddetti (HTTP %s): sözleşme kayması ya da bozuk "
                    "alıcı; hiçbir zarf ayrılmadı, geri çekilinecek.",
                    error.status,
                )
            raise FeedDeliveryError(
                "Alıcı boş partiyi de reddetti; zarf ayrılmadı, alıcı bozuk sayıldı "
                f"(HTTP {rejection.status}, yoklama HTTP {error.status or '-'}).",
                rejection.status if error.status is not None else None,
                1,
            ) from None

    async def _set_aside(self, envelope: PendingEnvelope, status: int) -> None:
        """Alıcının kabul etmediği tek zarfı teslim edilmiş işaretler; gövdeyi loglamaz.

        ``on_set_aside`` verildiyse işaretlemeden sonra çağrılır; hatası teslimi durdurmaz.
        """
        try:
            kind = json.loads(envelope.body).get("kind", "?")
        except ValueError:
            kind = "?"
        logger.error(
            "Besleme zarfı alıcı tarafından reddedildi (HTTP %s) ve atlandı: external_id=%s kind=%s",
            status,
            envelope.external_id,
            kind,
        )
        await self._outbox.mark_delivered([envelope])
        if self._on_set_aside is None:
            return
        try:
            await self._on_set_aside(envelope.external_id, str(kind), status)
        except Exception as error:
            logger.error(
                "Ayrılan zarf için geri çağırım başarısız: external_id=%s [%s]",
                envelope.external_id,
                type(error).__name__,
            )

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
            delivery = isinstance(error, FeedDeliveryError)
            status = error.status if isinstance(error, FeedDeliveryError) else None
            count = error.envelopes if isinstance(error, FeedDeliveryError) else 0
            logger.log(
                _log_level(status),
                "Besleme gönderilemedi (HTTP %s, %d zarf); %.0f sn sonra yeniden denenecek. [%s]",
                status if status is not None else "-",
                count,
                backoff,
                type(error).__name__,
                # FeedDeliveryError token ve gövde taşımaz, izi gereksiz; beklenmeyen hata
                # (veritabanı, kod hatası) ise izsiz teşhis edilemez.
                exc_info=not delivery,
            )
            await sleep(backoff)
            backoff = min(backoff * 2, config.max_backoff_seconds)
            continue
        backoff = config.min_backoff_seconds
        if sent >= config.batch_size:
            continue
        await sleep(config.poll_interval_seconds)
