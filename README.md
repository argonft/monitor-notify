# monitor-notify

Stok ve fiyat takip botları için paylaşılan Telegram bildirim katmanı:
outbox kuyruğu, marka/kelime/kategori kuralları, duyuru kanalı yönetimi,
görselli bildirimler ve yönetim komutları.

Her retailer kendi process'i, veritabanı ve Telegram botuyla çalışır; bu paket
yalnızca kodu paylaşır.

## Kurulum

```
monitor-notify @ git+https://github.com/argonft/monitor-notify@v0.4.0
```

Geliştirirken: `pip install -e ../notify`

## Retailer entegrasyonu

Retailer üç şey sağlar:

1. **`EventSource`** — bekleyen bildirimleri `Notification` olarak döner, gönderilenleri işaretler.
2. **`RetailerProfile`** — mağaza adı, varyant ismi ("Beden", "Gramaj"), acil olay türleri, buton metni.
   Kullanıcının ürünleri tek tek takibe aldığı bir retailer'da `notify_without_rules=True`
   ver: hiç `/watch` kuralı yokken de bildirimler gider (varsayılan: kural yoksa gönderilmez).
3. **Migration kaynağı** — kendi şeması; kütüphanenin tabloları `NOTIFY_MIGRATIONS` ile gelir.

```python
from monitor_notify import (
    NOTIFY_MIGRATIONS, ExtraCommand, MigrationSource, NotifyApp, NotifyConfig,
    RetailerProfile, migrate,
)

await migrate(pool, NOTIFY_MIGRATIONS, MigrationSource(prefix="", directory=MY_MIGRATIONS))

notify = NotifyApp(
    pool=pool,
    profile=RetailerProfile(name="shop.example"),
    source=MyEventSource(pool),
    config=NotifyConfig(bot_token=TOKEN, admin_chat_id=ADMIN_ID, channel_id=CHANNEL_ID),
    extra_commands=[ExtraCommand("find", "/find <kelime> — stok durumu", find)],
)
async with notify.running():
    await scrape_forever()
```

`EventSource` uygulamanı hazır sözleşme testiyle doğrula:

```python
from monitor_notify.testing import check_event_source_contract

await check_event_source_contract(MyEventSource(pool))
```

## Ortak komutlar

`/watch`, `/mute`, `/rules`, `/unwatch`, `/targets`, `/addtarget`, `/rmtarget`,
`/chatid`, `/help`. Kanaldan bota forward edilen mesaj kanal id'sini verir.

## Besleme (feed) sink'i

Telegram'ın yanında ikinci bir sink: ürün durumlarını kendi outbox'ından (`feed_outbox`,
Telegram kuyruğundan bağımsız) bir alıcıya HTTP ile iletir. İsteğe bağlıdır; şema
yalnızca `FEED_MIGRATIONS` migrate edilirse oluşur.

**Alıcı sözleşmesi.** `POST <url>/feeds/<source>`, `Authorization: Bearer <token>`,
gövde `{"envelopes": [...]}`; istek başına en çok 500 zarf, başarıda 202. Zarf alanları:

- `external_id`: ürün kimliği (1-200 karakter);
- `kind`: `upsert`, `removed` ya da `snapshot`;
- `observed_at`: saat dilimli zaman;
- `payload`: `upsert` için zorunlu, `removed` için yok; `snapshot` için
  `{"external_ids": [...]}` (canlı ürünlerin tam listesi).

`{"envelopes": []}` bir heartbeat'tir: "izleyici yaşıyor" demektir.

**Ürün başına son durum.** Outbox'ta her ürün tek satırdır; yeni durum eskinin üstüne
yazılır ve satıra yeni bir `seq` verilir. Teslim, gönderilen `seq` hâlâ satırdaki `seq`
ise işaretlenir; uçuştayken değişen ürün teslim edilmiş sayılmaz, son haliyle yeniden
gider. `enqueue` yalnızca değişen, yeni ya da kaldırılan ürünler için çağrılmalıdır
(`content_hash` ve `outbox.hashes()` ile karşılaştır).

**Yeniden deneme.** Aynı anda tek istek uçuştadır. Başarısız teslimde bekleme 2 sn'den
başlar, ikiye katlanır, 300 sn'de durur; başarı sıfırlar. Her denemede kuyruk yeniden
okunur. Hatalar yalnızca loglanır, döngüyü durdurmaz. Heartbeat, son başarılı istekten
bu yana `heartbeat_interval` (varsayılan 600 sn) geçmediyse istek atmadan düşer.

**Reddedilen zarf.** Alıcı bir partiyi 422/413 ile reddederse parti yarıya bölünür; tek
başına yine reddedilen zarf ayrılır (teslim edilmiş sayılır) ve ERROR loglanır. Ayırmadan
önce alıcı boş partiyle (`{"envelopes": []}`) yoklanır: o da reddedilirse sorun alıcıdadır
(sözleşme kayması, bozuk alıcı); hiçbir zarf ayrılmaz, ERROR loglanır ve geri çekilinir. 401,
403, 404 gibi kalıcı 4xx'ler de ERROR loglanır; 408, 429, 5xx ve ağ hataları WARNING. Ayrılan
her zarf için isteğe bağlı `on_set_aside(external_id, kind, status)` async geri çağırımı
çalışır (`FeedSink(..., on_set_aside=...)`); ayrılan ürünler için admin'e uyarı
göndermek içindir. Geri çağırımın hatası teslimi durdurmaz.

```python
from monitor_notify import (
    FEED_MIGRATIONS, NOTIFY_MIGRATIONS, FeedConfig, FeedItem, FeedSink, MigrationSource,
    content_hash, migrate,
)

await migrate(
    pool, NOTIFY_MIGRATIONS, FEED_MIGRATIONS, MigrationSource(prefix="", directory=MY_MIGRATIONS)
)

sink = FeedSink(
    pool=pool,
    config=FeedConfig(url="https://alici.example", token=TOKEN, source="shop"),
)
async with sink.running():
    while True:
        products = await scrape()  # external_id -> payload (canlı ürünler)
        now = datetime.now(timezone.utc)
        known = await sink.outbox.hashes()  # external_id -> content_hash (canlı satırlar)
        changed = [
            FeedItem(external_id, "upsert", now, payload)
            for external_id, payload in products.items()
            if known.get(external_id) != content_hash(payload)  # yeni ya da değişen
        ]
        removed = [FeedItem(external_id, "removed", now) for external_id in known.keys() - products]
        await sink.outbox.enqueue(changed + removed)  # değişmeyen ürün yazılmaz
        sink.request_heartbeat()  # tur sağlıklı bittiğinde
        await asyncio.sleep(60)
```

## Test

```
docker run -d --rm --name notify-test-db -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t \
  -e POSTGRES_DB=t -p 127.0.0.1:55440:5432 postgres:16-alpine
MONITOR_NOTIFY_TEST_DATABASE_URL=postgresql://t:t@127.0.0.1:55440/t pytest
```

Entegrasyon testleri `public` şemasını sıfırlar; adresi asla gerçek bir veritabanına verme.

## Lisans

MIT
