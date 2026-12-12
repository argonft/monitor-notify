"""Besleme outbox'ı: ürün başına son durum, içerik özeti, teslim sırası."""
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from monitor_notify.feed import FEED_MIGRATIONS, FeedOutbox
from monitor_notify.feed.envelope import FeedItem, content_hash
from monitor_notify.store.migrate import NOTIFY_MIGRATIONS, migrate

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 13, 9, tzinfo=UTC)
MIB = 1024 * 1024


@pytest_asyncio.fixture
async def outbox(feed_pool) -> FeedOutbox:
    return FeedOutbox(feed_pool)


async def test_iki_kez_degisen_urun_bir_kez_son_haliyle_bekler(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 1})])
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 2})])
    [only] = await outbox.pending(500, 8 * MIB)
    assert json.loads(only.body)["payload"] == {"v": 2}


async def test_ucustayken_degisen_urun_teslim_edildi_sayilmaz(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 1})])
    in_flight = await outbox.pending(500, 8 * MIB)
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 2})])
    await outbox.mark_delivered(in_flight)
    [again] = await outbox.pending(500, 8 * MIB)
    assert json.loads(again.body)["payload"] == {"v": 2}


async def test_nul_ve_nan_iceren_payload_temizlenip_yazilir(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"d": "a\x00b", "n": float("nan")})])
    [row] = await outbox.pending(500, 8 * MIB)
    assert json.loads(row.body)["payload"] == {"d": "ab", "n": None}
    assert (await outbox.hashes())["p-1"] == content_hash({"d": "ab", "n": None})


async def test_ayni_turda_tekrarlanan_kimlik_sonuncusuyla_yazilir(outbox):
    count = await outbox.enqueue(
        [FeedItem("p-1", "upsert", NOW, {"v": 1}), FeedItem("p-1", "upsert", NOW, {"v": 2})]
    )
    [only] = await outbox.pending(500, 8 * MIB)
    assert count == 1
    assert json.loads(only.body)["payload"] == {"v": 2}


async def test_parca_sinirini_asan_toplu_yazim_hepsini_yazar(outbox):
    items = [FeedItem(f"p-{n:04d}", "upsert", NOW, {"n": n}) for n in range(600)]
    assert await outbox.enqueue(items) == 600
    assert len(await outbox.pending(1000, 8 * MIB)) == 600


async def test_bos_liste_hicbir_sey_yazmaz(outbox):
    assert await outbox.enqueue([]) == 0
    assert await outbox.pending(500, 8 * MIB) == []


async def test_teslim_edilen_satir_beklemez_ozeti_kalir(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 1})])
    sent = await outbox.pending(500, 8 * MIB)
    await outbox.mark_delivered(sent)
    assert await outbox.pending(500, 8 * MIB) == []
    assert (await outbox.hashes())["p-1"] == content_hash({"v": 1})


async def test_bos_teslim_listesi_hata_vermez(outbox):
    await outbox.mark_delivered([])


async def test_removed_ve_snapshot_ozetlerde_yer_almaz(outbox):
    await outbox.enqueue(
        [FeedItem("p-1", "upsert", NOW, {"v": 1}), FeedItem("p-2", "removed", NOW)]
    )
    await outbox.enqueue_snapshot(NOW)
    assert set(await outbox.hashes()) == {"p-1"}


async def test_snapshot_canli_kimlikleri_listeler_ve_en_son_gider(outbox):
    await outbox.enqueue(
        [
            FeedItem("p-2", "upsert", NOW, {}),
            FeedItem("p-1", "upsert", NOW, {}),
            FeedItem("p-3", "removed", NOW),
        ]
    )
    assert await outbox.enqueue_snapshot(NOW) is True
    rows = await outbox.pending(500, 8 * MIB)
    last = json.loads(rows[-1].body)
    assert last["kind"] == "snapshot" and last["payload"] == {"external_ids": ["p-1", "p-2"]}


