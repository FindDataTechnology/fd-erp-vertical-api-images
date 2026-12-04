"""酒店夜审日结 + 房态驱动（hotel-vertical-end-to-end 任务组 1/3）。

- `RoomInventory`：房态以「房型 × 日期」维护，只追加事实；预订按区间占用，
  任一夜不足即拒绝超售（不写负库存、不改写历史）。
- `HotelNightAudit`：单店单日夜审，四方对齐（预订流 ↔ 渠道收款 ↔ OTA 结算 ↔
  房态占用），出日报三段（流水/收款/差异）+ 出租率/ADR/RevPAR（缺房态腿显式降级）。
  对账 MUST NOT 写任何渠道/PMS 侧数据（连接器只读）。

排序与口径对齐 report-preset `hotel-night-audit` / `hotel-occupancy`。
"""
from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from ..connectors.hotel import BookingSourceAdapter, PmsRoomAdapter
from ..connectors.payments import PaymentChannelAdapter
from ..errors import TemplateError
from .three_way import align_pair

#: 回写白名单科目（与跨境/餐饮同纪律：资金类分录禁写）。
WRITEBACK_ALLOWED_ACCOUNTS = {"1100", "1300", "2100", "4000", "4010", "5000", "5100", "5200"}


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or "0"))


def _nights(checkin: str, checkout: str) -> list[str]:
    """[checkin, checkout) 的每晚日期串；非法区间抛 INVALID_ARGUMENT。"""
    try:
        start = date.fromisoformat(checkin)
        end = date.fromisoformat(checkout)
    except ValueError as exc:
        raise TemplateError("INVALID_ARGUMENT",
                            f"入住/离店日期非法：{checkin!r} / {checkout!r}") from exc
    if end <= start:
        raise TemplateError("INVALID_ARGUMENT",
                            f"离店日期须晚于入住日期：{checkin} → {checkout}")
    out, cur = [], start
    while cur < end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


class RoomInventory:
    """房态（房型 × 日期）只追加事实 + 区间占用，拒绝超售。"""

    def __init__(self) -> None:
        self._facts: list[dict[str, Any]] = []

    def set_availability(self, store: str, room_type: str, day: str, qty: int,
                         *, by: str) -> dict[str, Any]:
        if qty < 0:
            raise TemplateError("INVALID_ARGUMENT", "可售房数不得为负")
        fact = {"kind": "availability_set", "store": store, "room_type": room_type,
                "day": day, "qty": int(qty), "by": by}
        self._facts.append(fact)
        return dict(fact)

    def _base(self, store: str, room_type: str, day: str) -> int:
        qty = 0
        for f in self._facts:
            if (f["kind"] == "availability_set" and f["store"] == store
                    and f["room_type"] == room_type and f["day"] == day):
                qty = f["qty"]  # 取最新一次设定
        return qty

    def _reserved(self, store: str, room_type: str, day: str) -> int:
        total = 0
        for f in self._facts:
            if (f["kind"] == "reservation" and f["store"] == store
                    and f["room_type"] == room_type
                    and day in _nights(f["checkin"], f["checkout"])):
                total += f["qty"]
        return total

    def available(self, store: str, room_type: str, day: str) -> int:
        return self._base(store, room_type, day) - self._reserved(store, room_type, day)

    def reserve(self, store: str, room_type: str, checkin: str, checkout: str,
                qty: int, *, ref: str, by: str) -> dict[str, Any]:
        """按区间占用；任一夜不足即整体拒绝（不写部分占用、不写负库存）。"""
        if qty <= 0:
            raise TemplateError("INVALID_ARGUMENT", "占用房数须为正")
        nights = _nights(checkin, checkout)
        shortages = []
        for day in nights:
            avail = self.available(store, room_type, day)
            if avail < qty:
                shortages.append({"day": day, "available": avail, "requested": qty})
        if shortages:
            raise TemplateError(
                "OVERSELL",
                f"房型 {room_type} 在区间内可售不足，拒绝预订（不超售）",
                detail={"store": store, "room_type": room_type,
                        "checkin": checkin, "checkout": checkout,
                        "shortages": shortages})
        fact = {"kind": "reservation", "store": store, "room_type": room_type,
                "checkin": checkin, "checkout": checkout, "qty": int(qty),
                "ref": ref, "by": by,
                "stable_id": hashlib.sha1(
                    f"{store}|{room_type}|{checkin}|{checkout}|{ref}".encode()).hexdigest()}
        self._facts.append(fact)
        return {"reserved": dict(fact), "nights": nights}

    def history(self) -> list[dict[str, Any]]:
        return [dict(f) for f in self._facts]


