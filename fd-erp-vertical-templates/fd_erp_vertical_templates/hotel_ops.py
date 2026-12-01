"""酒店预订运营编排（change: hotel-vertical-end-to-end 任务组 1/2/3 的装配层）。

把三件已就绪的件接成一条预订生命周期：
- `commerce_profile`：下单属性校验 + 日历占用；
- `recon.hotel.RoomInventory`：房态占用（拒绝超售）；
- `recon.hotel.HotelNightAudit`：夜审四方对账 + 日报三段。

`book()` 产出一条 **`hotel.booking_recorded` 事件载荷**（三面共享单一事实的载体，
由调用方经 KernelClient 写入内核），并返回订单号供交易面/营销面按同一 `order_ref`
引用。本层不造价格（金额由店面/ACP 传入）、不代收资金、不落账（夜审核对条目走确认门）。

日结以「入住日」为营业日口径：`nightly_close(day)` 处理 `checkin == day` 的预订。
"""
from __future__ import annotations

from typing import Any

from .commerce_profile import (
    check_availability, get_profile, hotel_booking_event_payload, validate_order)
from .connectors.hotel import BookingSourceAdapter, PmsRoomAdapter
from .connectors.payments import PaymentChannelAdapter
from .connectors.hotel import _norm_booking
from .errors import TemplateError
from .recon.hotel import HotelNightAudit, RoomInventory


class _InternalBookingAdapter(BookingSourceAdapter):
    """把 HotelOps 已收录的预订当作预订源（夜审用）。"""

    vendor = "internal"

    def __init__(self, ops: "HotelOps"):
        self._ops = ops

    def read_day_bookings(self, hotel_id: str, day: str) -> list[dict[str, Any]]:
        out = []
        for b in self._ops.bookings():
            if b["checkin"] != day:
                continue
            row = dict(b["raw"])
            row["day"] = day
            out.append(_norm_booking(hotel_id, self.vendor, row))
        return out

    def describe(self) -> dict[str, Any]:
        return {"adapter": "ota", "vendor": self.vendor, "writes_external": False,
                "note": "内部预订台账（夜审读面）"}


class HotelOps:
    """单店预订生命周期 + 夜审编排。多门店 = 每店一个实例。"""

    def __init__(self, hotel_id: str):
        self._hotel = hotel_id
        self._inventory = RoomInventory()
        self._bookings: list[dict[str, Any]] = []

    # ---- 房态 ----

    def set_availability(self, room_type: str, day: str, qty: int, *, by: str) -> dict[str, Any]:
        return self._inventory.set_availability(self._hotel, room_type, day, qty, by=by)

    def available(self, room_type: str, day: str) -> int:
        return self._inventory.available(self._hotel, room_type, day)

    # ---- 预订 ----

    def book(self, *, order_ref: str, channel: str, room_type: str,
             checkin: str, checkout: str, amount: str, currency: str,
             status: str = "confirmed", ancillary_revenue: str = "0",
             guest_ref: str | None = None, at: str, by: str) -> dict[str, Any]:
        """校验 → 占房 → 产订单事件载荷。超售整体拒绝（不写部分占用）。"""
        if any(b["order_ref"] == order_ref for b in self._bookings):
            raise TemplateError("INVALID_ARGUMENT",
                                f"订单号重复：{order_ref}（同店 order_ref 须唯一）")
        profile = get_profile("hotel-chain")
        attrs = {"hotel_id": self._hotel, "channel": channel,
                 "room_type": room_type, "checkin": checkin, "checkout": checkout}
        validate_order(profile, attrs)
        # qty=1 间；区间占用由 RoomInventory 校验（超售抛 OVERSELL）
        check_availability(profile, attrs, inventory=self._inventory, qty=1,
                           ref=order_ref, by=by)
        payload = hotel_booking_event_payload(
            order_ref=order_ref, amount=amount, currency=currency, attrs=attrs,
            status=status, at=at, ancillary_revenue=ancillary_revenue,
            guest_ref=guest_ref)
        booking = {"order_ref": order_ref, "checkin": checkin, "checkout": checkout,
                   "room_type": room_type, "channel": channel,
                   "event_payload": payload, "stable_id":
                   f"booking:{channel}:{self._hotel}:{order_ref}",
                   "raw": {"id": order_ref, "day": checkin, "amount": amount,
                           "currency": currency, "status": status,
                           "channel": channel, "order_id": order_ref,
                           "nights": payload["room_nights"],
                           "room_revenue": amount,
                           "ancillary_revenue": ancillary_revenue}}
        self._bookings.append(booking)
        return booking

    def bookings(self) -> list[dict[str, Any]]:
        return list(self._bookings)

    # ---- 夜审 ----

    def nightly_close(self, day: str, *,
                      channel_adapters: dict[str, PaymentChannelAdapter],
                      pms_adapter: PmsRoomAdapter | None = None) -> dict[str, Any]:
        audit = HotelNightAudit(
            self._hotel, booking_adapter=_InternalBookingAdapter(self),
            channel_adapters=channel_adapters, pms_adapter=pms_adapter)
        return audit.daily_close(day)
