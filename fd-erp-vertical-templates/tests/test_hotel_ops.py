"""酒店预订运营编排 HotelOps 单测（装配层：画像 + 房态 + 夜审）。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.connectors.hotel import SyntheticPmsAdapter
from fd_erp_vertical_templates.connectors.payments import SyntheticPayAdapter
from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.hotel_ops import HotelOps


def _ops_with_rooms():
    ops = HotelOps("h1")
    ops.set_availability("deluxe", "2026-12-01", 2, by="ops")
    ops.set_availability("deluxe", "2026-12-02", 2, by="ops")
    return ops


def test_book_returns_single_event_payload():
    ops = _ops_with_rooms()
    b = ops.book(order_ref="BK-1", channel="meituan", room_type="deluxe",
                 checkin="2026-12-01", checkout="2026-12-03", amount="300",
                 currency="CNY", status="settled", ancillary_revenue="20",
                 at="2026-12-01T00:00:00Z", by="front")
    payload = b["event_payload"]
    for req in ("order_ref", "hotel_id", "channel", "amount", "currency",
                "room_nights", "checkin", "checkout", "status", "at"):
        assert req in payload
    assert payload["room_nights"] == 2
    assert b["stable_id"] == "booking:meituan:h1:BK-1"
    assert ops.available("deluxe", "2026-12-01") == 1


def test_book_rejects_oversell():
    ops = HotelOps("h1")
    ops.set_availability("deluxe", "2026-12-01", 1, by="ops")
    ops.book(order_ref="BK-1", channel="direct", room_type="deluxe",
             checkin="2026-12-01", checkout="2026-12-02", amount="100",
             currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    with pytest.raises(TemplateError) as ei:
        ops.book(order_ref="BK-2", channel="direct", room_type="deluxe",
                 checkin="2026-12-01", checkout="2026-12-02", amount="100",
                 currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    assert ei.value.code == "OVERSELL"


def test_book_rejects_duplicate_order_ref():
    ops = _ops_with_rooms()
    ops.book(order_ref="BK-1", channel="direct", room_type="deluxe",
             checkin="2026-12-01", checkout="2026-12-02", amount="100",
             currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    ops.set_availability("deluxe", "2026-12-03", 1, by="ops")
    with pytest.raises(TemplateError):
        ops.book(order_ref="BK-1", channel="direct", room_type="deluxe",
                 checkin="2026-12-03", checkout="2026-12-04", amount="100",
                 currency="CNY", at="2026-12-01T00:00:00Z", by="front")


def test_booking_emits_single_kernel_event():
    class _FakeKernel:
        def __init__(self): self.calls = []
        def ingest_event(self, et, sid, occurred_at, payload, source_ref=None):
            self.calls.append((et, sid, payload)); return {"id": len(self.calls)}
    k = _FakeKernel()
    ops = HotelOps("h1", kernel=k)
    ops.set_availability("deluxe", "2026-12-01", 1, by="ops")
    b = ops.book(order_ref="BK-1", channel="meituan", room_type="deluxe",
                 checkin="2026-12-01", checkout="2026-12-02", amount="100",
                 currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    assert k.calls and k.calls[0][0] == "hotel.booking_recorded"
    assert k.calls[0][1] == "booking:meituan:h1:BK-1"
    assert k.calls[0][2]["order_ref"] == "BK-1"
    assert b["event"]["id"] == 1


def test_bookings_persist_across_instances(tmp_path):
    ops = HotelOps("h1", data_dir=tmp_path)
    ops.set_availability("deluxe", "2026-12-01", 1, by="ops")
    ops.book(order_ref="BK-1", channel="direct", room_type="deluxe",
             checkin="2026-12-01", checkout="2026-12-02", amount="100",
             currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    ops2 = HotelOps("h1", data_dir=tmp_path)  # 新实例从落盘恢复
    assert [b["order_ref"] for b in ops2.bookings()] == ["BK-1"]


def test_nightly_close_integrates_bookings_and_settlements(monkeypatch):
    monkeypatch.setenv("ERP_BYOK_PAY_SYNTHETIC", "1")
    ops = _ops_with_rooms()
    ops.book(order_ref="BK-1", channel="synthetic", room_type="deluxe",
             checkin="2026-12-01", checkout="2026-12-02", amount="300",
             currency="CNY", status="settled", ancillary_revenue="0",
             at="2026-12-01T00:00:00Z", by="front")
    settlements = [{"id": "s1", "day": "2026-12-01", "order_id": "BK-1",
                    "settle_amount": "300", "currency": "CNY", "fee": "0"}]
    report = ops.nightly_close(
        "2026-12-01",
        channel_adapters={"synthetic": SyntheticPayAdapter(settlements)},
        pms_adapter=SyntheticPmsAdapter(rooms_available=10))["report"]
    assert report["flows"]["booking_flow_count"] == 1
    assert report["diffs"]["diff_count"] == 0
    assert report["occupancy"]["rooms_sold"] == 1
