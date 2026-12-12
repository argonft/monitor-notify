-- Besleme (feed) outbox'ı.
--
-- Telegram kuyruğundan ayrıdır: bu tablo alıcıya gönderilecek ürün durumlarını
-- tutar. Ürün başına tek satır vardır ve her zaman son durumu taşır; bir ürün
-- teslimden önce iki kez değişirse yalnızca sonuncusu gönderilir.
--
--   * seq: her yazımda yenilenir; teslim sırasını belirler ve uçuştayken
--     değişen satırın yanlışlıkla "teslim edildi" sayılmasını önler.
--   * content_hash: payload'ın özeti; değişmeyen ürün tekrar kuyruğa girmez.
--   * delivered_at: boşsa satır teslim bekliyor demektir.

CREATE SEQUENCE IF NOT EXISTS feed_outbox_seq;

CREATE TABLE IF NOT EXISTS feed_outbox (
    external_id  text PRIMARY KEY,
    kind         text NOT NULL CHECK (kind IN ('upsert', 'removed', 'snapshot')),
    payload      jsonb,
    content_hash text,
    observed_at  timestamptz NOT NULL,
    seq          bigint NOT NULL DEFAULT nextval('feed_outbox_seq'),
    delivered_at timestamptz
);

CREATE INDEX IF NOT EXISTS feed_outbox_pending_idx
    ON feed_outbox (seq) WHERE delivered_at IS NULL;
