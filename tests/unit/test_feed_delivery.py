"""Besleme teslimi: tek istek, geri çekilme, heartbeat ve sink yaşam döngüsü."""
import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone

import httpx
import pytest

from monitor_notify.feed import FeedConfig, FeedSink
from monitor_notify.feed.delivery import FeedDeliveryError, FeedDispatcher, run_feed_loop
from monitor_notify.feed.outbox import PendingEnvelope

CONFIG = FeedConfig("https://alici.example", "s3cret", "shop")


def envelope(external_id: str, version: int = 1, seq: int = 1) -> PendingEnvelope:
    body = {
        "external_id": external_id,
        "kind": "upsert",
        "observed_at": "2026-12-13T09:00:00+00:00",
        "payload": {"v": version},
    }
    return PendingEnvelope(external_id, seq, json.dumps(body, separators=(",", ":")))


class FakeOutbox:
    def __init__(self, items: list[PendingEnvelope] | None = None) -> None:
        self.items = list(items or [])
        self.marked: list[str] = []
        self.limits: list[int] = []

    async def pending(self, limit: int, max_bytes: int) -> list[PendingEnvelope]:
        self.limits.append(limit)
        return self.items[:limit]

    async def mark_delivered(self, sent) -> None:
        for item in sent:
            self.marked.append(item.external_id)
            self.items = [i for i in self.items if i.external_id != item.external_id]


class Recorder:
    """İstekleri kaydeden ve sırayla verilen durum kodlarıyla yanıtlayan taşıma."""

    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses) or [202]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(status, text="gizli-govde")

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += minutes * 60


def make(outbox: FakeOutbox, recorder: Recorder, clock: Callable[[], float] | None = None):
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    kwargs = {} if clock is None else {"clock": clock}
    return FeedDispatcher(outbox, client, CONFIG, **kwargs)


async def test_bekleyenler_bearer_tokenla_kaynak_yoluna_gonderilir():
    outbox = FakeOutbox([envelope("p-1", seq=1), envelope("p-2", seq=2)])
    recorder = Recorder()
    sent = await make(outbox, recorder).run_once()
    (request,) = recorder.requests
    assert str(request.url) == "https://alici.example/feeds/shop"
    assert request.headers["authorization"] == "Bearer s3cret"
    assert request.headers["content-type"] == "application/json"
    assert len(recorder.bodies[0]["envelopes"]) == 2
    assert outbox.marked == ["p-1", "p-2"] and sent == 2


async def test_basarisiz_istekte_satirlar_isaretlenmez():
    outbox = FakeOutbox([envelope("p-1")])
    with pytest.raises(FeedDeliveryError) as info:
        await make(outbox, Recorder(503)).run_once()
    assert outbox.marked == []
    assert info.value.status == 503
    assert "s3cret" not in str(info.value) and "gizli-govde" not in str(info.value)


async def test_aktarim_hatasi_feed_delivery_error_olur():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("baglanti yok")

    dispatcher = FeedDispatcher(
        FakeOutbox([envelope("p-1")]),
        httpx.AsyncClient(transport=httpx.MockTransport(boom)),
        CONFIG,
    )
    with pytest.raises(FeedDeliveryError) as info:
        await dispatcher.run_once()
    assert info.value.status is None and "s3cret" not in str(info.value)


async def test_yeniden_deneme_kuyrugu_yeniden_okur():
    outbox = FakeOutbox([envelope("p-1", version=1)])
    recorder = Recorder(503, 202)
    dispatcher = make(outbox, recorder)
    with pytest.raises(FeedDeliveryError):
        await dispatcher.run_once()
    outbox.items = [envelope("p-1", version=2, seq=2)]
    await dispatcher.run_once()
    assert recorder.bodies[1]["envelopes"][0]["payload"] == {"v": 2}


async def test_is_yoksa_istek_atilmaz():
    recorder = Recorder()
    assert await make(FakeOutbox(), recorder).run_once() == 0
    assert recorder.requests == []


async def test_heartbeat_bos_zarf_listesiyle_gider_ve_bir_kez_gider():
    recorder = Recorder()
    dispatcher = make(FakeOutbox(), recorder)
    dispatcher.request_heartbeat()
    await dispatcher.run_once()
    await dispatcher.run_once()
    assert recorder.bodies == [{"envelopes": []}]


async def test_bekleyen_parti_heartbeat_yerine_gecer():
    outbox = FakeOutbox([envelope("p-1")])
    recorder = Recorder()
    dispatcher = make(outbox, recorder)
    dispatcher.request_heartbeat()
    assert await dispatcher.run_once() == 1
    assert await dispatcher.run_once() == 0
    assert len(recorder.requests) == 1
    assert len(recorder.bodies[0]["envelopes"]) == 1


