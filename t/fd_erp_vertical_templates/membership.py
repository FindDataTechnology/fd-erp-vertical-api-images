"""会员与储值（change: deepen-restaurant-chain-template，erp-membership）。

模板层追加式台账（`membership-<tenant>.jsonl`）：
- 会员主数据：租户内按手机号/openid 唯一；跨门店共享，跨租户不可见。
- 储值：充值/消费/赠送/调整/冲正都是只追加事实，余额由事实重算、不可为负。
  平台只记「商家对会员的负债」，**不经手资金、不做资金池/代付/退款执行**。
- 积分：规则带生效期与出处；获取/核销/过期留痕，余额不可为负。

本切片不写内核分录（过账口径待产品确认后另接）；余额是模板层事实重算值。
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .errors import TemplateError
from .eventlog import EventLog

MEM_SCHEMA = "fd-erp-vertical-templates/membership/v1"
Q2 = Decimal("0.01")
Q0 = Decimal("1")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dec(value: Any, what: str) -> Decimal:
    if value in (None, ""):
        raise TemplateError("INVALID_ARGUMENT", f"{what}不能为空")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what}不是合法数字：{value!r}") from exc


def _money(value: Decimal) -> str:
    return str(value.quantize(Q2, rounding=ROUND_HALF_UP))


def _points(value: Decimal) -> str:
    return str(value.quantize(Q0, rounding=ROUND_HALF_UP))


#: 储值过账口径（产品 2026-11-30 定）：充值 借银行存款/贷预收账款；
#: 消费 借预收账款/贷主营业务收入；赠送 借销售费用/贷预收账款。
#: 平台只记账，不经手资金；调整不自动过账（人工更正）。
CASH_ACCOUNT = "1002"
LIABILITY_ACCOUNT = "2203"
REVENUE_ACCOUNT = "6001"
EXPENSE_ACCOUNT = "6601"


class MembershipBook:
    def __init__(self, tenant_id: str, data_dir: str | Path, *,
                 kernel: Any = None, base_currency: str = "CNY"):
        self._tenant = tenant_id
        self._kernel = kernel
        self._base = base_currency
        self._log = EventLog(Path(data_dir) / f"membership-{tenant_id}.jsonl")

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, rec: dict[str, Any]) -> None:
        self._log.append({"schema": MEM_SCHEMA, "tenant_id": self._tenant, **rec})

    def _next(self, record_type: str, prefix: str) -> str:
        n = sum(1 for e in self._events() if e.get("record") == record_type) + 1
        return f"{prefix}-{n:06d}"

    # ---- 会员 ----

    def _member_row(self, ref: str) -> dict[str, Any]:
        rows = [e for e in self._events()
                if e.get("record") == "member" and e.get("ref") == ref]
        if not rows:
            raise TemplateError("NOT_FOUND", f"会员不存在：{ref}")
        payload = dict(rows[0].get("payload") or {})
        voided = False
        for ev in rows[1:]:
            if ev.get("event") == "revised":
                payload.update(ev.get("payload") or {})
            elif ev.get("event") == "voided":
                voided = True
        return {"ref": ref, "payload": payload, "voided": voided,
                "created_at": rows[0].get("at")}

    def create_member(self, identifier: str, *, name: str = "", tier: str = "",
                      by: str = "ops") -> dict[str, Any]:
        ident = str(identifier or "").strip()
        if not ident:
            raise TemplateError("INVALID_ARGUMENT", "会员须有手机号或 openid 标识")
        for existing in self.members(include_voided=False):
            if str(existing["payload"].get("identifier")) == ident:
                return {**existing, "duplicate": True}
        data = {"identifier": ident, "name": str(name or ""),
                "tier": str(tier or ""), "consent": True}
        ref = self._next("member", "MEM")
        self._append({"record": "member", "ref": ref, "event": "created",
                      "payload": data, "at": _now(), "by": str(by)})
        return {**self._member_row(ref), "duplicate": False}

    def members(self, *, include_voided: bool = False) -> list[dict[str, Any]]:
        refs: list[str] = []
        for e in self._events():
            if e.get("record") == "member" and e.get("ref") not in refs:
                refs.append(e.get("ref"))
        out = [self._member_row(r) for r in refs]
        return [m for m in out if include_voided or not m["voided"]]

    def member(self, ref: str) -> dict[str, Any]:
        row = self._member_row(ref)
        if row["voided"]:
            raise TemplateError("NOT_FOUND", f"会员不存在或已作废：{ref}")
        return row

    def revise_member(self, ref: str, changes: dict[str, Any], *, by: str = "ops"
                      ) -> dict[str, Any]:
        self.member(ref)
        patch = dict(changes or {})
        if not patch:
            raise TemplateError("INVALID_ARGUMENT", "修订须至少给一个字段")
        patch.pop("identifier", None)  # 唯一标识不可改
        self._append({"record": "member", "ref": ref, "event": "revised",
                      "payload": patch, "at": _now(), "by": str(by)})
        return self._member_row(ref)

    def void_member(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        if not str(reason or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "作废会员必须给理由")
        self.member(ref)
        self._append({"record": "member", "ref": ref, "event": "voided",
                      "payload": {"reason": str(reason)}, "at": _now(), "by": str(by)})
        return self._member_row(ref)

    # ---- 储值 ----

    def _stored_facts(self, ref: str) -> list[dict[str, Any]]:
        return [e for e in self._events()
                if e.get("record") == "stored_value" and e.get("member") == ref]

    def stored_balance(self, ref: str) -> Decimal:
        self.member(ref)
        total = Decimal(0)
        for ev in self._stored_facts(ref):
            total += _dec((ev.get("payload") or {}).get("amount"), "储值金额")
        return total

    def _apply_stored(self, ref: str, kind: str, amount: Any, *,
                      channel: str = "", external_ref: str = "",
                      note: str = "", by: str = "ops") -> dict[str, Any]:
        self.member(ref)
        amt = _dec(amount, "储值金额")
        if kind in ("topup", "gift") and amt <= 0:
            raise TemplateError("INVALID_ARGUMENT", f"{kind} 金额须大于 0")
        if kind == "consume":
            amt = -abs(amt)
        # 任何动作都不得把余额做成负数（含负向调整）。
        if amt < 0:
            balance = self.stored_balance(ref)
            if balance + amt < 0:
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"余额不足：可用 {_money(balance)}，本次扣减 {_money(-amt)}")
        if kind == "topup" and not str(external_ref or "").strip():
            raise TemplateError("INVALID_ARGUMENT",
                                "充值必须给外部支付流水引用 external_ref（平台不代收）")
        fact = self._next("stored_value", "SV")
        self._append({"record": "stored_value", "ref": fact, "member": ref,
                      "event": kind,
                      "payload": {"amount": _money(amt), "channel": str(channel or ""),
                                  "external_ref": str(external_ref or ""),
                                  "note": str(note or "")},
                      "at": _now(), "by": str(by)})
        posting = self._post_stored(fact, kind, abs(amt), by)
        return {"ref": fact, "member": ref, "kind": kind, "amount": _money(amt),
                "balance": _money(self.stored_balance(ref)),
                "posting": posting,
                "caliber_note": "平台只记商家对会员的负债，不经手资金、不提供退款/提现"}

    def _post_stored(self, fact: str, kind: str, amount: Decimal,
                     by: str) -> dict[str, Any]:
        """储值事实 → 内核 proposal（待确认门拍板，不自动过账）。"""
        if kind == "adjust":
            return {"skipped": "manual_adjust"}
        if self._kernel is None:
            return {"skipped": "no_kernel"}
        if kind in ("topup", "gift"):
            lines = [
                {"account_code": CASH_ACCOUNT if kind == "topup" else EXPENSE_ACCOUNT,
                 "direction": "debit", "amount": _money(amount), "currency": self._base},
                {"account_code": LIABILITY_ACCOUNT, "direction": "credit",
                 "amount": _money(amount), "currency": self._base},
            ]
        else:  # consume
            lines = [
                {"account_code": LIABILITY_ACCOUNT, "direction": "debit",
                 "amount": _money(amount), "currency": self._base},
                {"account_code": REVENUE_ACCOUNT, "direction": "credit",
                 "amount": _money(amount), "currency": self._base},
            ]
        try:
            proposal = self._kernel.submit_proposal(
                f"member-store:{fact}", lines, source_ref=fact, kind="journal",
                lane_title=f"会员储值·{kind}", submitted_by=str(by))
        except Exception as exc:  # noqa: BLE001 — 协议边界
            return {"submitted": False, "reason": type(exc).__name__,
                    "message": str(getattr(exc, "message", exc))}
        return {"submitted": True, "proposal": proposal}

    def topup(self, ref: str, amount: Any, *, channel: str = "",
              external_ref: str = "", by: str = "ops") -> dict[str, Any]:
        return self._apply_stored(ref, "topup", amount, channel=channel,
                                  external_ref=external_ref, by=by)

    def consume(self, ref: str, amount: Any, *, note: str = "",
                by: str = "ops") -> dict[str, Any]:
        return self._apply_stored(ref, "consume", amount, note=note, by=by)

    def gift(self, ref: str, amount: Any, *, note: str = "",
             by: str = "ops") -> dict[str, Any]:
        return self._apply_stored(ref, "gift", amount, note=note, by=by)

    def adjust(self, ref: str, amount: Any, *, note: str, by: str = "ops"
               ) -> dict[str, Any]:
        if not str(note or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "储值调整必须给理由 note")
        return self._apply_stored(ref, "adjust", amount, note=note, by=by)

    def stored_history(self, ref: str) -> dict[str, Any]:
        self.member(ref)
        rows = [{"ref": e.get("ref"), "kind": e.get("event"),
                 **(e.get("payload") or {}), "at": e.get("at"), "by": e.get("by")}
                for e in self._stored_facts(ref)]
        return {"member": ref, "balance": _money(self.stored_balance(ref)),
                "rows": rows, "total": len(rows)}

    # ---- 积分 ----

    def create_points_rule(self, name: str, rate: Any, *, effective_from: str,
                           effective_to: str | None = None, source: str,
                           by: str = "ops") -> dict[str, Any]:
        name = str(name or "").strip()
        source = str(source or "").strip()
        if not name or not source:
            raise TemplateError("INVALID_ARGUMENT", "积分规则须有名称与出处 source")
        r = _dec(rate, "积分比例")
        if r < 0:
            raise TemplateError("INVALID_ARGUMENT", "积分比例不得为负")
        start = str(effective_from or "").strip()
        try:
            date.fromisoformat(start)
            if effective_to:
                date.fromisoformat(str(effective_to))
        except ValueError as exc:
            raise TemplateError("INVALID_ARGUMENT", "生效期须为 YYYY-MM-DD") from exc
        ref = self._next("points_rule", "PR")
        self._append({"record": "points_rule", "ref": ref, "event": "created",
                      "payload": {"name": name, "rate": _money(r),
                                  "effective_from": start,
                                  "effective_to": effective_to,
                                  "source": source},
                      "at": _now(), "by": str(by)})
        return {"ref": ref, "name": name, "rate": _money(r),
                "effective_from": start, "effective_to": effective_to,
                "source": source}

    def points_rules(self) -> list[dict[str, Any]]:
        return [{"ref": e.get("ref"), **(e.get("payload") or {})}
                for e in self._events() if e.get("record") == "points_rule"]

    def active_points_rule(self, on: str | None = None) -> dict[str, Any] | None:
        day = on or date.today().isoformat()
        rows = [r for r in self.points_rules()
                if r["effective_from"] <= day
                and (not r.get("effective_to") or r["effective_to"] >= day)]
        return rows[-1] if rows else None

    def _points_facts(self, ref: str) -> list[dict[str, Any]]:
        return [e for e in self._events()
                if e.get("record") == "points" and e.get("member") == ref]

    def points_balance(self, ref: str) -> Decimal:
        self.member(ref)
        total = Decimal(0)
        for ev in self._points_facts(ref):
            total += _dec((ev.get("payload") or {}).get("points"), "积分")
        return total

    def _apply_points(self, ref: str, kind: str, points: Any, *,
                      reason: str = "", source_ref: str = "",
                      by: str = "ops") -> dict[str, Any]:
        self.member(ref)
        p = _dec(points, "积分")
        if kind == "earned" and p <= 0:
            raise TemplateError("INVALID_ARGUMENT", "获取积分须大于 0")
        if kind in ("redeemed", "expired"):
            p = -abs(p)
            balance = self.points_balance(ref)
            if balance + p < 0:
                raise TemplateError("INVALID_ARGUMENT",
                                    f"积分不足：可用 {_points(balance)}")
        fact = self._next("points", "PT")
        self._append({"record": "points", "ref": fact, "member": ref,
                      "event": kind,
                      "payload": {"points": _points(p), "reason": str(reason or ""),
                                  "source_ref": str(source_ref or "")},
                      "at": _now(), "by": str(by)})
        return {"ref": fact, "member": ref, "kind": kind, "points": _points(p),
                "balance": _points(self.points_balance(ref))}

    def earn_points(self, ref: str, points: Any, *, reason: str, source_ref: str = "",
                    by: str = "ops") -> dict[str, Any]:
        return self._apply_points(ref, "earned", points, reason=reason,
                                  source_ref=source_ref, by=by)

    def redeem_points(self, ref: str, points: Any, *, reason: str,
                      by: str = "ops") -> dict[str, Any]:
        return self._apply_points(ref, "redeemed", points, reason=reason, by=by)

    def expire_points(self, ref: str, points: Any, *, reason: str,
                      by: str = "ops") -> dict[str, Any]:
        return self._apply_points(ref, "expired", points, reason=reason, by=by)

    def points_history(self, ref: str) -> dict[str, Any]:
        self.member(ref)
        rows = [{"ref": e.get("ref"), "kind": e.get("event"),
                 **(e.get("payload") or {}), "at": e.get("at"), "by": e.get("by")}
                for e in self._points_facts(ref)]
        return {"member": ref, "balance": _points(self.points_balance(ref)),
                "rows": rows, "total": len(rows)}
