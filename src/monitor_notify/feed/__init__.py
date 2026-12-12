"""Alıcıya ürün durumu besleyen outbox katmanı (opsiyonel, ``feed/`` önekiyle)."""
from .envelope import SNAPSHOT_KEY, FeedItem, content_hash
from .outbox import FEED_MIGRATIONS, FeedOutbox

__all__ = ["FEED_MIGRATIONS", "SNAPSHOT_KEY", "FeedItem", "FeedOutbox", "content_hash"]
