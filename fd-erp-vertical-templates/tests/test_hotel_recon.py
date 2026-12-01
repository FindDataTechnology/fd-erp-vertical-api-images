"""酒店夜审驱动 + 房态 + 连接器的单元测试（hotel-vertical-end-to-end）。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.connectors.hotel import (
    ExportFileBookingAdapter, SyntheticBookingAdapter, SyntheticPmsAdapter,
    get_ota_adapter)
from fd_erp_vertical_templates.connectors.payments import SyntheticPayAdapter
from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.recon.hotel import HotelNightAudit, RoomInventory


# ---------------------------------------------------------------- 房态

def test_room_inventory_default_zero_and_set():
    inv = RoomInventory()
    assert inv.available("h1", "deluxe", "2026-12-01") == 0
    inv.set_availability("h1", "deluxe", "2026-12-01", 5, by="ops")
    assert inv.available("h1", "deluxe", "2026-12-01") == 5


def test_room_inventory_oversell_rejected_with_shortage_detail():
    inv = RoomInventory()
    inv.set_availability("h1", "deluxe", "2026-12-01", 2, by="ops")
    inv.set_availability("h1", "deluxe", "2026-12-02", 1, by="ops")
    with pytest.raises(TemplateError) as ei:
        inv.reserve("h1", "deluxe", "2026-12-01", "2026-12-03", 2, ref="b1", by="front")
    assert ei.value.code == "OVERSELL"
    shortages = ei.value.detail["shortages"]
    assert any(s["day"] == "2026-12-02" and s["available"] == 1 for s in shortages)
    # 拒绝时不得写入任何占用
    assert inv.available("h1", "deluxe", "2026-12-01") == 2


def test_room_inventory_reserve_is_append_only_and_reduces_available():
    inv = RoomInventory()
    inv.set_availability("h1", "deluxe", "2026-12-01", 3, by="ops")
    out = inv.reserve("h1", "deluxe", "2026-12-01", "2026-12-02", 2, ref="b1", by="front")
    assert out["nights"] == ["2026-12-01"]
    assert inv.available("h1", "deluxe", "2026-12-01") == 1
    kinds = [f["kind"] for f in inv.history()]
    assert kinds == ["availability_set", "reservation"]  # 未改写历史


def test_room_inventory_invalid_range():
    inv = RoomInventory()
    with pytest.raises(TemplateError):
        inv.reserve("h1", "deluxe", "2026-12-02", "2026-12-02", 1, ref="x", by="f")


# ---------------------------------------------------------------- 夜审

def _audit(bookings, settlements, pms=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setenv("ERP_BYOK_PAY_SYNTHETIC", "1")
    channels = {"synthetic": SyntheticPayAdapter(settlements)}
    return HotelNightAudit("h1", booking_adapter=SyntheticBookingAdapter(bookings),
                           channel_adapters=channels, pms_adapter=pms)


def test_night_audit_matched_three_section_with_occupancy(monkeypatch):
    bookings = [
        {"id": "b1", "day": "2026-12-01", "amount": "300", "currency": "CNY",
         "channel": "synthetic", "order_id": "o1", "nights": 1, "status": "settled",
         "room_revenue": "280", "ancillary_revenue": "20"},
    ]
    settlements = [
        {"id": "s1", "day": "2026-12-01", "order_id": "o1", "settle_amount": "300",
         "currency": "CNY", "fee": "0"},
    ]
    audit = _audit(bookings, settlements,
                   pms=SyntheticPmsAdapter(rooms_available=10), monkeypatch=monkeypatch)
    report = audit.daily_close("2026-12-01")["report"]
    assert report["flows"]["booking_flow_count"] == 1
    assert report["flows"]["room_revenue"] == "280"
    assert report["flows"]["ancillary_revenue"] == "20"
    assert report["flows"]["room_nights_sold"] == 1
    assert report["diffs"]["diff_count"] == 0
    occ = report["occupancy"]
    assert occ["available"] is True
    assert occ["rooms_sold"] == 1 and occ["rooms_available"] == 10
    assert occ["adr"] == "280" and occ["revpar"] == "28"


def test_night_audit_occupancy_degrades_without_pms(monkeypatch):
    bookings = [{"id": "b1", "day": "2026-12-01", "amount": "100",
                 "channel": "synthetic", "order_id": "o1"}]
    audit = _audit(bookings, [], pms=None, monkeypatch=monkeypatch)
    occ = audit.daily_close("2026-12-01")["report"]["occupancy"]
    assert occ["available"] is False and "reason" in occ


def test_night_audit_unadapted_channel_reports_missing(monkeypatch):
    bookings = [
        {"id": "b1", "day": "2026-12-01", "amount": "100", "channel": "ctrip",
         "order_id": "o1"},
        {"id": "b2", "day": "2026-12-01", "amount": "100", "channel": "synthetic",
         "order_id": "o2"},
    ]
    settlements = [{"id": "s2", "day": "2026-12-01", "order_id": "o2",
                    "settle_amount": "100", "currency": "CNY", "fee": "0"}]
    audit = _audit(bookings, settlements, monkeypatch=monkeypatch)
    diffs = audit.daily_close("2026-12-01")["report"]["diffs"]
    kinds = [d for d in diffs["items"] if d["pair"].startswith("booking↔ctrip")]
    assert kinds and kinds[0]["kind"] == "missing_in_right"


def test_night_audit_commission_unexplained_flag():
    from fd_erp_vertical_templates.connectors.payments import PaymentChannelAdapter

    class _FeeAdapter(PaymentChannelAdapter):
        channel = "ota"

        def read_settlements(self, store_id, day):
            return [{"stable_id": "s1", "amount": "100", "currency": "CNY",
                     "status": "settled", "occurred_at": f"{day}T00:00:00",
                     "source_ref": "pay:ota:s1",
                     "raw": {"order_id": "o1", "fee": "10", "order_amount": "100",
                             "channel": "ota"}}]

        def describe(self):
            return {"adapter": "payment-channel", "channel": "ota"}

    bookings = [{"id": "b1", "day": "2026-12-01", "amount": "100",
                 "channel": "ota", "order_id": "o1"}]
    audit = HotelNightAudit("h1",
                            booking_adapter=SyntheticBookingAdapter(bookings),
                            channel_adapters={"ota": _FeeAdapter()})
    items = audit.daily_close("2026-12-01")["report"]["diffs"]["items"]
    assert any(d["pair"] == "ota-commission" and "unexplained" in d["explanation_hint"]
               for d in items)


def test_night_audit_rerun_is_idempotent(monkeypatch):
    """夜审是纯读计算：同日重跑结果逐字节一致（不产生副作用/重复过账）。"""
    bookings = [{"id": "b1", "day": "2026-12-01", "amount": "300",
                 "channel": "synthetic", "order_id": "o1", "status": "settled",
                 "room_revenue": "300"}]
    settlements = [{"id": "s1", "day": "2026-12-01", "order_id": "o1",
                    "settle_amount": "300", "currency": "CNY", "fee": "0"}]
    audit = _audit(bookings, settlements,
                   pms=SyntheticPmsAdapter(rooms_available=10), monkeypatch=monkeypatch)
    first = audit.daily_close("2026-12-01")
    second = audit.daily_close("2026-12-01")
    assert first == second


def test_propose_correction_lines_whitelist_only(monkeypatch):
    audit = _audit([], [], monkeypatch=monkeypatch)
    lines = audit.propose_correction_lines(
        {"kind": "missing_in_right", "left_amount": "100", "right_amount": None})
    assert {l["account_code"] for l in lines} == {"1300", "4000"}


# ---------------------------------------------------------------- 连接器

def test_ota_synthetic_requires_byok(monkeypatch):
    monkeypatch.delenv("ERP_BYOK_OTA_SYNTHETIC", raising=False)
    with pytest.raises(TemplateError) as ei:
        get_ota_adapter("synthetic", hotel_id="h1")
    assert ei.value.code == "NOT_WIRED"


def test_ota_export_file_fallback():
    csv_text = "id,day,amount,currency,channel,order_id\nx,2026-12-01,200,CNY,direct,d1\n"
    adapter = ExportFileBookingAdapter(csv_text)
    rows = adapter.read_day_bookings("h1", "2026-12-01")
    assert len(rows) == 1 and rows[0]["raw"]["order_id"] == "d1"


def test_recon_cites_matrix_capability_missing_and_form():
    """未适配渠道若矩阵判该腿不可得 → capability_missing 引用矩阵；形态按可对齐腿数。"""
    from pathlib import Path
    from fd_erp_vertical_templates.capability import load_matrix
    matrix = load_matrix(Path(__file__).resolve().parent.parent
                         / "templates" / "hotel-chain" / "capability-matrix.json")
    bookings = [{"id": "b1", "day": "2026-12-01", "amount": "100",
                 "channel": "meituan", "order_id": "o1"}]
    audit = HotelNightAudit("h1", booking_adapter=SyntheticBookingAdapter(bookings),
                            channel_adapters={}, matrix=matrix)
    out = audit.daily_close("2026-12-01")
    items = out["report"]["diffs"]["items"]
    assert any(d["kind"] == "capability_missing"
               and d.get("matrix_ref") == "meituan.settlements" for d in items)
    assert out["recon_form"]["form"] == "none"  # 全 unmapped，无可对齐腿


def test_capability_check_flags_hotel_doc_anchor_drift(tmp_path):
    """外部声明与矩阵不一致即判红（酒店矩阵纳入一致性检查的机制）。"""
    from pathlib import Path
    from fd_erp_vertical_templates import capability_check
    doc = tmp_path / "hotel-page.md"
    doc.write_text("<!-- capability:meituan.orders=available -->\n", encoding="utf-8")
    root = Path(__file__).resolve().parent.parent / "templates" / "hotel-chain"
    res = capability_check.check_template(root, doc_paths=[doc])
    kinds = {c["kind"] for c in res["conflicts"]}
    assert "anchor-drift" in kinds
    assert res["ok"] is False