class HotelNightAudit:
    """单店单日夜审：四方对齐 + 日报三段 + 出租率指标。多门店 = 每店一个实例。"""

    def __init__(self, hotel_id: str, *,
                 booking_adapter: BookingSourceAdapter,
                 channel_adapters: dict[str, PaymentChannelAdapter],
                 pms_adapter: PmsRoomAdapter | None = None,
                 matrix: Any = None):
        self._hotel = hotel_id
        self._bookings = booking_adapter
        self._channels = channel_adapters
        self._pms = pms_adapter
        self._matrix = matrix

    def daily_close(self, day: str) -> dict[str, Any]:
        bookings = self._bookings.read_day_bookings(self._hotel, day)
        channels: dict[str, list[dict[str, Any]]] = {
            name: adapter.read_settlements(self._hotel, day)
            for name, adapter in self._channels.items()}

        flows = self._flows_section(bookings, day)
        receipts = self._receipts_section(channels)
        diffs = self._diffs_section(bookings, channels)
        occupancy = self._occupancy_section(bookings, flows, day)

        return {
            "hotel_id": self._hotel, "day": day,
            "report": {"flows": flows, "receipts": receipts,
                       "diffs": diffs, "occupancy": occupancy},
            "recon_form": self._recon_form(),
            "sections_note": "夜审日报三段（流水/收款/差异）+ 出租率（缺房态腿显式降级）",
        }

    def _recon_form(self) -> dict[str, Any] | None:
        """对账形态由能力矩阵可对齐腿数决定（无矩阵则 None，不臆造）。"""
        if self._matrix is None:
            return None
        legs = set()
        for (platform, flow), cell in self._matrix.cells.items():
            if flow in ("orders", "settlements", "inventory") and cell.status == "available":
                legs.add(flow)
        n = len(legs)
        form = ("three_way" if n >= 3 else "two_way" if n == 2
                else "single" if n == 1 else "none")
        return {"available_legs": sorted(legs), "form": form}

    # ---- 流水 ----

    def _flows_section(self, bookings: list[dict[str, Any]], day: str) -> dict[str, Any]:
        room_rev = Decimal(0)
        anc_rev = Decimal(0)
        by_channel: dict[str, Decimal] = {}
        arrivals = stayovers = 0
        for b in bookings:
            raw = b.get("raw") or {}
            # 当日房费按夜分摊（整段 room_revenue / nights）；不把整段记到到店日
            nights = int(raw.get("nights") or 1) or 1
            room = (_dec(raw["room_revenue"]) if raw.get("room_revenue") not in (None, "")
                    else _dec(b.get("amount")))
            room_night = room / Decimal(nights)
            anc_night = _dec(raw.get("ancillary_revenue")) / Decimal(nights)
            room_rev += room_night
            anc_rev += anc_night
            ch = str(raw.get("channel") or "direct")
            by_channel[ch] = by_channel.get(ch, Decimal(0)) + room_night + anc_night
            checkin = str(raw.get("checkin") or "")
            if raw.get("stayover") or (checkin and checkin < day):
                stayovers += 1
            else:
                arrivals += 1
        return {"booking_flow_count": len(bookings),
                "arrivals": arrivals, "in_house": len(bookings),
                "stayovers": stayovers,
                "room_revenue": str(room_rev),
                "ancillary_revenue": str(anc_rev),
                # 每笔在住预订当日 1 间夜（不再累加整段 nights）
                "room_nights_sold": len(bookings),
                "by_channel": {k: str(v) for k, v in sorted(by_channel.items())}}

    # ---- 收款 ----

    def _receipts_section(self, channels: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        rows: dict[str, Any] = {}
        for name, records in channels.items():
            settle = sum((_dec(r.get("amount")) for r in records), Decimal(0))
            fees = sum((_dec((r.get("raw") or {}).get("fee")) for r in records),
                       Decimal(0))
            rows[name] = {"settlement_total": str(settle), "fee_total": str(fees),
                          "record_count": len(records)}
        return rows

    # ---- 差异（四类）----

    def _diffs_section(self, bookings: list[dict[str, Any]],
                       channels: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        # 差异核对只对当日到店：续住沿用前日结算，逐夜重复会误报缺笔
        # （raw 无 checkin 键，用 read_day_bookings 标注的 stayover 判定）
        bookings = [b for b in bookings
                    if not (b.get("raw") or {}).get("stayover")]
        diffs: list[dict[str, Any]] = []
        present_channels = {str((b.get("raw") or {}).get("channel") or "direct")
                            for b in bookings}
        for name, records in channels.items():
            side = [b for b in bookings
                    if str((b.get("raw") or {}).get("channel") or "") == name]
            result = align_pair(side, records, left_side=f"booking:{name}",
                                right_side=f"settle:{name}")
            for d in result["diffs"]:
                d["pair"] = f"booking↔{name}"
                diffs.append(d)
        # 未适配渠道如实报出：矩阵说该腿不可得 → capability_missing 并引用矩阵条目；
        # 否则按缺失差异（NOT_WIRED 如实报出，不以人工补录冒充自动接入）。
        for ch in sorted(present_channels - set(channels)):
            if ch == "direct":
                continue
            side = [b for b in bookings
                    if str((b.get("raw") or {}).get("channel") or "") == ch]
            if not side:
                continue
            cell = self._matrix.cells.get((ch, "settlements")) if self._matrix else None
            if cell is not None and cell.status != "available":
                diffs.append({
                    "kind": "capability_missing", "left_ref": side[0]["source_ref"],
                    "right_ref": None, "left_raw": side[0].get("raw"), "right_raw": None,
                    "left_amount": str(side[0].get("amount")), "right_amount": None,
                    "left_currency": str(side[0].get("currency")), "right_currency": None,
                    "matrix_ref": f"{ch}.settlements", "matrix_status": cell.status,
                    "explanation_hint": (f"渠道 {ch} 结算腿在能力矩阵为 {cell.status}："
                                         f"{cell.reason}（不计零差异）"),
                    "pair": f"booking↔{ch}(capability_missing)"})
            else:
                diffs.append({
                    "kind": "missing_in_right", "left_ref": side[0]["source_ref"],
                    "right_ref": None, "left_raw": side[0].get("raw"), "right_raw": None,
                    "left_amount": str(side[0].get("amount")), "right_amount": None,
                    "left_currency": str(side[0].get("currency")), "right_currency": None,
                    "explanation_hint": (f"渠道 {ch} 无已配置结算适配器（NOT_WIRED 如实报出，"
                                         "不以人工补录冒充自动接入）"),
                    "pair": f"booking↔{ch}(unadapted)"})
        # 佣金差异：结算费 vs 渠道费率（费率带出处方可解释）
        diffs.extend(self._commission_diffs(channels))
        by_kind: dict[str, int] = {}
        for d in diffs:
            by_kind[d["kind"]] = by_kind.get(d["kind"], 0) + 1
        return {"diff_count": len(diffs), "by_kind": by_kind, "items": diffs}

    def _commission_diffs(self, channels: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, records in channels.items():
            for r in records:
                raw = r.get("raw") or {}
                fee = raw.get("fee")
                order_amount = raw.get("order_amount")
                if fee is None or order_amount in (None, "", "0", 0):
                    continue
                out.append({
                    "kind": "amount_mismatch", "left_ref": r.get("source_ref"),
                    "right_ref": None, "left_raw": raw, "right_raw": None,
                    "explanation_hint": (
                        f"渠道 {name} 结算费 {fee} / 预订额 {order_amount}：佣金差异须按"
                        "渠道费率出处解释（费率未配置出处 → unexplained，核对岗引用证据）"),
                    "pair": f"{name}-commission"})
        return out

    # ---- 出租率 / ADR / RevPAR ----

    def _occupancy_section(self, bookings: list[dict[str, Any]],
                           flows: dict[str, Any], day: str) -> dict[str, Any]:
        if self._pms is None:
            return {"available": False, "reason": "无 PMS 房态源（缺房态腿，显式降级）"}
        state = self._pms.read_room_state(self._hotel, day)
        rooms_available = int(state.get("rooms_available") or 0)
        rooms_sold = int(flows.get("room_nights_sold") or 0)
        room_revenue = _dec(flows.get("room_revenue"))
        occupancy_rate = (str(Decimal(rooms_sold) / Decimal(rooms_available))
                          if rooms_available > 0 else None)
        adr = (str(room_revenue / Decimal(rooms_sold)) if rooms_sold > 0 else None)
        revpar = (str(room_revenue / Decimal(rooms_available))
                  if rooms_available > 0 else None)
        return {"available": True, "rooms_available": rooms_available,
                "rooms_sold": rooms_sold, "occupancy_rate": occupancy_rate,
                "adr": adr, "revpar": revpar,
                "by_room_type": state.get("by_room_type") or {},
                "note": "分母为 0 的指标记 null（不可计算），不以 0 填充"}

    # ---- 差异 → 核对建议分录 ----

    def propose_correction_lines(self, diff: dict[str, Any]) -> list[dict[str, Any]]:
        from .crossborder import _diff_amount
        amount = _diff_amount(diff)
        if not amount or Decimal(str(amount)) <= 0:
            raise TemplateError("INVALID_ARGUMENT",
                                "差异缺金额或金额非正，无法出核对建议分录",
                                detail={"diff_kind": diff.get("kind")})
        kind = diff.get("kind")
        if kind == "missing_in_right":
            lines = [{"account_code": "1300", "direction": "debit", "amount": amount, "currency": "CNY"},
                     {"account_code": "4000", "direction": "credit", "amount": amount, "currency": "CNY"}]
        elif kind == "extra_in_right":
            lines = [{"account_code": "4000", "direction": "debit", "amount": amount, "currency": "CNY"},
                     {"account_code": "1300", "direction": "credit", "amount": amount, "currency": "CNY"}]
        else:
            lines = [{"account_code": "1300", "direction": "debit", "amount": amount, "currency": "CNY"},
                     {"account_code": "4000", "direction": "credit", "amount": amount, "currency": "CNY"}]
        for line in lines:
            if line["account_code"] not in WRITEBACK_ALLOWED_ACCOUNTS:
                raise TemplateError(
                    "BOUNDARY_VIOLATION",
                    f"回写科目 {line['account_code']} 不在白名单（资金类分录禁写）")
        return lines