async def test_canli_urun_yoksa_snapshot_yazilmaz(outbox):
    assert await outbox.enqueue_snapshot(NOW) is False
    assert await outbox.pending(500, 8 * MIB) == []


async def test_yalniz_removed_varsa_snapshot_yazilmaz(outbox):
    await outbox.enqueue([FeedItem("p-1", "removed", NOW)])
    assert await outbox.enqueue_snapshot(NOW) is False


async def test_snapshot_tekrar_yazilinca_tek_satir_kalir_ve_yeniden_bekler(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {})])
    await outbox.enqueue_snapshot(NOW)
    await outbox.mark_delivered(await outbox.pending(500, 8 * MIB))
    await outbox.enqueue([FeedItem("p-2", "upsert", NOW, {})])
    await outbox.enqueue_snapshot(NOW)
    rows = [json.loads(r.body) for r in await outbox.pending(500, 8 * MIB)]
    snapshots = [r for r in rows if r["kind"] == "snapshot"]
    assert len(snapshots) == 1
    assert snapshots[0]["payload"] == {"external_ids": ["p-1", "p-2"]}


async def test_resync_zamani_snapshottan_sayilir(outbox):
    assert await outbox.resync_due(NOW, timedelta(hours=24)) is True
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {})])
    await outbox.enqueue_snapshot(NOW)
    assert await outbox.resync_due(NOW + timedelta(hours=23), timedelta(hours=24)) is False
    assert await outbox.resync_due(NOW + timedelta(hours=24), timedelta(hours=24)) is True


async def test_bekleyenler_adet_ve_bayt_sinirina_uyar(outbox):
    pad = "x" * 1024
    await outbox.enqueue([FeedItem(f"p-{n}", "upsert", NOW, {"pad": pad}) for n in range(3)])
    assert len(await outbox.pending(2, 8 * MIB)) == 2
    assert len(await outbox.pending(500, 1500)) == 1
    assert len(await outbox.pending(500, 10)) == 1


async def test_bekleyenler_seq_sirasiyla_gelir(outbox):
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {})])
    await outbox.enqueue([FeedItem("p-2", "upsert", NOW, {})])
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, {"v": 2})])
    rows = await outbox.pending(500, 8 * MIB)
    assert [r.external_id for r in rows] == ["p-2", "p-1"]
    assert rows[0].seq < rows[1].seq


async def test_zarf_observed_at_saat_dilimiyle_ve_removed_payloadsiz_yazilir(outbox):
    await outbox.enqueue([FeedItem("p-1", "removed", NOW)])
    [row] = await outbox.pending(500, 8 * MIB)
    assert json.loads(row.body) == {
        "external_id": "p-1",
        "kind": "removed",
        "observed_at": "2026-12-13T09:00:00+00:00",
    }
    assert " " not in row.body


async def test_besleme_migrationi_ayri_onekle_izlenir(clean_pool):
    applied = await migrate(clean_pool, NOTIFY_MIGRATIONS, FEED_MIGRATIONS)
    assert "feed/001_feed_outbox.sql" in applied


async def test_vekil_karakter_ve_decimal_iceren_payload_yazilir(outbox):
    payload = {"d": "a\ud800b", "p": Decimal("12.50"), "n": Decimal("3")}
    await outbox.enqueue([FeedItem("p-1", "upsert", NOW, payload)])
    [row] = await outbox.pending(500, 8 * MIB)
    assert json.loads(row.body)["payload"] == {"d": "a�b", "p": 12.5, "n": 3}
    assert (await outbox.hashes())["p-1"] == content_hash(payload)


async def test_bir_bozuk_urun_251_urunluk_toplu_yazimda_digerlerini_dusurmez(outbox):
    items = [FeedItem(f"p-{n:03d}", "upsert", NOW, {"n": n}) for n in range(251)]
    items[100] = FeedItem("p-100", "upsert", NOW, {"d": "\ud800", "p": Decimal("1.5")})
    assert await outbox.enqueue(items) == 251
    assert len(await outbox.pending(1000, 8 * MIB)) == 251
