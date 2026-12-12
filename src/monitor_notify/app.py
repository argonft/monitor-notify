"""Bildirim katmanını tek nesnede toplar: hedef kaydı, bot ve outbox döngüsü.

Retailer yalnızca bağlantıyı kurar::

    notify = NotifyApp(pool=pool, profile=PROFILE, source=source, config=config)
    async with notify.running():
        await scrape_loop(...)
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator, Awaitable, Callable, Protocol, Sequence

import asyncpg

from .bot.commands import CommandService
from .bot.extra import ExtraCommand, validate_extra_commands
from .bot.handlers import build_application
from .config import NotifyConfig
from .delivery.telegram import RateLimiter, TelegramNotifier
from .outbox import OutboxDispatcher
from .ports import EventSource
from .profile import RetailerProfile
from .store.notify_store import NotifyStore

logger = logging.getLogger(__name__)


class TargetStore(Protocol):
    async def ensure_target(
        self, chat_id, *, receives_notifications=True, can_manage=True, title=None
    ) -> None: ...


class Dispatcher(Protocol):
    async def run_once(self) -> int: ...


class AdminNotifier(Protocol):
    async def send(self, chat_id: int, message: str) -> bool: ...


async def register_targets(store: TargetStore, config: NotifyConfig) -> None:
    """Yapılandırmadaki admin ve kanal hedeflerini yazar.

    Admin her zaman komut yetkisine sahiptir. Kanal tanımlıysa bildirimler
    yalnızca oraya gider; aksi halde admin sohbetine.
    """
    await store.ensure_target(
        config.admin_chat_id,
        receives_notifications=config.channel_id is None,
        can_manage=True,
    )
    if config.channel_id is not None:
        await store.ensure_target(
            config.channel_id, receives_notifications=True, can_manage=False
        )
        logger.info("Duyuru kanalı hedefi kayıtlı: %s", config.channel_id)


#: Bu kadar ardışık başarısız turdan sonra admin'e bir kez haber verilir
#: (2 sn aralıkla ~1 dakika). Kalıcı bir hata kuyruğu sessizce durdurmamalı.
STUCK_THRESHOLD = 30

StuckHandler = Callable[[Exception], Awaitable[None]]


def stuck_alert(error: Exception, *, failures: int) -> str:
    """Admin'e giden teşhis; hata mesajı değil yalnızca türü yazılır."""
    return (
        f"⚠️ Bildirim kuyruğu {failures} turdur işlenemiyor ({type(error).__name__}).\n\n"
        "Bildirimler kaybolmadı, kuyrukta bekliyor. Ayrıntı için servis loglarına bak; "
        "sorun düzelince gönderim kendiliğinden devam eder."
    )


async def run_outbox_loop(
    dispatcher: Dispatcher,
    interval: float,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_stuck: StuckHandler | None = None,
    stuck_threshold: int = STUCK_THRESHOLD,
) -> None:
    """Kuyruğu sürekli boşaltır; tek bir turun hatası döngüyü durdurmaz.

    Hata kalıcıysa (aynı bozuk kayıt her turda patlıyorsa) ``on_stuck`` eşik
    aşılınca bir kez çağrılır; başarılı bir turdan sonra sayaç sıfırlanır.
    """
    failures = 0
    while True:
        try:
            await dispatcher.run_once()
            failures = 0
        except Exception as error:  # noqa: BLE001 - bildirim hatası servisi düşürmemeli
            failures += 1
            logger.exception("Bildirim turu başarısız (%d. ardışık).", failures)
            if on_stuck is not None and failures == stuck_threshold:
                await _notify_stuck(on_stuck, error)
        await sleep(interval)


async def _notify_stuck(on_stuck: StuckHandler, error: Exception) -> None:
    try:
        await on_stuck(error)
    except Exception:  # noqa: BLE001 - uyarı gönderilemese de döngü sürmeli
        logger.exception("Takılan kuyruk uyarısı gönderilemedi.")


class NotifyApp:
    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        profile: RetailerProfile,
        source: EventSource,
        config: NotifyConfig,
        extra_commands: Sequence[ExtraCommand] = (),
    ) -> None:
        self._profile = profile
        self._source = source
        self._config = config
        self._extras = validate_extra_commands(extra_commands)
        self.store = NotifyStore(pool)
        self._notifier: AdminNotifier | None = None

    async def alert_admins(self, text: str) -> int:
        """Yönetici sohbetlerine düz metin gönderir; ulaşan sohbet sayısını döner.

        Yalnızca ``running()`` içinde kullanılabilir (bot o zaman kuruludur). Gönderim
        hatası istisna fırlatmaz, sayılmaz.

        Raises:
            RuntimeError: Uygulama çalışmıyorsa.
        """
        notifier = self._notifier
        if notifier is None:
            raise RuntimeError("NotifyApp çalışmıyor; alert_admins yalnızca running() içinde.")
        sent = 0
        for chat_id in await self.store.list_admin_chats():
            if await notifier.send(chat_id, text):
                sent += 1
        return sent

    @asynccontextmanager
    async def running(self) -> AsyncIterator[NotifyApp]:
        """Bot polling'i ve outbox döngüsünü başlatır; çıkışta düzgünce durdurur.

        Çıkış anında yarıda kalan bildirim işaretlenmediği için sonraki
        açılışta yeniden gönderilir.
        """
        await register_targets(self.store, self._config)
        service = CommandService(self.store, profile=self._profile, extra_commands=self._extras)
        application = build_application(
            self._config.bot_token,
            service,
            extra_commands=self._extras,
            allowed_chat_ids=self.store.list_admin_chats,
            proxy_url=self._config.proxy_url,
        )
        notifier = TelegramNotifier(application.bot, limiter=RateLimiter())
        dispatcher = OutboxDispatcher(
            source=self._source,
            store=self.store,
            notifier=notifier,
            profile=self._profile,
            max_per_cycle=self._config.max_per_cycle,
        )

        async def alert_stuck(error: Exception) -> None:
            await self.alert_admins(stuck_alert(error, failures=STUCK_THRESHOLD))

        await application.initialize()
        await application.start()
        await application.updater.start_polling(drop_pending_updates=True)
        self._notifier = notifier
        task = asyncio.create_task(
            run_outbox_loop(
                dispatcher, self._config.poll_interval_seconds, on_stuck=alert_stuck
            ),
            name="notifier",
        )
        try:
            yield self
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._notifier = None
            await application.updater.stop()
            await application.stop()
            await application.shutdown()
