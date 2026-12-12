"""Besleme zarfı: saf (I/O'suz) tipler ve içerik özeti."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Literal

#: Anlık görüntü satırının ``external_id``'si; bir ürün kimliği olamaz.
SNAPSHOT_KEY: Final = "*snapshot*"

#: Alıcının kabul ettiği en uzun ``external_id``.
MAX_EXTERNAL_ID_LENGTH: Final = 200


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


#: JSON sayısı olarak taşınabilecek en büyük onluk üs (float sınırı).
_MAX_DECIMAL_EXPONENT: Final = 308


def _decimal(value: Decimal) -> int | float | None:
    """Decimal'i JSON sayısına çevirir: tam sayıysa int, değilse float.

    Sonsuz/NaN ve üssü float sınırını aşan (``1e1000000`` gibi, dev bir int
    ayırtırdı) değerler ``None`` olur; çevrilen float sonsuzsa da ``None`` döner.
    """
    if not value.is_finite() or abs(value.adjusted()) > _MAX_DECIMAL_EXPONENT:
        return None
    if value == value.to_integral_value():
        return int(value)
    number = float(value)
    return number if math.isfinite(number) else None


def jsonb_safe(value: Any) -> Any:
    """JSONB'nin ve UTF-8'in kabul etmediği değerleri temizler.

    Metinlerden ve anahtarlardan NUL silinir, tek başına kalmış vekil (surrogate)
    karakterler U+FFFD olur; NaN ve sonsuz sayılar ``None`` olur; Decimal bir JSON
    sayısına çevrilir. Sözlük, liste ve demetler iç içe taranır, diğer değerler
    olduğu gibi döner.
    """
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value.replace("\x00", ""))
    if isinstance(value, Decimal):
        return _decimal(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {jsonb_safe(key): jsonb_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonb_safe(item) for item in value]
    return value


def content_hash(payload: Mapping[str, Any]) -> str:
    """Temizlenmiş payload'ın sha256 özeti; anahtar sırasından bağımsızdır."""
    canonical = json.dumps(
        jsonb_safe(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class FeedItem:
    """Alıcıya gönderilecek tek bir ürün durumu."""

    external_id: str
    kind: Literal["upsert", "removed"]
    observed_at: datetime
    payload: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at saat dilimi taşımalı.")
        if not self.external_id or len(self.external_id) > MAX_EXTERNAL_ID_LENGTH:
            raise ValueError(f"external_id 1-{MAX_EXTERNAL_ID_LENGTH} karakter olmalı.")
        if self.external_id == SNAPSHOT_KEY:
            raise ValueError(f"{SNAPSHOT_KEY!r} bir ürün kimliği olamaz.")
        if "\x00" in self.external_id:
            raise ValueError("external_id NUL karakteri taşıyamaz.")
        if self.kind == "upsert" and self.payload is None:
            raise ValueError("upsert payload ister.")
        if self.kind == "removed" and self.payload is not None:
            raise ValueError("removed payload taşıyamaz.")
        if self.kind not in ("upsert", "removed"):
            raise ValueError(f"Bilinmeyen kind: {self.kind!r}")
