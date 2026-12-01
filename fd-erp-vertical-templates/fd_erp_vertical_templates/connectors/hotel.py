"""酒店 OTA / PMS 只读连接器框架（hotel-vertical-end-to-end）。

与 `connectors/pos.py`（餐饮 POS）同形：框架一个、渠道/厂商适配器逐个插拔，
逐店授权、凭证零落库、未适配如实 NOT_WIRED、导出文件作替代通道。

- OTA 预订源：`BookingSourceAdapter.read_day_bookings` 返回标准化预订流水
  （stable_id/amount/currency/status/occurred_at/source_ref/raw），raw 带
  `channel`/`order_id`/`room_revenue`/`ancillary_revenue`/`fee`/`channel_rate_source`。
- PMS 房态源：`PmsRoomAdapter.read_room_state` 返回当日可售房数
  `{"rooms_available": int, "by_room_type": {...}}`。

**只写出网零**：本模块只有 read 面（boundary 审计 connectors-readonly）。
真实渠道适配器随首单客户逐个上线，当前仅 synthetic（测试）与 export-file（替代通道）。
"""
from __future__ import annotations

import csv
import hashlib
import io
from abc import ABC, abstractmethod
from typing import Any

from ..errors import TemplateError

OTA_VENDOR_REGISTRY: dict[str, type["BookingSourceAdapter"]] = {}
PMS_VENDOR_REGISTRY: dict[str, type["PmsRoomAdapter"]] = {}

EXPORT_FILE_FALLBACK_NOTE = (
    "该渠道/厂商暂无适配器：可用替代路径为「导出文件通道」"
    "（商户从渠道后台导出 CSV 经导出通道接入）；未适配前不提供自动接入，"
    "不以人工补录冒充。")


def _stable_id(hotel_id: str, vendor: str, raw_id: str) -> str:
    return hashlib.sha1(f"{hotel_id}|{vendor}|{raw_id}".encode()).hexdigest()


def _norm_booking(hotel_id: str, vendor: str, f: dict[str, Any]) -> dict[str, Any]:
    day = str(f.get("day") or "")
    return {
        "stable_id": _stable_id(hotel_id, vendor, str(f.get("id"))),
        "amount": str(f.get("amount") or "0"),
        "currency": str(f.get("currency") or "CNY"),
        "status": str(f.get("status") or "posted"),
        "occurred_at": f.get("occurred_at") or (f"{day}T00:00:00" if day else ""),
        "source_ref": f"booking:{vendor}:{hotel_id}:{f.get('id')}",
        "raw": dict(f),
    }


class BookingSourceAdapter(ABC):
    """OTA/直连预订源接口：只有 read 面。"""

    vendor: str = "abstract"
    credential_env: str = ""

    @abstractmethod
    def read_day_bookings(self, hotel_id: str, day: str) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        ...


class PmsRoomAdapter(ABC):
    """PMS 房态源接口：只有 read 面。"""

    vendor: str = "abstract"
    credential_env: str = ""

    @abstractmethod
    def read_room_state(self, hotel_id: str, day: str) -> dict[str, Any]:
        ...

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        ...


class SyntheticBookingAdapter(BookingSourceAdapter):
    vendor = "synthetic"
    credential_env = "ERP_BYOK_OTA_SYNTHETIC"

    def __init__(self, bookings: list[dict[str, Any]] | None = None):
        self._bookings = bookings or []

    def read_day_bookings(self, hotel_id: str, day: str) -> list[dict[str, Any]]:
        return [_norm_booking(hotel_id, self.vendor, f)
                for f in self._bookings if f.get("day") == day]

    def describe(self) -> dict[str, Any]:
        return {"adapter": "ota", "vendor": self.vendor, "writes_external": False,
                "note": "synthetic 预订源（测试/e2e），非生产渠道"}


class ExportFileBookingAdapter(BookingSourceAdapter):
    vendor = "export-file"
    credential_env = ""

    def __init__(self, csv_text: str):
        self._csv_text = csv_text

    def read_day_bookings(self, hotel_id: str, day: str) -> list[dict[str, Any]]:
        rows = list(csv.DictReader(io.StringIO(self._csv_text)))
        out = []
        for idx, r in enumerate(rows):
            if str(r.get("day") or "") != day:
                continue
            if not r.get("id"):
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"导出文件第 {idx + 1} 行缺预订 id（导出通道要求幂等键）")
            out.append(_norm_booking(hotel_id, self.vendor, dict(r)))
        return out

    def describe(self) -> dict[str, Any]:
        return {"adapter": "ota", "vendor": self.vendor, "writes_external": False,
                "note": "导出文件替代通道（未适配渠道的如实路径）"}


class SyntheticPmsAdapter(PmsRoomAdapter):
    vendor = "synthetic"
    credential_env = "ERP_BYOK_PMS_SYNTHETIC"

    def __init__(self, rooms_available: int = 0,
                 by_room_type: dict[str, int] | None = None):
        self._available = rooms_available
        self._by_type = by_room_type or {}

    def read_room_state(self, hotel_id: str, day: str) -> dict[str, Any]:
        return {"rooms_available": int(self._available),
                "by_room_type": dict(self._by_type), "day": day}

    def describe(self) -> dict[str, Any]:
        return {"adapter": "pms", "vendor": self.vendor, "writes_external": False}