async def test_heartbeat_basarisizsa_istek_korunur():
    recorder = Recorder(503, 202)
    dispatcher = make(FakeOutbox(), recorder)
    dispatcher.request_heartbeat()
    with pytest.raises(FeedDeliveryError):
        await dispatcher.run_once()
    await dispatcher.run_once()
    assert recorder.bodies == [{"envelopes": []}, {"envelopes": []}]


async def test_heartbeat_en_fazla_on_dakikada_bir_gider():
    clock = Clock()
    recorder = Recorder()
    dispatcher = make(FakeOutbox(), recorder, clock)
    dispatcher.request_heartbeat()
    await dispatcher.run_once()  # t0: gider
    assert len(recorder.requests) == 1
    clock.advance(5)
    dispatcher.request_heartbeat()
    await dispatcher.run_once()  # t0+5 dk: aralık dolmadı, istek yok
    assert len(recorder.requests) == 1
    dispatcher.request_heartbeat()
    clock.advance(6)
    await dispatcher.run_once()  # t0+11 dk: gider
    assert len(recorder.requests) == 2
    await dispatcher.run_once()  # bayrak temizlendi
    assert len(recorder.requests) == 2


async def test_basarili_parti_heartbeat_araligini_sifirlar():
    clock = Clock()
    outbox = FakeOutbox()
    recorder = Recorder()
    dispatcher = make(outbox, recorder, clock)
    dispatcher.request_heartbeat()
    await dispatcher.run_once()  # t0: heartbeat
    clock.advance(8)
    outbox.items = [envelope("p-1")]
    await dispatcher.run_once()  # t0+8 dk: parti
    clock.advance(3)
    dispatcher.request_heartbeat()
    await dispatcher.run_once()  # t0+11 dk: son başarıdan 3 dk geçti, istek yok
    assert len(recorder.requests) == 2


