"""Besleme sink'inin ayarları: alıcı adresi, token ve teslim sayıları."""
from __future__ import annotations

import re
from dataclasses import dataclass

#: Alıcının tek istekte kabul ettiği en çok zarf sayısı.
MAX_BATCH_SIZE = 500

#: Alıcının gövde sınırı 16 MiB; zarf payı için istemci sınırı bunun altında kalmalı.
MAX_BATCH_BYTES_LIMIT = 15 * 1024 * 1024

_SOURCE = re.compile(r"[a-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class FeedConfig:
    url: str
    token: str
    source: str
    batch_size: int = MAX_BATCH_SIZE
    max_batch_bytes: int = 8 * 1024 * 1024
    timeout_seconds: float = 30.0
    poll_interval_seconds: float = 2.0
    min_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 300.0
    #: İki heartbeat arasındaki en kısa süre (son başarılı istekten itibaren).
    heartbeat_interval: float = 600.0

    def __post_init__(self) -> None:
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("Besleme adresi http:// ya da https:// ile başlamalı.")
        if not self.token.strip():
            raise ValueError("Besleme token'ı boş olamaz.")
        if not _SOURCE.fullmatch(self.source):
            raise ValueError("Besleme kaynağı yalnızca [a-z0-9_-] karakterlerinden oluşmalı.")
        if not 1 <= self.batch_size <= MAX_BATCH_SIZE:
            raise ValueError(f"batch_size 1-{MAX_BATCH_SIZE} aralığında olmalı.")
        if not 1 <= self.max_batch_bytes <= MAX_BATCH_BYTES_LIMIT:
            raise ValueError(f"max_batch_bytes 1-{MAX_BATCH_BYTES_LIMIT} aralığında olmalı.")
        if self.heartbeat_interval < 0:
            raise ValueError("heartbeat_interval negatif olamaz.")

    @property
    def endpoint(self) -> str:
        return f"{self.url.rstrip('/')}/feeds/{self.source}"

    def __repr__(self) -> str:
        return (
            f"FeedConfig(url={self.url!r}, token='***', source={self.source!r}, "
            f"batch_size={self.batch_size!r})"
        )
