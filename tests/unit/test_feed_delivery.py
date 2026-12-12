"""Besleme teslimi: tek istek, geri çekilme, heartbeat ve sink yaşam döngüsü."""
import asyncio
import json
from collections.abc import Callable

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

    async def pending(self, limit: int, max_bytes: int) -> list[PendingEnvelope]:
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
