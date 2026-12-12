"""Besleme outbox'ı: ürün başına son durum, içerik özeti, teslim sırası.

Telegram kuyruğundan ayrı bir tablodur (``feed_outbox``). Her ürün tek satırdır;
yeni durum eskinin üstüne yazılır ve satıra yeni bir ``seq`` verilir. Teslim,
gönderilen ``seq`` hâlâ satırdaki ``seq`` ise işaretlenir: uçuştayken değişen
ürün teslim edilmiş sayılmaz ve son haliyle yeniden gönderilir.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import asyncpg

from ..store.migrate import MigrationSource
from .envelope import SNAPSHOT_KEY, FeedItem, content_hash, jsonb_safe

FEED_MIGRATIONS = MigrationSource(prefix="feed/", directory=Path(__file__).parent / "migrations")

#: Tek ifadede yazılan en çok ürün sayısı.
ENQUEUE_CHUNK = 250

_UPSERT = """
INSERT INTO feed_outbox (external_id, kind, payload, content_hash, observed_at)
SELECT x.external_id, x.kind, x.payload, x.content_hash, x.observed_at
FROM jsonb_to_recordset($1::jsonb)
    AS x(external_id text, kind text, payload jsonb, content_hash text, observed_at timestamptz)
ON CONFLICT (external_id) DO UPDATE SET
    kind = EXCLUDED.kind,
    payload = EXCLUDED.payload,
    content_hash = EXCLUDED.content_hash,
    observed_at = EXCLUDED.observed_at,
    seq = nextval('feed_outbox_seq'),
    delivered_at = NULL
"""

# Canlı kimlikler SQL'de toplanır: on binlerce kimlik Python'a inip geri gitmez.
# COLLATE "C" sıralamayı veritabanı yerelinden bağımsız ve kararlı kılar.
_SNAPSHOT = f"""
INSERT INTO feed_outbox (external_id, kind, payload, content_hash, observed_at)
SELECT '{SNAPSHOT_KEY}', 'snapshot',
       jsonb_build_object('external_ids', jsonb_agg(external_id ORDER BY external_id COLLATE "C")),
       NULL, $1
FROM feed_outbox
WHERE kind = 'upsert'
HAVING count(*) > 0
ON CONFLICT (external_id) DO UPDATE SET
    kind = EXCLUDED.kind,
    payload = EXCLUDED.payload,
    content_hash = NULL,
    observed_at = EXCLUDED.observed_at,
    seq = nextval('feed_outbox_seq'),
    delivered_at = NULL
RETURNING 1
"""

_MARK_DELIVERED = """
UPDATE feed_outbox SET delivered_at = now()
FROM unnest($1::text[], $2::bigint[]) AS s(id, seq)
WHERE feed_outbox.external_id = s.id AND feed_outbox.seq = s.seq
"""


@dataclass(frozen=True, slots=True)
class PendingEnvelope:
    """Teslim bekleyen bir zarf; ``body`` alıcıya gidecek JSON'dur."""

    external_id: str
    seq: int
    body: str


def _body(row: asyncpg.Record) -> str:
    envelope: dict[str, object] = {
        "external_id": row["external_id"],
        "kind": row["kind"],
        "observed_at": row["observed_at"].isoformat(),
    }
    if row["payload"] is not None:
        envelope["payload"] = json.loads(row["payload"])
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))


def _row_json(item: FeedItem) -> dict[str, object]:
    payload = None if item.payload is None else jsonb_safe(item.payload)
    return {
        "external_id": item.external_id,
        "kind": item.kind,
        "payload": payload,
        "content_hash": None if item.payload is None else content_hash(item.payload),
        "observed_at": item.observed_at.isoformat(),
    }


class FeedOutbox:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def hashes(self) -> dict[str, str]:
        """Canlı (``upsert``) satırların ``external_id -> content_hash`` eşlemesi."""
        rows = await self._pool.fetch(
            "SELECT external_id, content_hash FROM feed_outbox WHERE kind = 'upsert'"
        )
        return {row["external_id"]: row["content_hash"] for row in rows}

    async def enqueue(self, items: Sequence[FeedItem]) -> int:
        """Ürün durumlarını yazar; aynı kimlik tekrarlanırsa sonuncusu geçerlidir.

        Her yazım satıra yeni bir ``seq`` verir ve teslim işaretini temizler; bu yüzden
        çağıran yalnızca değişen, yeni ya da kaldırılan ürünleri vermelidir.
        Yazılan ürün sayısını döner.
        """
        latest = {item.external_id: item for item in items}
        rows = [_row_json(item) for item in latest.values()]
        for start in range(0, len(rows), ENQUEUE_CHUNK):
            chunk = rows[start : start + ENQUEUE_CHUNK]
            await self._pool.execute(_UPSERT, json.dumps(chunk, ensure_ascii=False))
        return len(rows)

    async def enqueue_snapshot(self, observed_at: datetime) -> bool:
        """Canlı kimliklerin anlık görüntüsünü yazar; canlı ürün yoksa yazmaz."""
        row = await self._pool.fetchrow(_SNAPSHOT, observed_at)
        return row is not None

    async def resync_due(self, now: datetime, every: timedelta) -> bool:
        """Anlık görüntü yoksa ya da en az ``every`` eskiyse doğru."""
        last = await self._pool.fetchval(
            "SELECT observed_at FROM feed_outbox WHERE external_id = $1", SNAPSHOT_KEY
        )
        return last is None or now - last >= every

    async def pending(self, limit: int, max_bytes: int) -> list[PendingEnvelope]:
        """Teslim bekleyen zarflar, ``seq`` sırasıyla.

        Toplam ``body`` boyutu ``max_bytes``'ı aşacak satırdan önce durur; bekleyen
        varsa en az bir satır her zaman döner (tek büyük zarf takılı kalmasın).
        """
        rows = await self._pool.fetch(
            """
            SELECT external_id, kind, payload, observed_at, seq
            FROM feed_outbox WHERE delivered_at IS NULL
            ORDER BY seq LIMIT $1
            """,
            limit,
        )
        batch: list[PendingEnvelope] = []
        used = 0
        for row in rows:
            body = _body(row)
            size = len(body.encode("utf-8"))
            if batch and used + size > max_bytes:
                break
            batch.append(PendingEnvelope(row["external_id"], row["seq"], body))
            used += size
        return batch

    async def mark_delivered(self, sent: Sequence[PendingEnvelope]) -> None:
        """Yalnızca ``seq``'i hâlâ gönderilenle aynı olan satırları teslim işaretler."""
        if not sent:
            return
        await self._pool.execute(
            _MARK_DELIVERED, [e.external_id for e in sent], [e.seq for e in sent]
        )