def reject_when(marker: str, status: int):
    """Gövdesinde ``marker`` geçen her isteği ``status`` ile reddeden, kalanı kabul eden taşıma."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if marker.encode() in request.content:
            return httpx.Response(status, text="gizli-govde")
        return httpx.Response(202)

    return requests, handler


def make_with(outbox: FakeOutbox, handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return FeedDispatcher(outbox, client, CONFIG)


async def test_surekli_422_alan_zarf_ayrilir_digerleri_teslim_edilir(caplog):
    outbox = FakeOutbox(
        [envelope("p-1", seq=1), envelope("p-2", seq=2), envelope("p-3", seq=3)]
    )
    requests, handler = reject_when('"p-2"', 422)
    dispatcher = make_with(outbox, handler)
    with caplog.at_level(logging.ERROR, logger="monitor_notify.feed.delivery"):
        total = 0
        while outbox.items:
            total += await dispatcher.run_once()
    assert sorted(outbox.marked) == ["p-1", "p-2", "p-3"]
    assert total == 2  # p-2 gönderilmedi, yalnızca ayrıldı
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    text = errors[0].getMessage()
    assert "p-2" in text and "upsert" in text
    assert "s3cret" not in text and "gizli-govde" not in text and '"v"' not in text


async def test_tek_zarflik_413_ayrilir_ve_sonraki_urune_gecilir():
    outbox = FakeOutbox([envelope("dev", seq=1), envelope("p-2", seq=2)])
    requests, handler = reject_when('"dev"', 413)
    dispatcher = make_with(outbox, handler)
    sent = await dispatcher.run_once()
    assert outbox.marked == ["dev", "p-2"] and sent == 1


async def test_partide_422_yarilanir_basarida_boyut_geri_gelir():
    outbox = FakeOutbox([envelope(f"p-{i}", seq=i) for i in range(1, 9)])
    requests, handler = reject_when('"p-2"', 422)
    dispatcher = make_with(outbox, handler)
    first = await dispatcher.run_once()  # 8 -> 4 -> 2 -> 1: p-1 kabul edilir
    assert first == 1
    sizes = [len(json.loads(r.content)["envelopes"]) for r in requests]
    assert sizes == [8, 4, 2, 1]
    assert outbox.limits == [500, 4, 2, 1]
    await dispatcher.run_once()
    assert outbox.limits[4] == 500  # başarıdan sonra yapılandırılan boyut


async def test_401_asla_ayrilmaz_ve_error_loglanir(caplog):
    outbox = FakeOutbox([envelope("p-1")])
    dispatcher = make(outbox, Recorder(401))
    for _ in range(3):
        with pytest.raises(FeedDeliveryError) as info:
            await dispatcher.run_once()
        assert info.value.status == 401
    assert outbox.marked == [] and len(outbox.items) == 1

    sleeps, sleep = recording_sleep(1)
    with caplog.at_level(logging.ERROR, logger="monitor_notify.feed.delivery"):
        with pytest.raises(Boom):
            await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    assert any(r.levelno == logging.ERROR and "401" in r.getMessage() for r in caplog.records)
    assert outbox.marked == []


@pytest.mark.parametrize("status", [408, 429, 500, 503])
async def test_gecici_hatalarda_zarf_ayrilmaz(status):
    outbox = FakeOutbox([envelope("p-1")])
    dispatcher = make(outbox, Recorder(status))
    with pytest.raises(FeedDeliveryError):
        await dispatcher.run_once()
    assert outbox.marked == [] and outbox.limits == [500]


class Boom(Exception):
    pass


def recording_sleep(stop_after: int):
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= stop_after:
            raise Boom

    return sleeps, sleep


class ScriptedDispatcher:
    """Sırayla verilen sonuçları döner; ``Exception`` ise fırlatır."""

    def __init__(self, results: list[int | Exception]) -> None:
        self.results = list(results)
        self.calls = 0

    async def run_once(self) -> int:
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


async def test_dongu_hatada_ustel_bekler_300de_durur_basarida_sifirlanir():
    error = FeedDeliveryError("hata", status=503)
    dispatcher = ScriptedDispatcher([error] * 10 + [0, error])
    sleeps, sleep = recording_sleep(12)
    with pytest.raises(Boom):
        await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    assert sleeps == [2, 4, 8, 16, 32, 64, 128, 256, 300, 300, 2.0, 2]


async def test_dongu_beklenmeyen_hatada_da_durmaz():
    dispatcher = ScriptedDispatcher([RuntimeError("veritabani"), 0])
    sleeps, sleep = recording_sleep(2)
    with pytest.raises(Boom):
        await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    assert dispatcher.calls == 2 and sleeps == [2, 2.0]


async def test_dolu_partiden_sonra_beklemeden_devam_edilir():
    dispatcher = ScriptedDispatcher([CONFIG.batch_size, CONFIG.batch_size, 3])
    sleeps, sleep = recording_sleep(1)
    with pytest.raises(Boom):
        await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    assert dispatcher.calls == 3 and sleeps == [2.0]


class FakePool:
    async def fetch(self, *args, **kwargs):
        return []

    async def execute(self, *args, **kwargs):
        return "OK"


async def test_sink_dongusu_cikista_durur():
    recorder = Recorder()
    sink = FeedSink(pool=FakePool(), config=CONFIG, transport=httpx.MockTransport(recorder))
    async with sink.running():
        await asyncio.sleep(0)
        (task,) = [t for t in asyncio.all_tasks() if t.get_name() == "feed"]
        assert not task.done()
        sink.request_heartbeat()
    assert task.done()
    assert [t for t in asyncio.all_tasks() if t.get_name() == "feed" and not t.done()] == []


async def test_ayrilan_zarf_geri_cagirimla_bildirilir():
    outbox = FakeOutbox([envelope("p-1", seq=1), envelope("p-2", seq=2)])
    _, handler = reject_when('"p-2"', 422)
    calls: list[tuple[str, str, int]] = []

    async def on_set_aside(external_id: str, kind: str, status: int) -> None:
        calls.append((external_id, kind, status))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher = FeedDispatcher(outbox, client, CONFIG, on_set_aside=on_set_aside)
    while outbox.items:
        await dispatcher.run_once()
    assert calls == [("p-2", "upsert", 422)]


async def test_geri_cagirim_hatasi_teslimi_durdurmaz(caplog):
    outbox = FakeOutbox([envelope("p-1", seq=1), envelope("p-2", seq=2)])
    _, handler = reject_when('"p-1"', 413)

    async def on_set_aside(external_id: str, kind: str, status: int) -> None:
        raise RuntimeError("bozuk")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher = FeedDispatcher(outbox, client, CONFIG, on_set_aside=on_set_aside)
    with caplog.at_level(logging.ERROR, logger="monitor_notify.feed.delivery"):
        sent = await dispatcher.run_once()
    assert outbox.marked == ["p-1", "p-2"] and sent == 1
    assert any("geri çağırım" in r.getMessage() for r in caplog.records)


class OneRowPool(FakePool):
    """İlk okumada tek bekleyen satır döndüren havuz."""

    def __init__(self) -> None:
        self.rows = [
            {
                "external_id": "p-9",
                "kind": "upsert",
                "payload": '{"v": 1}',
                "observed_at": datetime(2026, 12, 13, tzinfo=timezone.utc),
                "seq": 1,
            }
        ]

    async def fetch(self, *args, **kwargs):
        rows, self.rows = self.rows, []
        return rows


async def test_sink_ayirma_geri_cagirimini_iletir():
    calls: list[tuple[str, str, int]] = []
    seen = asyncio.Event()

    async def on_set_aside(external_id: str, kind: str, status: int) -> None:
        calls.append((external_id, kind, status))
        seen.set()

    sink = FeedSink(
        pool=OneRowPool(),
        config=CONFIG,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(422 if b'"p-9"' in request.content else 202)
        ),
        on_set_aside=on_set_aside,
    )
    async with sink.running():
        await asyncio.wait_for(seen.wait(), timeout=2)
    assert calls == [("p-9", "upsert", 422)]


async def test_beklenmeyen_hata_izle_birlikte_loglanir(caplog):
    dispatcher = ScriptedDispatcher([RuntimeError("veritabani"), 0])
    _, sleep = recording_sleep(1)
    with caplog.at_level(logging.WARNING, logger="monitor_notify.feed.delivery"):
        with pytest.raises(Boom):
            await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    (record,) = [r for r in caplog.records if "gönderilemedi" in r.getMessage()]
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError


async def test_teslim_hatasi_izsiz_loglanir(caplog):
    dispatcher = ScriptedDispatcher([FeedDeliveryError("hata", status=503), 0])
    _, sleep = recording_sleep(1)
    with caplog.at_level(logging.WARNING, logger="monitor_notify.feed.delivery"):
        with pytest.raises(Boom):
            await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    (record,) = [r for r in caplog.records if "gönderilemedi" in r.getMessage()]
    assert not record.exc_info


@pytest.mark.parametrize(
    ("status", "level"),
    [
        (400, logging.ERROR),
        (401, logging.ERROR),
        (403, logging.ERROR),
        (404, logging.ERROR),
        (408, logging.WARNING),
        (413, logging.WARNING),
        (422, logging.WARNING),
        (429, logging.WARNING),
        (500, logging.WARNING),
        (503, logging.WARNING),
        (None, logging.WARNING),
    ],
)
async def test_kalici_4xx_error_digerleri_warning_loglanir(caplog, status, level):
    dispatcher = ScriptedDispatcher([FeedDeliveryError("hata", status=status), 0])
    _, sleep = recording_sleep(1)
    with caplog.at_level(logging.WARNING, logger="monitor_notify.feed.delivery"):
        with pytest.raises(Boom):
            await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    (record,) = [r for r in caplog.records if "gönderilemedi" in r.getMessage()]
    assert record.levelno == level


@pytest.mark.parametrize("status", [413, 422])
async def test_alici_bos_partiyi_de_reddederse_hicbir_sey_ayrilmaz(caplog, status):
    """Sözleşme kayması: alıcı her şeyi reddediyorsa zarf ayrılmaz, geri çekilinir."""
    outbox = FakeOutbox([envelope("p-1", seq=1), envelope("p-2", seq=2)])
    calls: list[str] = []

    async def on_set_aside(external_id: str, kind: str, status: int) -> None:
        calls.append(external_id)

    recorder = Recorder(status)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    dispatcher = FeedDispatcher(outbox, client, CONFIG, on_set_aside=on_set_aside)
    with caplog.at_level(logging.ERROR, logger="monitor_notify.feed.delivery"):
        with pytest.raises(FeedDeliveryError) as info:
            await dispatcher.run_once()
    assert info.value.status == status
    assert any("boş partiyi de reddetti" in r.getMessage() for r in caplog.records)
    assert outbox.marked == [] and calls == []
    assert len(outbox.items) == 2
    assert recorder.bodies[-1] == {"envelopes": []}  # yoklama boş partiyle yapıldı

    sleeps, sleep = recording_sleep(1)
    with pytest.raises(Boom):
        await run_feed_loop(dispatcher, CONFIG, sleep=sleep)
    assert sleeps == [CONFIG.min_backoff_seconds] and outbox.marked == []


async def test_yalnizca_bozuk_zarf_reddedilirse_yalnizca_o_ayrilir():
    outbox = FakeOutbox([envelope("p-1", seq=1), envelope("p-2", seq=2), envelope("p-3", seq=3)])
    requests, handler = reject_when('"p-2"', 422)
    dispatcher = make_with(outbox, handler)
    while outbox.items:
        await dispatcher.run_once()
    bodies = [json.loads(r.content) for r in requests]
    assert {"envelopes": []} in bodies  # ayırmadan önce boş partiyle yoklandı
    delivered = [e["external_id"] for b in bodies for e in b["envelopes"]]
    assert "p-1" in delivered and "p-3" in delivered
    assert sorted(outbox.marked) == ["p-1", "p-2", "p-3"]


async def test_yoklama_aktarim_hatasinda_zarf_ayrilmaz():
    outbox = FakeOutbox([envelope("p-1", seq=1)])

    def handler(request: httpx.Request) -> httpx.Response:
        if b'"p-1"' in request.content:
            return httpx.Response(422)
        raise httpx.ConnectError("baglanti yok")

    dispatcher = make_with(outbox, handler)
    with pytest.raises(FeedDeliveryError) as info:
        await dispatcher.run_once()
    assert info.value.status is None and outbox.marked == []
