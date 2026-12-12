"""Besleme zarfı: içerik özeti, JSONB temizliği ve FeedItem doğrulaması."""
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from monitor_notify.feed.envelope import SNAPSHOT_KEY, FeedItem, content_hash, jsonb_safe

NOW = datetime(2026, 12, 13, 9, tzinfo=UTC)


def test_icerik_ozeti_anahtar_sirasindan_bagimsizdir():
    assert content_hash({"a": 1, "b": [1, 2]}) == content_hash({"b": [1, 2], "a": 1})


def test_icerik_ozeti_her_alan_degisiminde_degisir():
    assert content_hash({"d": "x"}) != content_hash({"d": "y"})


def test_icerik_ozeti_temizlenmis_icerik_uzerinden_hesaplanir():
    assert content_hash({"d": "a\x00b"}) == content_hash({"d": "ab"})


def test_jsonb_safe_nul_ve_nan_temizler():
    assert jsonb_safe({"a\x00": ["b\x00", float("nan"), 1.5]}) == {"a": ["b", None, 1.5]}


def test_jsonb_safe_sonsuz_degerleri_de_none_yapar():
    assert jsonb_safe([float("inf"), float("-inf"), 2]) == [None, None, 2]


def test_saat_dilimsiz_observed_at_reddedilir():
    with pytest.raises(ValueError):
        FeedItem("p-1", "upsert", datetime(2026, 12, 13), {"x": 1})


def test_removed_payload_tasiyamaz_upsert_payload_ister():
    with pytest.raises(ValueError):
        FeedItem("p-1", "removed", NOW, {"x": 1})
    with pytest.raises(ValueError):
        FeedItem("p-1", "upsert", NOW)


def test_snapshot_anahtari_urun_kimligi_olamaz():
    with pytest.raises(ValueError):
        FeedItem(SNAPSHOT_KEY, "upsert", NOW, {"x": 1})


def test_bos_ya_da_cok_uzun_kimlik_reddedilir():
    with pytest.raises(ValueError):
        FeedItem("", "upsert", NOW, {"x": 1})
    with pytest.raises(ValueError):
        FeedItem("x" * 201, "upsert", NOW, {"x": 1})
    assert FeedItem("x" * 200, "upsert", NOW, {"x": 1}).external_id == "x" * 200


def test_nul_iceren_kimlik_reddedilir():
    with pytest.raises(ValueError):
        FeedItem("p\x00-1", "upsert", NOW, {"x": 1})


def test_jsonb_safe_tek_basina_vekil_karakteri_degistirir():
    assert jsonb_safe({"a\ud800": "b\udc00c"}) == {"a�": "b�c"}


def test_jsonb_safe_decimal_i_json_sayisina_cevirir():
    assert jsonb_safe([Decimal("2"), Decimal("1.50"), Decimal("NaN"), Decimal("Infinity")]) == [
        2,
        1.5,
        None,
        None,
    ]


def test_icerik_ozeti_vekil_ve_decimal_icerende_hata_vermez():
    digest = content_hash({"d": "x\ud800", "p": Decimal("9.99")})
    assert digest == content_hash({"d": "x�", "p": 9.99})


def test_jsonb_safe_asiri_buyuk_decimal_none_olur_ve_olagan_decimal_korunur():
    assert jsonb_safe(Decimal("1e1000000")) is None
    assert jsonb_safe(Decimal("1e400")) is None
    assert jsonb_safe(Decimal("9.99")) == 9.99
