"""Besleme ayarı: uç nokta, token maskesi ve doğrulama."""
import pytest

from monitor_notify.feed.config import FeedConfig


def test_endpoint_kaynak_yoluyla_kurulur():
    assert FeedConfig("https://alici.example/", "t", "shop").endpoint == (
        "https://alici.example/feeds/shop"
    )


def test_token_repr_ciktisinda_gorunmez():
    text = repr(FeedConfig("https://a.example", "s3cret", "shop"))
    assert "s3cret" not in text
    assert "token='***'" in text


def test_varsayilanlar_sozlesmeyle_uyumlu():
    config = FeedConfig("https://a.example", "t", "shop")
    assert (config.batch_size, config.max_batch_bytes) == (500, 8 * 1024 * 1024)
    assert (config.poll_interval_seconds, config.timeout_seconds) == (2.0, 30.0)
    assert (config.min_backoff_seconds, config.max_backoff_seconds) == (2.0, 300.0)
    assert config.heartbeat_interval == 600.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": "ftp://a"},
        {"token": " "},
        {"source": "Shop/x"},
        {"source": ""},
        {"batch_size": 0},
        {"batch_size": 501},
        {"max_batch_bytes": 0},
        {"max_batch_bytes": 16 * 1024 * 1024},
        {"heartbeat_interval": -1.0},
    ],
)
def test_gecersiz_ayar_reddedilir(kwargs):
    values = {"url": "https://a.example", "token": "t", "source": "shop", **kwargs}
    with pytest.raises(ValueError):
        FeedConfig(**values)
