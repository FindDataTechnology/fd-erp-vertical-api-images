"""垂直交易画像契约（capability vertical-commerce-surface）单测。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.commerce_profile import (
    PROFILES, check_availability, checkout_handoff, get_profile,
    hotel_booking_event_payload, validate_order)
from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.recon.hotel import RoomInventory

HOTEL_ATTRS = {"hotel_id": "h1", "channel": "meituan", "room_type": "deluxe",
               "checkin": "2026-12-01", "checkout": "2026-12-03"}


def test_profiles_declared_for_target_verticals():
    assert {"hotel-chain", "restaurant-chain", "agriculture-traceability"} <= set(PROFILES)
    assert get_profile("hotel-chain").calendar_occupied is True
    assert get_profile("restaurant-chain").calendar_occupied is False


def test_missing_required_attr_rejected_with_names():
    p = get_profile("hotel-chain")
    with pytest.raises(TemplateError) as ei:
        validate_order(p, {k: v for k, v in HOTEL_ATTRS.items() if k != "checkout"})
    assert "checkout" in ei.value.detail["missing"]


def test_calendar_profile_rejects_invalid_range():
    p = get_profile("hotel-chain")
    bad = dict(HOTEL_ATTRS, checkout="2026-12-01")  # 离店 == 入住
    with pytest.raises(TemplateError):
        validate_order(p, bad)


def test_non_calendar_profile_accepts_item_order():
    p = get_profile("restaurant-chain")
    out = validate_order(p, {"store_id": "s1", "product_code": "P1", "quantity": 2})
    assert out["quantity"] == 2


def test_check_availability_uses_room_inventory_and_rejects_oversell():
    p = get_profile("hotel-chain")
    inv = RoomInventory()
    inv.set_availability("h1", "deluxe", "2026-12-01", 1, by="ops")
    inv.set_availability("h1", "deluxe", "2026-12-02", 1, by="ops")
    ok = check_availability(p, HOTEL_ATTRS, inventory=inv, qty=1, ref="b1", by="front")
    assert ok["nights"] == ["2026-12-01", "2026-12-02"]
    with pytest.raises(TemplateError) as ei:
        check_availability(p, HOTEL_ATTRS, inventory=inv, qty=1, ref="b2", by="front")
    assert ei.value.code == "OVERSELL"


def test_booking_payload_computes_room_nights_and_has_kernel_required_fields():
    p = get_profile("hotel-chain")
    attrs = validate_order(p, HOTEL_ATTRS)
    payload = hotel_booking_event_payload(
        order_ref="BK-1", amount="300", currency="CNY", attrs=attrs,
        status="settled", at="2026-12-01T00:00:00Z", ancillary_revenue="20")
    # kernel event type hotel.booking_recorded 的必填字段全部到位
    for required in ("order_ref", "hotel_id", "channel", "amount", "currency",
                     "room_nights", "checkin", "checkout", "status", "at"):
        assert required in payload
    assert payload["room_nights"] == 2
    assert payload["ancillary_revenue"] == "20"


def test_checkout_handoff_points_to_storefront_and_never_collects_payment():
    p = get_profile("hotel-chain")
    out = checkout_handoff(p, storefront_base="https://shop.example/h/acme",
                           order_ref="BK-9", attrs=HOTEL_ATTRS)
    assert out["collects_payment"] is False
    assert "/checkout?" in out["url"] and "order_ref=BK-9" in out["url"]
    assert "预付" in out["label"]


def test_checkout_handoff_rejects_missing_attr():
    p = get_profile("hotel-chain")
    with pytest.raises(TemplateError):
        checkout_handoff(p, storefront_base="https://s", order_ref="X",
                         attrs={k: v for k, v in HOTEL_ATTRS.items() if k != "checkin"})
