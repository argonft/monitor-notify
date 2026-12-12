"""Alıcıya ürün durumu besleyen outbox katmanı (opsiyonel, ``feed/`` önekiyle)."""
from .config import FeedConfig
from .delivery import FeedDeliveryError, FeedDispatcher, run_feed_loop
from .envelope import SNAPSHOT_KEY, FeedItem, content_hash
from .outbox import FEED_MIGRATIONS, FeedOutbox
from .sink import FeedSink

__all__ = [
    "FEED_MIGRATIONS",
    "SNAPSHOT_KEY",
    "FeedConfig",
    "FeedDeliveryError",
    "FeedDispatcher",
    "FeedItem",
    "FeedOutbox",
    "FeedSink",
    "content_hash",
    "run_feed_loop",
]