class ExportFilePmsAdapter(PmsRoomAdapter):
    vendor = "export-file"
    credential_env = ""

    def __init__(self, csv_text: str):
        self._csv_text = csv_text

    def read_room_state(self, hotel_id: str, day: str) -> dict[str, Any]:
        rows = list(csv.DictReader(io.StringIO(self._csv_text)))
        by_type = {}
        for r in rows:
            if str(r.get("day") or "") != day:
                continue
            rt = str(r.get("room_type") or "").strip()
            qty = int(r.get("rooms_available") or 0)
            if rt:
                by_type[rt] = by_type.get(rt, 0) + qty
        return {"rooms_available": sum(by_type.values()),
                "by_room_type": by_type, "day": day}

    def describe(self) -> dict[str, Any]:
        return {"adapter": "pms", "vendor": self.vendor, "writes_external": False,
                "note": "导出文件替代通道（无 PMS 客户的房态快照）"}


def get_ota_adapter(vendor: str, *, hotel_id: str,
                    synthetic_bookings: list[dict[str, Any]] | None = None,
                    export_csv: str | None = None) -> BookingSourceAdapter:
    """按渠道取预订源适配器（逐店授权 + 未适配如实报出）。"""
    import os
    if vendor == "synthetic":
        if not os.environ.get("ERP_BYOK_OTA_SYNTHETIC"):
            raise TemplateError(
                "NOT_WIRED",
                f"OTA 授权未开通：ERP_BYOK_OTA_SYNTHETIC（hotel={hotel_id}）")
        return SyntheticBookingAdapter(synthetic_bookings)
    if vendor == "export-file":
        if not export_csv:
            raise TemplateError("INVALID_ARGUMENT", "导出文件通道须提供 CSV 文本")
        return ExportFileBookingAdapter(export_csv)
    cls = OTA_VENDOR_REGISTRY.get(vendor)
    if cls is None:
        raise TemplateError(
            "NOT_WIRED", f"OTA 渠道 {vendor} 尚无适配器。{EXPORT_FILE_FALLBACK_NOTE}",
            detail={"vendor": vendor, "hotel_id": hotel_id,
                    "registered_vendors": sorted(OTA_VENDOR_REGISTRY)})
    token_env = f"ERP_BYOK_OTA_{vendor.upper()}_{hotel_id.upper().replace('-', '_')}"
    if not os.environ.get(token_env):
        raise TemplateError(
            "NOT_WIRED", f"该店 OTA 授权未开通：{token_env}（逐店开通，凭证零落库）",
            detail={"vendor": vendor, "hotel_id": hotel_id})
    return cls(hotel_id)  # type: ignore[call-arg]


def get_pms_adapter(vendor: str, *, hotel_id: str,
                    synthetic_available: int = 0,
                    synthetic_by_type: dict[str, int] | None = None,
                    export_csv: str | None = None) -> PmsRoomAdapter:
    """按厂商取 PMS 房态适配器（无 PMS 客户用导出快照）。"""
    import os
    if vendor == "synthetic":
        if not os.environ.get("ERP_BYOK_PMS_SYNTHETIC"):
            raise TemplateError(
                "NOT_WIRED",
                f"PMS 授权未开通：ERP_BYOK_PMS_SYNTHETIC（hotel={hotel_id}）")
        return SyntheticPmsAdapter(synthetic_available, synthetic_by_type)
    if vendor == "export-file":
        if not export_csv:
            raise TemplateError("INVALID_ARGUMENT", "导出文件通道须提供 CSV 文本")
        return ExportFilePmsAdapter(export_csv)
    cls = PMS_VENDOR_REGISTRY.get(vendor)
    if cls is None:
        raise TemplateError(
            "NOT_WIRED", f"PMS 厂商 {vendor} 尚无适配器。{EXPORT_FILE_FALLBACK_NOTE}",
            detail={"vendor": vendor, "hotel_id": hotel_id,
                    "registered_vendors": sorted(PMS_VENDOR_REGISTRY)})
    token_env = f"ERP_BYOK_PMS_{vendor.upper()}_{hotel_id.upper().replace('-', '_')}"
    if not os.environ.get(token_env):
        raise TemplateError(
            "NOT_WIRED", f"该店 PMS 授权未开通：{token_env}",
            detail={"vendor": vendor, "hotel_id": hotel_id})
    return cls(hotel_id)  # type: ignore[call-arg]


def vendor_support_surface() -> dict[str, Any]:
    return {
        "registered_ota": sorted(OTA_VENDOR_REGISTRY),
        "registered_pms": sorted(PMS_VENDOR_REGISTRY),
        "production_vendors": [],
        "fallback": EXPORT_FILE_FALLBACK_NOTE,
    }
