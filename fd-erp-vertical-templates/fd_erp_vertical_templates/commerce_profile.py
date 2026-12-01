"""垂直交易画像（change: hotel-vertical-end-to-end — capability vertical-commerce-surface）。

一个垂直交易形态（酒店预订 / 餐饮点餐 / 农业产地直供）只**声明差异**，不复制
店面商品读面、ACP 购物篮/结算或交接的既有实现：

- 交易单位（房×夜 / 份 / 斤）
- 必填属性（下单单据必须带齐，缺失逐项拒绝，不填默认值）
- 计价维度
- 日历占用语义（按区间占用的形态如酒店）
- 履约/交接动作（统一 checkout_handoff，不代收资金）

本模块只做「声明 + 校验 + 订单事件载荷构造」。价格 MUST 来自店面读面与 ACP，
本层不造价格；资金 MUST NOT 在本层收取（交接跳转到店面预付页）。日历占用校验
复用 `recon.hotel.RoomInventory`，不重造库存。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .errors import TemplateError
from .recon.hotel import RoomInventory, _nights


@dataclass(frozen=True)
class CommerceProfile:
    vertical: str
    trade_unit: str                 # room_night / item / weight
    required_attrs: tuple[str, ...]
    pricing_dimensions: tuple[str, ...]
    calendar_occupied: bool
    fulfillment_action: str

    def describe(self) -> dict[str, Any]:
        return {"vertical": self.vertical, "trade_unit": self.trade_unit,
                "required_attrs": list(self.required_attrs),
                "pricing_dimensions": list(self.pricing_dimensions),
                "calendar_occupied": self.calendar_occupied,
                "fulfillment_action": self.fulfillment_action}


#: 画像注册表：只登记各行业与共享基座的差异。新增行业 = 加一条声明，不改基座。
PROFILES: dict[str, CommerceProfile] = {
    "hotel-chain": CommerceProfile(
        vertical="hotel-chain", trade_unit="room_night",
        required_attrs=("hotel_id", "channel", "room_type", "checkin", "checkout"),
        pricing_dimensions=("room_type", "season"),
        calendar_occupied=True, fulfillment_action="checkout_handoff"),
    "restaurant-chain": CommerceProfile(
        vertical="restaurant-chain", trade_unit="item",
        required_attrs=("store_id", "product_code", "quantity"),
        pricing_dimensions=("product_code",),
        calendar_occupied=False, fulfillment_action="checkout_handoff"),
    "agriculture-traceability": CommerceProfile(
        vertical="agriculture-traceability", trade_unit="weight",
        required_attrs=("product_code", "quantity", "unit"),
        pricing_dimensions=("product_code", "grade"),
        calendar_occupied=False, fulfillment_action="checkout_handoff"),
}


def get_profile(vertical: str) -> CommerceProfile:
    profile = PROFILES.get(vertical)
    if profile is None:
        raise TemplateError("NOT_FOUND", f"未登记的垂直交易画像：{vertical}",
                            detail={"vertical": vertical,
                                    "known": sorted(PROFILES)})
    return profile


def validate_order(profile: CommerceProfile, attrs: dict[str, Any]) -> dict[str, Any]:
    """按画像校验下单属性：缺任一必填即整体拒绝并逐项点名（不填默认值）。

    日历占用型画像额外校验区间（离店须晚于入住）。
    """
    missing = [name for name in profile.required_attrs
               if attrs.get(name) in (None, "")]
    if missing:
        raise TemplateError("INVALID_ARGUMENT",
                            f"下单缺少必填属性：{', '.join(missing)}",
                            detail={"missing": missing, "vertical": profile.vertical})
    if profile.calendar_occupied:
        # 区间合法性由 _nights 统一校验（离店须晚于入住）
        _nights(str(attrs["checkin"]), str(attrs["checkout"]))
    return dict(attrs)


def check_availability(profile: CommerceProfile, attrs: dict[str, Any], *,
                       inventory: RoomInventory, qty: int, ref: str,
                       by: str) -> dict[str, Any]:
    """日历占用型画像的可售校验 + 占用（复用 RoomInventory，不重造库存）。

    非日历占用型画像无「区间占用」概念，直接放行（不在此造库存）。
    """
    if not profile.calendar_occupied:
        return {"calendar_occupied": False}
    return inventory.reserve(
        str(attrs["hotel_id"]), str(attrs["room_type"]),
        str(attrs["checkin"]), str(attrs["checkout"]), qty, ref=ref, by=by)


def hotel_booking_event_payload(*, order_ref: str, amount: str, currency: str,
                                attrs: dict[str, Any], status: str, at: str,
                                ancillary_revenue: str = "0",
                                guest_ref: str | None = None) -> dict[str, Any]:
    """构造 `hotel.booking_recorded` 事件载荷（三面共享单一订单事实）。

    房夜数由入住/离店区间现算，不信外部传入（避免坏数据混进单一口径）。
    """
    nights = _nights(str(attrs["checkin"]), str(attrs["checkout"]))
    payload = {
        "order_ref": order_ref, "hotel_id": str(attrs["hotel_id"]),
        "channel": str(attrs["channel"]), "amount": str(amount),
        "currency": str(currency), "room_nights": len(nights),
        "checkin": str(attrs["checkin"]), "checkout": str(attrs["checkout"]),
        "status": status, "at": at, "ancillary_revenue": str(ancillary_revenue),
    }
    if guest_ref:
        payload["guest_ref"] = guest_ref
    return payload


#: 交接跳转标签：明确「到店面页面完成预付」，不在适配器内收款。
HANDOFF_LABEL_ZH = "到店面页面完成预付下单（资金由店面持牌通道收取，本层不代收）"


def checkout_handoff(profile: CommerceProfile, *, storefront_base: str,
                     order_ref: str, attrs: dict[str, Any]) -> dict[str, Any]:
    """交接动作：返回店面预付页地址 + 标签。MUST NOT 在此发起任何支付/代收。

    - 校验下单属性（缺必填即拒），日历占用型同时校验区间；
    - URL 指向店面页面（携带订单/房型/区间参数），由店面完成预付；
    - 返回值显式带 `collects_payment: false`，任何下游不得据此发起资金动作。
    """
    validate_order(profile, attrs)
    base = str(storefront_base or "").rstrip("/")
    if not base:
        raise TemplateError("INVALID_ARGUMENT", "checkout_handoff 需要 storefront_base")
    from urllib.parse import urlencode
    params = {"order_ref": order_ref}
    for key in profile.required_attrs:
        if attrs.get(key) is not None:
            params[key] = str(attrs[key])
    url = f"{base}/checkout?{urlencode(params)}"
    return {"action": profile.fulfillment_action, "url": url,
            "label": HANDOFF_LABEL_ZH, "collects_payment": False}
