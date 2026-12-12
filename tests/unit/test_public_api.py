"""Retailer'ların dayandığı genel API paket kökünden erişilebilir olmalı."""
import monitor_notify

PUBLIC = [
    "EventKind", "Notification", "VariantStock", "EventSource", "RetailerProfile", "NotifyConfig",
    "NotifyApp", "ExtraCommand", "MigrationSource", "NOTIFY_MIGRATIONS",
    "MigrationsMissingError", "migrate", "format_money", "NotifyStore", "contains",
    "FeedConfig", "FeedItem", "FeedSink", "FEED_MIGRATIONS", "content_hash",
]


def test_genel_api_disa_aktarilir():
    for name in PUBLIC:
        assert hasattr(monitor_notify, name), name
    assert sorted(monitor_notify.__all__) == sorted(PUBLIC)


def test_surum_tanimli():
    assert monitor_notify.__version__ == "0.4.0"


def test_contains_turkce_ve_buyuk_kucuk_harf_duyarsiz():
    assert monitor_notify.contains("Goldenstar EVELİNA Kahverengi", "evelina")
    assert not monitor_notify.contains("Tasman II", "evelina")
