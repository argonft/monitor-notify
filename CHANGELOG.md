# Değişiklik Günlüğü

Sürüm `1.0`'a kadar `0.x` sürümlerinde bozucu değişiklikler **BOZUCU** etiketiyle işaretlenir.

## 0.4.0 — 2026-12-13

- Besleme (feed) sink'i: Telegram'ın yanında ikinci bir sink; ürün durumlarını kendi
  outbox'ından (`feed_outbox`) alıcıya HTTP ile iletir. Yeni genel API: `FeedSink`,
  `FeedConfig`, `FeedItem`, `FEED_MIGRATIONS`, `content_hash`.
- Besleme isteğe bağlıdır: şemaya yalnızca `FEED_MIGRATIONS` migrate edilirse dokunulur;
  kullanmayan retailer'lar için şema ve davranış değişmedi.
- Teslim tek istekle, 500 zarfa ve 8 MiB'a kadar partiler hâlinde yapılır; hatada
  2 sn'den 300 sn'ye üstel geri çekilmeyle yeniden denenir. Heartbeat (`{"envelopes": []}`)
  en çok 10 dakikada bir gider (`FeedConfig.heartbeat_interval`).
- `httpx>=0.27` artık açıkça bağımlılık olarak bildirilir.
- `FeedSink` ve `FeedDispatcher` isteğe bağlı `on_set_aside(external_id, kind, status)`
  async geri çağırımını alır: alıcının sürekli reddettiği (422/413) ve ayrılan her zarfta
  çağrılır; çağıran admin'i uyarabilir. Geri çağırımın hatası teslimi durdurmaz.
- Zarf ayrılmadan önce alıcı boş partiyle yoklanır; boş partiyi de reddeden alıcıda hiçbir
  zarf ayrılmaz, geri çekilinir (sözleşme kayması bütün kuyruğu sessizce boşaltmaz).
- `NotifyApp.alert_admins(text)`: `running()` içindeyken yönetici sohbetlerine düz metin
  gönderir (takılan kuyruk uyarısıyla aynı yol); retailer kendi uyarılarını buradan atar.

## 0.3.0 — 2026-10-23

- `VariantStock` ve `Notification.variants` (varsayılan boş): ürün düzeyindeki
  bildirim (örn. `new_product`) bütün varyantları stoklarıyla taşıyabilir. Liste
  doluysa acil mesaj ve özet tek varyant yerine `40: 2 · 41: 0 · 42: 5` biçiminde
  bütün varyantları ve toplam stoğu gösterir. Liste boşsa davranış değişmedi.
- `Notification.total_stock`: varyant listesinin toplam stoğu.

## 0.2.0 — 2026-10-15

- `RetailerProfile.notify_without_rules` (varsayılan `False`): açıkken bu event'i
  kapsayan hiç pozitif kural (`/watch`) yoksa bildirim gönderilir. Kullanıcının
  ürünleri tek tek takibe aldığı retailer'lar içindir. `/mute` her durumda susturur,
  pozitif kural varsa yine daraltır. Varsayılan davranış değişmedi.
- `matches(..., allow_without_rules=...)` parametresi.
- `contains` genel API'ye eklendi: Türkçe ve büyük/küçük harf duyarsız alt metin araması.

## 0.1.0 — 2026-10-14

- İlk sürüm: `Notification` sözleşmesi, `EventSource`, `RetailerProfile`,
  outbox, kurallar, Telegram gönderimi (görsel + düz metin fallback),
  ortak yönetim komutları, ek komutlar, çok kaynaklı migration,
  `check_event_source_contract`.
- Kuyruk üst üste 30 tur işlenemezse admin'e tek seferlik teşhis gönderilir.
- Türü bilinmeyen kural (`watch_rules.kind`) uyarıyla atlanır; kuyruğu durdurmaz.
