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


# ---------------------------------------------------------------- 多晚 / 续住
#
# 负例：10 间房、12-01 到店 4 笔 3 晚（300/晚、总 900）。旧实现把整段 nights 记
# 到到店日（12-01 售出 12 间夜、120%），12-02/03 只看到店 ⇒ 0；续住从不进夜审。

def _three_night_ops():
    ops = HotelOps("h1")
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        ops.set_availability("deluxe", day, 10, by="ops")
    for i in range(4):
        ops.book(order_ref=f"BK-{i}", channel="direct", room_type="deluxe",
                 checkin="2026-12-01", checkout="2026-12-04", amount="900",
                 currency="CNY", at="2026-12-01T00:00:00Z", by="front")
    return ops


def _close(ops, day, settlements=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setenv("ERP_BYOK_PAY_SYNTHETIC", "1")
    return ops.nightly_close(
        day, channel_adapters={"synthetic": SyntheticPayAdapter(settlements or [])},
        pms_adapter=SyntheticPmsAdapter(rooms_available=10))["report"]


def test_stayover_counted_each_night_not_arrival_day(monkeypatch):
    ops = _three_night_ops()
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        report = _close(ops, day, monkeypatch=monkeypatch)
        flows, occ = report["flows"], report["occupancy"]
        assert flows["room_nights_sold"] == 4, day          # 旧实现 12/0/0
        assert flows["room_revenue"] == "1200", day          # 4 × (900/3)
        assert occ["rooms_sold"] == 4 and occ["occupancy_rate"] == "0.4", day
        assert occ["revpar"] == "120", day                   # 1200 / 10
        assert occ["adr"] == "300", day
    # 口径字段：到店 vs 续住可区分（最后一天）
    assert flows["arrivals"] == 0 and flows["stayovers"] == 4 and flows["in_house"] == 4


def test_arrivals_and_stayovers_both_in_house(monkeypatch):
    ops = _three_night_ops()
    for i in range(2):
        ops.book(order_ref=f"BK-N{i}", channel="direct", room_type="deluxe",
                 checkin="2026-12-02", checkout="2026-12-03", amount="500",
                 currency="CNY", at="2026-12-02T00:00:00Z", by="front")
    report = _close(ops, "2026-12-02", monkeypatch=monkeypatch)
    flows, occ = report["flows"], report["occupancy"]
    assert flows["arrivals"] == 2 and flows["stayovers"] == 4
    assert occ["rooms_sold"] == 6 and occ["occupancy_rate"] == "0.6"
    # 旧实现只看到 2 笔到店 ⇒ 0.2
    assert flows["room_revenue"] == "2200"               # 1200 + 2×500


def test_checkout_day_not_counted(monkeypatch):
    ops = _three_night_ops()
    report = _close(ops, "2026-12-04", monkeypatch=monkeypatch)
    assert report["flows"]["room_nights_sold"] == 0
    assert report["occupancy"]["rooms_sold"] == 0


def test_stayover_does_not_create_daily_missing_settlement_diffs(monkeypatch):
    """续住日没有新结算属正常：差异核对只看当日到店，不逐夜重复报缺笔。

    渠道名必须与预订 raw.channel（direct）一致，否则 side 过滤为空，断言恒真。
    """
    monkeypatch.setenv("ERP_BYOK_PAY_SYNTHETIC", "1")
    ops = _three_night_ops()
    report = ops.nightly_close(
        "2026-12-02",
        channel_adapters={"direct": SyntheticPayAdapter([])},
        pms_adapter=SyntheticPmsAdapter(rooms_available=10))["report"]
    # 12-02 是 4 笔续住、0 笔到店：进入差异核对时应为 0（修前恒 4）
    assert report["diffs"]["diff_count"] == 0
