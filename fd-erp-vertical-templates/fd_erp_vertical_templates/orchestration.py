"""采购到订单编排（add-supply-chain-vertical 任务 4.1/4.2/4.4）。

驱动形态：编排层只产生任务与留痕，执行在外部系统（供应商门户/WMS/金蝶），
账务事实全部经 KernelClient 工具面。

采购编排（4.1）：多来源采购需求归集 → 采购订单提案（模板确认车道）→
确认后推送指令记录（实际推送经萬星连接器到供应商门户，模板层仅留痕）→
到货预告 → 入库任务（任务单生成，执行归外部 WMS）。

订单受理编排（4.4）：信用校验（kernel query_credit；额度不足 fail-closed
拒单并携带额度明细解释）→ 取价引擎（pricing.resolve_price，规则链溯源）→
信用占用（kernel reserve_credit，账本记账）→ 订单提案（模板确认车道）→
确认后履约移交（handoff 到交付编排）。取消订单经 kernel release_credit 回冲。

工作流记录为业务单据（非账务事实）：JSONL append-only，按租户隔离；
审批走 pending/confirm 确认车道，拒绝留痕。
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .errors import TemplateError
from .eventlog import EventLog
from .kernel_client import KernelClient
from .masterdata import MasterData
from .pricing import PricingRuleBook

ORCH_SCHEMA = "erp-supply-orchestration/v1"


def _order_reservation_days() -> int:
    """订单占用的存续期（天）：模板层按单据类型声明，内核只校验上界。

    该值是"一张订单从受理到确认最多等多久"的业务口径，不是技术默认值——
    所以放在模板层并可由部署覆盖，而不是藏在内核里。
    """
    try:
        return max(1, int(os.environ.get("ERP_ORDER_RESERVATION_DAYS", "7")))
    except ValueError:
        return 7


def _dec(value: Any, what: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what} 非法：{value!r}") from exc
    if d < 0:
        raise TemplateError("INVALID_ARGUMENT", f"{what} 不得为负：{value!r}")
    return d


def _fmt(d: Decimal) -> str:
    """定点字符串（免科学计数法：2E+2 → '200'）。"""
    return format(d.normalize(), "f")


def _now_iso() -> str:
    """带时区的 ISO 时间戳（秒精度足够 TTL；比 date-only 精确到「时刻」）。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


#: 内核的「显式未知」一等值（与 fd_erp_ledger_mcp.events.UNKNOWN 同形）。
#: 到货预告不带库位/批次/单位时写它，而不是空串——空串会被读成「没有」
#: （内核按空值拒收必填字段），显式未知才是「此刻不知道」。
UNKNOWN = "__unknown__"


def _kernel_error(line: int, step: str, exc: Exception) -> dict[str, Any]:
    """把内核异常折成可回传的差错项（内存错误码在 `code` 属性上，不做类型依赖）。"""
    return {"line": line, "step": step,
            "code": getattr(exc, "code", None) or exc.__class__.__name__,
            "message": str(exc)[:500]}


def _ref(prefix: str, seed: str) -> str:
    return f"{prefix}-{hashlib.sha1(seed.encode()).hexdigest()[:10].upper()}"


class ProcurementOrchestrator:
    """采购编排：需求汇总 → 采购订单（确认车道）→ 推送留痕 → 到货预告 → 入库任务。"""

    def __init__(self, tenant_id: str, data_dir: str | Path,
                 master: MasterData, *, kernel: KernelClient | None = None,
                 requested_by_default: str = "agent"):
        self._tenant = tenant_id
        self._master = master
        self._log = EventLog(Path(data_dir) / f"orchestration-{tenant_id}.jsonl")
        self._default_by = requested_by_default
        # 可空是刻意的：模板层可独立用于「无内核」的工作流演练；此时到货事实
        # 只留编排记录，响应里如实写 `kernel.skipped=no_kernel`，不伪造库存与分录。
        self._kernel = kernel

    # ---- 事件档 ----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, record: dict[str, Any]) -> None:
        self._log.append({"schema": ORCH_SCHEMA, "tenant_id": self._tenant,
                          **record})

    def _get(self, ref: str) -> dict[str, Any]:
        hit = next((e for e in self._events() if e.get("ref") == ref), None)
        if hit is None:
            raise TemplateError("NOT_FOUND", f"编排记录不存在：{ref}")
        return hit

    def _latest(self, ref: str) -> dict[str, Any]:
        """同 ref 多事件（状态推进）时的当前态 = 最新一条。"""
        hits = [e for e in self._events() if e.get("ref") == ref]
        if not hits:
            raise TemplateError("NOT_FOUND", f"编排记录不存在：{ref}")
        return hits[-1]

    def pending_requests(self) -> list[dict[str, Any]]:
        return [e for e in self._events() if e.get("status") == "pending"]

    def _confirm(self, request_id: str, decided_by: str) -> dict[str, Any]:
        events = self._events()
        target = next((e for e in events
                       if e.get("request_id") == request_id
                       and e.get("status") == "pending"), None)
        if target is None:
            raise TemplateError("NOT_FOUND", f"待确认请求不存在或已裁决：{request_id}")
        target["status"] = "confirmed"
        target["decided_by"] = decided_by
        target["decided_at_note"] = "confirmed-lane"
        self._log.rewrite(events)
        self._append({"record": target["record"], "ref": target["ref"],
                      "event": "confirmed", "status": "confirmed",
                      "payload": target.get("payload") or {},
                      "note": "确认车道拍板：提案生效", "decided_by": decided_by,
                      "request_id": request_id})
        return target

    # ---- 1) 需求汇总 ----

    def submit_demand(self, source: str, lines: list[dict[str, Any]],
                      *, requested_by: str | None = None) -> dict[str, Any]:
        """多来源采购需求归集（来源留痕：手工/补货/销售驱动等）。"""
        if not str(source or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "需求须带来源 source")
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "需求行不得为空")
        norm: list[dict[str, Any]] = []
        for ln in lines:
            code = str(ln.get("product_code") or "").strip()
            if not code:
                raise TemplateError("INVALID_ARGUMENT", "需求行缺 product_code")
            qty = _dec(ln.get("qty"), "需求数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", "需求数量须 > 0")
            unit = str(ln.get("unit") or "").strip()
            norm.append({"product_code": code, "qty": str(qty),
                         "unit": unit, **({"note": ln["note"]} if ln.get("note") else {})})
        ref = _ref("DM", f"{self._tenant}|{source}|{uuid.uuid4().hex}")
        self._append({"record": "demand", "ref": ref, "event": "created",
                      "status": "open", "payload": {"source": source,
                                                    "lines": norm},
                      "requested_by": requested_by or self._default_by})
        return {"ref": ref, "record": "demand", "lines": len(norm),
                "note": "需求已归集（来源留痕）"}

    def aggregate_demand(self, demand_refs: list[str], *,
                         requested_by: str | None = None) -> dict[str, Any]:
        """需求按商品汇总并换算到采购单位（多单位换算经商品主档）。"""
        if not demand_refs:
            raise TemplateError("INVALID_ARGUMENT", "须给出待汇总的需求单")
        per_product: dict[str, dict[str, Any]] = {}
        for ref in demand_refs:
            d = self._get(ref)
            if d.get("record") != "demand" or d.get("event") != "created":
                raise TemplateError("WORKFLOW_STATE", f"需求单不可汇总（非 open）：{ref}")
            for ln in d["payload"]["lines"]:
                code = ln["product_code"]
                prod = self._master.find_by_code("product", code)
                if prod is None:
                    raise TemplateError("NOT_FOUND", f"商品未建档：{code}")
                units = {str(u["unit"]): u for u in prod["payload"]["units"]}
                unit = str(ln.get("unit") or "")
                purchase_unit = next((str(u["unit"]) for u in prod["payload"]["units"]
                                      if u["kind"] == "purchase"), None)
                if not unit:
                    unit = purchase_unit or next(
                        str(u["unit"]) for u in prod["payload"]["units"]
                        if u["kind"] == "base")
                if unit not in units:
                    raise TemplateError("INVALID_ARGUMENT",
                                        f"单位未建档：{unit}（商品 {code}）")
                qty_base = (Decimal(ln["qty"])
                            * Decimal(str(units[unit]["rate"])))
                qty_purchase = qty_base / Decimal(str(
                    units[purchase_unit]["rate"])) if purchase_unit else qty_base
                bucket = per_product.setdefault(code, {
                    "product_code": code,
                    "purchase_unit": purchase_unit,
                    "qty_purchase": Decimal(0), "demand_refs": []})
                bucket["qty_purchase"] += qty_purchase
                bucket["demand_refs"].append(ref)
        lines = [{"product_code": k, "purchase_unit": v["purchase_unit"],
                  "qty": _fmt(v["qty_purchase"].quantize(Decimal("0.000001"))),
                  "demand_refs": v["demand_refs"]}
                 for k, v in sorted(per_product.items())]
        agg_ref = _ref("AG", f"{self._tenant}|agg|{uuid.uuid4().hex}")
        self._append({"record": "demand_aggregate", "ref": agg_ref,
                      "event": "created", "status": "open",
                      "payload": {"demand_refs": list(demand_refs), "lines": lines},
                      "requested_by": requested_by or self._default_by})
        return {"ref": agg_ref, "record": "demand_aggregate", "lines": lines}

    # ---- 2) 采购订单提案（确认车道）----

    def propose_purchase_order(self, aggregate_ref: str, supplier_id: str, *,
                               requested_by: str | None = None) -> dict[str, Any]:
        """采购订单提案（pending，确认车道）：校验供应商与商品档案状态。"""
        agg = self._get(aggregate_ref)
        if agg.get("record") != "demand_aggregate" or agg.get("event") != "created":
            raise TemplateError("WORKFLOW_STATE",
                                f"汇总单不可再提案（非 open）：{aggregate_ref}")
        supplier = self._master.get_entity(str(supplier_id))
        if supplier is None or supplier["kind"] != "supplier":
            raise TemplateError("NOT_FOUND", f"供应商未建档：{supplier_id}")
        if supplier.get("state") == "frozen":
            raise TemplateError("MASTER_DATA_STATE",
                                f"供应商已冻结（证照管控或准入停用），不得下采购单：{supplier_id}")
        for ln in agg["payload"]["lines"]:
            prod = self._master.find_by_code("product", ln["product_code"])
            if prod is None:
                raise TemplateError("NOT_FOUND", f"商品未建档：{ln['product_code']}")
            if prod.get("state") not in (None, "active"):
                raise TemplateError("MASTER_DATA_STATE",
                                    f"商品非可采购状态（{prod.get('state')}）："
                                    f"{ln['product_code']}")
        ref = _ref("PO", f"{self._tenant}|{aggregate_ref}|{supplier_id}")
        self._append({"record": "purchase_order", "ref": ref,
                      "request_id": uuid.uuid4().hex,
                      "event": "proposed", "status": "pending",
                      "payload": {"supplier_id": str(supplier_id),
                                  "aggregate_ref": aggregate_ref,
                                  "lines": agg["payload"]["lines"]},
                      "requested_by": requested_by or self._default_by,
                      "note": "采购订单提案经确认车道：确认后生效，拒绝留痕"})
        return {"ref": ref, "request_id": self._latest(ref)["request_id"],
                "status": "pending", "supplier_id": str(supplier_id),
                "lines": agg["payload"]["lines"]}

    def confirm_purchase_order(self, request_id: str,
                               *, decided_by: str = "owner") -> dict[str, Any]:
        pending = next((e for e in self._events()
                        if e.get("record") == "purchase_order"
                        and e.get("request_id") == request_id
                        and e.get("status") == "pending"), None)
        if pending is not None and str(pending.get("requested_by")) == str(decided_by):
            raise TemplateError(
                "INVALID_ARGUMENT",
                "采购单须由独立审批人确认：拟稿人不得自批",
                detail={"request_id": request_id, "actor": str(decided_by)})
        target = self._confirm(request_id, decided_by)
        po = self._latest(target["ref"])
        return {"ref": po["ref"], "status": po["status"],
                "supplier_id": po["payload"]["supplier_id"],
                "note": "采购订单已确认；推送供应商须另发推送指令（留痕）"}

    # ---- 3) 推送指令记录（实际推送经连接器，模板层仅留痕）----

    def record_push(self, po_ref: str, *, channel: str = "supplier-portal",
                    operator: str = "agent") -> dict[str, Any]:
        po = self._latest(po_ref)
        if po.get("record") != "purchase_order":
            raise TemplateError("INVALID_ARGUMENT", f"非采购订单：{po_ref}")
        if po.get("status") != "confirmed":
            raise TemplateError("WORKFLOW_STATE",
                                f"采购订单未确认不得推送（当前 {po.get('status')}）：{po_ref}")
        self._append({"record": "push", "ref": _ref(
                          "PS", f"{self._tenant}|{po_ref}|{channel}"),
                      "event": "created", "status": "recorded",
                      "payload": {"po_ref": po_ref, "channel": channel},
                      "note": "推送指令记录：实际推送经萬星连接器到供应商门户，"
                              "模板层仅留痕（外部写入不在模板层）",
                      "requested_by": operator})
        self._append({"record": "purchase_order", "ref": po_ref,
                      "event": "pushed", "status": "pushed",
                      "payload": {"channel": channel}})
        return {"po_ref": po_ref, "status": "pushed", "channel": channel,
                "note": "推送已留痕；实际推送由连接器执行"}

    def _po_status(self, po_ref: str) -> str:
        """采购单当前态（含供应商回执终态：accepted/rejected）。"""
        return str(self._latest(po_ref).get("status") or "")

    def _po_lines(self, po_ref: str) -> list[dict[str, Any]]:
        """采购行只在 `proposed` 事件里；后续状态事件不带行。"""
        for ev in self._events():
            if ev.get("record") == "purchase_order" and ev.get("ref") == po_ref:
                lines = (ev.get("payload") or {}).get("lines")
                if lines:
                    return [dict(x) for x in lines]
        return []

    def purchase_order(self, po_ref: str) -> dict[str, Any]:
        """采购单当前态（注入采购行）；不存在或非采购单如实 NOT_FOUND。"""
        row = dict(self._latest(po_ref))
        if row.get("record") != "purchase_order":
            raise TemplateError("NOT_FOUND", f"采购订单不存在：{po_ref}")
        row["payload"] = dict(row.get("payload") or {})
        row["payload"]["lines"] = self._po_lines(po_ref)
        return row

    def received_lines(self, po_ref: str) -> list[dict[str, Any]]:
        """按到货预告聚合已申报收货量（只读；真正的入库事实在库存车道）。"""
        totals: dict[str, dict[str, Any]] = {}
        for ev in self._events():
            if ev.get("record") != "arrival_notice":
                continue
            payload = ev.get("payload") or {}
            if payload.get("po_ref") != po_ref:
                continue
            for line in payload.get("lines") or []:
                code = str(line.get("product_code") or line.get("product") or "")
                if not code:
                    continue
                bucket = totals.setdefault(code, {"product_code": code,
                                                  "qty": Decimal(0),
                                                  "unit": line.get("unit")})
                bucket["qty"] += _dec(line.get("qty"), "到货数量")
        return [{"product_code": c, "qty": _fmt(v["qty"]), "unit": v["unit"]}
                for c, v in sorted(totals.items())]

    def record_supplier_response(self, po_ref: str, decision: str, *,
                                 note: str = "",
                                 responded_by: str = "supplier-portal"
                                 ) -> dict[str, Any]:
        """供应商接单回执（SP 页面集回流）：写入与采购单同一状态机（同 ref 事件档）。

        - decision ∈ accepted/rejected；rejected 须附 note（可解释拒绝纪律）；
        - 仅已推送（pushed）采购单可回执；accepted 后到货预告/发货反馈照常
          （回执驱动到货预告编排）；rejected 为终态，后续车道一律拒绝；
        - 不建第二状态机：回执是 purchase_order 记录上的事件。
        """
        po = self._latest(po_ref)
        if po.get("record") != "purchase_order":
            raise TemplateError("INVALID_ARGUMENT", f"非采购订单：{po_ref}")
        if decision not in ("accepted", "rejected"):
            raise TemplateError("INVALID_ARGUMENT",
                                "接单回执 decision 须为 accepted / rejected",
                                detail={"decision": decision})
        if decision == "rejected" and not str(note or "").strip():
            raise TemplateError("INVALID_ARGUMENT",
                                "拒绝接单须附 note（可解释拒绝纪律）")
        status = str(po.get("status") or "")
        if status != "pushed":
            raise TemplateError("WORKFLOW_STATE",
                                f"采购订单当前态不接受接单回执（{status}）：{po_ref}",
                                detail={"po_ref": po_ref, "status": status})
        self._append({"record": "purchase_order", "ref": po_ref,
                      "event": f"supplier_{decision}", "status": decision,
                      "payload": {"decision": decision, "note": str(note or ""),
                                  "responded_by": responded_by},
                      "requested_by": responded_by,
                      "note": "供应商接单回执（SP 页面集回流）：写入采购单同一状态机；"
                              "rejected 终态拒绝留痕，不驱动到货预告"})
        return {"po_ref": po_ref, "decision": decision, "status": decision,
                "responded_by": responded_by}

    def delivery_feedbacks(self, po_ref: str) -> list[dict[str, Any]]:
        """某采购单的发货反馈记录（编排档同源 read 面）。"""
        return [e for e in self._events()
                if e.get("record") == "delivery_feedback"
                and (e.get("payload") or {}).get("po_ref") == po_ref]

    def record_delivery_feedback(self, po_ref: str, lines: list[dict[str, Any]], *,
                                 carrier: str = "", waybill_no: str = "",
                                 documents: list[str] | None = None,
                                 expected_day: str | None = None,
                                 responded_by: str = "supplier-portal"
                                 ) -> dict[str, Any]:
        """供应商发货反馈（SP 页面集回流）：回执留痕 + 自动生成到货预告。

        - 行级发货明细必带（product_code + 正数 qty）；物流商/单号/凭证影像可选；
        - 与入库任务联动（编排面同源）：反馈自动生成到货预告，入库任务由到货
          预告驱动（租户侧车道），本方法不直接开任务；
        - 凭证影像件仅存引用（中台文件服务上传契约另行接入，本层不收文件体）。
        """
        po = self._latest(po_ref)
        if po.get("record") != "purchase_order":
            raise TemplateError("INVALID_ARGUMENT", f"非采购订单：{po_ref}")
        status = str(po.get("status") or "")
        if status not in ("pushed", "accepted"):
            raise TemplateError("WORKFLOW_STATE",
                                f"采购订单当前态不接受发货反馈（{status}）：{po_ref}",
                                detail={"po_ref": po_ref, "status": status})
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "发货反馈行不得为空")
        norm: list[dict[str, Any]] = []
        for ln in lines:
            # 行键名兼容（2026-11-08 跨入口实测）：小程序发货反馈页发的是
            # `{product, qty}`（pages/sp/delivery-feedback/index.tsx），本函数此前
            # 只认 `product_code` —— 真前端走这条路径必 400，而单测手工造的是
            # product_code 所以全绿（跨入口形状漂移，单侧测试是伪证）。
            code = str(ln.get("product_code") or ln.get("product")
                       or ln.get("productId") or "").strip()
            if not code:
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"发货反馈行缺商品编码（product_code/product/productId）：{ln!r}")
            qty = _dec(ln.get("qty"), "发货数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", "发货数量须 > 0")
            norm.append({"product_code": code, "qty": _fmt(qty),
                         "unit": str(ln.get("unit") or "")})
        ref = _ref("DF", f"{self._tenant}|{po_ref}|{uuid.uuid4().hex}")
        self._append({"record": "delivery_feedback", "ref": ref,
                      "event": "created", "status": "recorded",
                      "payload": {"po_ref": po_ref, "lines": norm,
                                  "carrier": str(carrier or ""),
                                  "waybill_no": str(waybill_no or ""),
                                  "documents": [str(d) for d in (documents or [])],
                                  "responded_by": responded_by},
                      "requested_by": responded_by,
                      "note": "供应商发货反馈（SP 页面集回流）：与入库任务联动"
                              "（到货预告自动生成）；凭证影像件仅存引用"})
        arrival = self.record_arrival_notice(po_ref, norm, expected_day=expected_day,
                                             requested_by=responded_by)
        return {"feedback_ref": ref, "po_ref": po_ref,
                "arrival_ref": arrival["ref"], "lines": norm,
                "kernel": arrival.get("kernel")}

    # ---- 4) 到货预告 ----

    def _to_purchase_unit(self, code: str, qty: Any, from_unit: str,
                          to_unit: str) -> Decimal | None:
        """按商品主档单位表把数量换算到采购单位；不可换算返回 None（不猜）。"""
        value = _dec(qty, "到货数量")
        src = str(from_unit or "").strip()
        dst = str(to_unit or "").strip()
        if not src or not dst or src == dst:
            return value
        product = self._master.find_by_code("product", code)
        if product is None:
            return None
        rates = {str(u.get("unit")): _dec(u.get("rate"), "单位换算率")
                 for u in product["payload"].get("units") or []}
        if src not in rates or dst not in rates or rates[dst] == 0:
            return None
        return value * rates[src] / rates[dst]

    def record_arrival_notice(self, po_ref: str, lines: list[dict[str, Any]], *,
                              expected_day: str | None = None,
                              requested_by: str | None = None) -> dict[str, Any]:
        po = self._latest(po_ref)
        if po.get("record") != "purchase_order" or po.get("status") \
                not in ("pushed", "accepted"):
            raise TemplateError("WORKFLOW_STATE",
                                f"采购订单未推送/未接单不得录到货预告：{po_ref}")
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "到货预告行不得为空")
        # 超收硬拒：按商品单位换算到采购单位后累计比较；单位不可换算时交给
        # 三方匹配如实报数量差异，不猜。
        ordered: dict[str, tuple[Decimal, str]] = {}
        for ln in self._po_lines(po_ref):
            code = str(ln.get("product_code") or "")
            if code:
                ordered[code] = (_dec(ln.get("qty"), "采购量"),
                                 str(ln.get("purchase_unit") or ""))
        already: dict[str, Decimal] = {}
        for rec in self.received_lines(po_ref):
            code = rec["product_code"]
            conv = self._to_purchase_unit(code, rec["qty"], rec.get("unit") or "",
                                          ordered.get(code, (Decimal(0), ""))[1])
            if conv is not None:
                already[code] = already.get(code, Decimal(0)) + conv
        for idx, ln in enumerate(lines, start=1):
            code = str(ln.get("product_code") or ln.get("product") or "").strip()
            if not code or code not in ordered:
                continue
            cap, unit = ordered[code]
            if not str(ln.get("unit") or "").strip():
                continue  # 到货行没写单位：不猜，交三方匹配报数量差异
            conv = self._to_purchase_unit(code, ln.get("qty"), ln.get("unit") or "",
                                          unit)
            if conv is None:
                continue
            total = already.get(code, Decimal(0)) + conv
            # 采购量是四舍五入后的字符串，换算值可能多出末位；给 1e-6 容差。
            if total > cap + Decimal("0.000001"):
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"超收（第 {idx} 行）：{code} 采购 {_fmt(cap)} {unit}，"
                    f"本次折算后累计 {_fmt(total)} {unit}",
                    detail={"product_code": code, "ordered": _fmt(cap),
                            "requested": _fmt(conv), "unit": unit})
        ref = _ref("AN", f"{self._tenant}|{po_ref}|{uuid.uuid4().hex}")
        self._append({"record": "arrival_notice", "ref": ref,
                      "event": "created", "status": "open",
                      "payload": {"po_ref": po_ref,
                                  "expected_day": expected_day,
                                  "lines": [dict(l) for l in lines]},
                      "requested_by": requested_by or self._default_by,
                      "note": "到货预告（供应商门户/页面集回流）"})
        # 编排记录先落盘：它是工作流真相（这单到货申报确实发生了）。事件层随后补，
        # 逐行幂等（stable_id = ref:行号），补失败也只会让这一行的 kernel 段报错，
        # 不会留下「有事件无单据」或「有单据却谎称有事件」两种残局。
        facts = self._emit_arrival_facts(ref, po_ref, lines,
                                         requested_by or self._default_by)
        return {"ref": ref, "record": "arrival_notice", "po_ref": po_ref,
                "lines": len(lines), "kernel": facts}

    # ---- 事件层：到货事实 → 对象数量面 → 过账（establish-erp-event-kernel 7.1）----

    def _emit_arrival_facts(self, ref: str, po_ref: str,
                            lines: list[dict[str, Any]],
                            requested_by: str) -> dict[str, Any]:
        """把到货预告逐行落成 `goods_received` 事件，投影库存并触发过账。

        三个口径决定（都写在这里，因为它们是「事实怎么进库」的关键）：

        1. **一行一事件，键是 `ref:行号`**：同一单同商品两行是两笔事实，不能用行内容
           做幂等键；键绑在到货预告 ref 上，重放同一 ref 由内核按
           (租户, 车道, stable_id) 去重，不会重复计数。
        2. **库位/批次/单位缺省写 `__unknown__`**：SP 到货预告不带库位（库位在入库
           任务才定），写空串会被内核读成「没有」并拒收必填字段；显式未知才是
           「此刻不知道」。库存按未知库位维度累计，读方能看到维度而不是看见一个假的库位。
        3. **过账权仍在核心**：金额与科目由内核的生效过账规则派生；无规则、或缺规则
           引用的载荷字段（到货预告通常没有成本金额）时，内核挂待补清单并抛
           `POSTING_RULE_MISSING`。这里如实记 `posted=False` 与原因，**不伪造已过账**。
        """
        if self._kernel is None:
            return {"ok": False, "skipped": "no_kernel", "lines": [],
                    "reason": "未注入 KernelClient：到货事实未落事件层，"
                              "库存数量面与分录都不会有这一笔"}
        out: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, raw in enumerate(lines, start=1):
            line = dict(raw)
            sku = str(line.get("product_code") or line.get("product")
                      or line.get("productId") or "").strip()
            if not sku:
                errors.append({"line": idx, "code": "INVALID_ARGUMENT",
                               "message": f"到货行缺商品编码：{line!r}"})
                continue
            qty = _dec(line.get("qty"), f"到货数量（第 {idx} 行）")
            unit = str(line.get("unit") or "").strip() or UNKNOWN
            warehouse = str(line.get("warehouse") or "").strip() or UNKNOWN
            lot = str(line.get("lot") or "").strip() or UNKNOWN
            stable_id = f"{ref}:{idx}"
            payload = {"sku": sku, "quantity": _fmt(qty), "unit": unit,
                       "warehouse": warehouse, "lot": lot, "po_ref": po_ref}
            # 金额类可选字段只在到货行真的带了才写：没带就是「不知道金额」，
            # 过账规则引用 payload.cost 时内核会如实挂待补（不猜金额），
            # 而不是拿 0 顶上把账记平。
            for opt in ("cost", "currency"):
                if line.get(opt) not in (None, ""):
                    payload[opt] = str(line[opt])
            try:
                event = self._kernel.ingest_event(
                    "goods_received", stable_id, datetime.now(timezone.utc), payload,
                    source_ref=ref,
                    provenance={"source": "supplier-arrival-notice",
                                "arrival_ref": ref, "po_ref": po_ref,
                                "requested_by": requested_by})
            except Exception as exc:  # noqa: BLE001 — 协议边界：内存错误码不做类型依赖
                errors.append(_kernel_error(idx, "ingest_event", exc))
                continue
            balance = None
            try:
                balance = self._kernel.project_event(
                    event["id"], "sku", sku, _fmt(qty), unit,
                    {"warehouse": warehouse, "lot": lot})
            except Exception as exc:  # noqa: BLE001
                errors.append(_kernel_error(idx, "project_event", exc))
            posting: dict[str, Any]
            try:
                posting = dict(self._kernel.post_event(event["id"]))
            except Exception as exc:  # noqa: BLE001
                posting = {"posted": False, "reason": "rule_missing_or_incomplete",
                           **_kernel_error(idx, "post_event", exc)}
            out.append({"line": idx, "stable_id": stable_id,
                        "event_id": event["id"], "event_status": event.get("status"),
                        "duplicate": event.get("duplicate", False),
                        "quantity": _fmt(qty), "unit": unit,
                        "dimension": {"warehouse": warehouse, "lot": lot},
                        "balance": (balance or {}).get("quantity"),
                        "posted": posting.get("posted", False),
                        "txn_id": posting.get("txn_id"),
                        "posting_reason": posting.get("reason"),
                        "posting_code": posting.get("code"),
                        "posting_error": posting.get("message")})
        return {"ok": not errors, "lines": out, "errors": errors}


    # ---- 5) 入库任务（执行归外部 WMS）----

    def create_inbound_task(self, arrival_ref: str, warehouse: str, *,
                            requested_by: str | None = None) -> dict[str, Any]:
        an = self._get(arrival_ref)
        if an.get("record") != "arrival_notice":
            raise TemplateError("INVALID_ARGUMENT", f"非到货预告：{arrival_ref}")
        ref = _ref("IB", f"{self._tenant}|{arrival_ref}|{warehouse}")
        # 行键名兼容 + 缺键如实拒绝（2026-11-08）：到货预告把前端载荷原样存
        # （SP 页面集提交的是 {product, qty}），这里旧实现只读 product_code，
        # 会把商品编码**静默存成空串**——不是 400 而是脏数据，下游 WMS 对账才炸。
        lines = []
        for ln in an["payload"]["lines"]:
            code = str(ln.get("product_code") or ln.get("product")
                       or ln.get("productId") or "").strip()
            if not code:
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"到货预告行缺商品编码（product_code/product/productId）：{ln!r}")
            lines.append({"product_code": code, "qty": str(ln.get("qty")),
                          "unit": str(ln.get("unit") or "")})
        self._append({"record": "inbound_task", "ref": ref,
                      "event": "created", "status": "open",
                      "payload": {"arrival_ref": arrival_ref,
                                  "warehouse": str(warehouse), "lines": lines},
                      "requested_by": requested_by or self._default_by,
                      "note": "入库任务单已生成：执行归外部 WMS（PDA/波次），"
                              "台账单向同步，编排层零写 WMS"})
        return {"ref": ref, "record": "inbound_task", "warehouse": str(warehouse),
                "lines": lines,
                "note": "入库任务已生成：执行归外部 WMS；"
                        "入库落账经 KernelClient proposal 车道（由账务面驱动）"}


class _InMemoryBudgetLedger:
    """委托预算账本：落在编排事件档里（只追加、按租户分文件）。

    为什么复用事件档而不是新开一张表：委托消费本身就是一条经营事实
    （「这个 agent 代这个委托人花了多少」），它该和订单在同一条流水上可查。
    另建一张表就是第二个真源，而预算的计算必须与订单落账同源。

    shortcut: 每次 spent() 全量扫描事件档。单人店的量级够用；量大了要换成
    按 scope 预聚合（与 registry 的 mongo_counter 同思路），换的时候改这个类即可，
    调用方只依赖 spent/consume 两个方法。
    """

    def __init__(self, log: Any, tenant: str) -> None:
        self._log = log
        self._tenant = tenant

    def _spent_events(self) -> list[dict[str, Any]]:
        return [e for e in self._log.events()
                if e.get("record") == "budget_consume"
                and e.get("tenant_id") == self._tenant]

    def spent(self, scope_key: str) -> Decimal:
        total = Decimal(0)
        for e in self._spent_events():
            if str((e.get("payload") or {}).get("scope") or "") == scope_key:
                total += Decimal(str((e.get("payload") or {}).get("amount") or 0))
        return total

    def consume(self, scope_key: str, amount: Decimal) -> None:
        self._log.append({"schema": ORCH_SCHEMA, "tenant_id": self._tenant,
                          "record": "budget_consume", "status": "accepted",
                          "payload": {"scope": scope_key,
                                      "amount": format(amount, "f")},
                          "requested_by": "order-budget"})


class OrderOrchestrator:
    """订单受理编排：信用校验（fail-closed）→ 取价 → 信用占用 → 订单确认 → 履约移交。"""

    def __init__(self, tenant_id: str, data_dir: str | Path,
                 kernel: KernelClient, master: MasterData,
                 pricing: PricingRuleBook, *, base_currency: str = "CNY"):
        self._tenant = tenant_id
        self._kernel = kernel
        self._master = master
        self._pricing = pricing
        self._currency = base_currency
        self._log = EventLog(Path(data_dir) / f"orchestration-{tenant_id}.jsonl")

    # ---- 事件档（与采购共享编排档）----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, record: dict[str, Any]) -> None:
        self._log.append({"schema": ORCH_SCHEMA, "tenant_id": self._tenant,
                          **record})

    def _latest(self, ref: str) -> dict[str, Any]:
        hits = [e for e in self._events() if e.get("ref") == ref]
        if not hits:
            raise TemplateError("NOT_FOUND", f"编排记录不存在：{ref}")
        return hits[-1]

    def pending_requests(self) -> list[dict[str, Any]]:
        return [e for e in self._events() if e.get("status") == "pending"]

    # ---- 受理 ----

    def accept_order(self, customer_id: str, lines: list[dict[str, Any]], day: str,
                     *, requested_by: str = "agent") -> dict[str, Any]:
        """订单受理：信用校验 → 取价 → 信用占用 → 订单提案（pending）。

        额度不足 fail-closed 拒单：返回 accepted=False + 额度明细解释
        （limit/ar_balance/reserved/available/requested/shortfall），不落订单、
        不占额度、不伪造可履约。
        """
        customer = self._master.get_entity(str(customer_id))
        if customer is None or customer["kind"] != "customer":
            raise TemplateError("NOT_FOUND", f"客户未建档：{customer_id}")
        if customer.get("state") == "frozen":
            raise TemplateError("MASTER_DATA_STATE",
                                f"客户已冻结，不得受理订单：{customer_id}")
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "订单行不得为空")

        # ---- 1) 取价（先价后信用，解释单携带金额）----
        priced: list[dict[str, Any]] = []
        total = Decimal(0)
        for ln in lines:
            code = str(ln.get("product_code") or "").strip()
            prod = self._master.find_by_code("product", code)
            if prod is None:
                raise TemplateError("NOT_FOUND", f"商品未建档：{code}")
            if prod.get("state") != "active":
                raise TemplateError("MASTER_DATA_STATE",
                                    f"商品非可售状态（{prod.get('state')}）：{code}")
            qty = _dec(ln.get("qty"), "订单数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", "订单数量须 > 0")
            unit = str(ln.get("unit") or "")
            if unit:
                # 多单位下单：换算到销售单位计价留痕（qty 保留原单位）
                self._master.convert_qty(code, qty, unit, unit)
            quote = self._pricing.resolve_price(self._tenant, str(customer_id),
                                                code, day, qty)
            total += Decimal(quote["line_total"])
            priced.append({**quote, "unit": unit,
                           **({"note": ln["note"]} if ln.get("note") else {})})

        # ---- 2) 信用校验（fail-closed 可解释拒单）----
        # 「未登记额度」必须与「额度不足」区分（2026-11-08 产上首现）：此前
        # query_credit 回 NOT_FOUND（MCP 形态是 {ok:false,...} 错误壳，进程内形态
        # 抛 ErpError），下一行 `_dec(None)` 把它报成
        # `INVALID_ARGUMENT: 信用额度 limit 非法：None` —— 看着像调用方传错参数，
        # 实则是运维前置动作（set_credit_limit）没做。先判形态，给可执行的错误码。
        try:
            credit = self._kernel.query_credit(str(customer_id)) or {}
        except Exception as exc:  # 进程内形态：ErpError NOT_FOUND
            if getattr(exc, "code", None) != "NOT_FOUND":
                raise
            raise TemplateError(
                "CREDIT_NOT_REGISTERED",
                f"该客户未登记信用额度，不能受理订单：{customer_id}",
                detail={"customer_id": str(customer_id),
                        "remedy": "运维在内核登记信用额度（set_credit_limit）后重试"}) from exc
        if not isinstance(credit, dict) or credit.get("ok") is False \
                or credit.get("limit") in (None, ""):
            err = (credit.get("error") or {}) if isinstance(credit, dict) else {}
            if isinstance(credit, dict) and credit.get("ok") is False \
                    and err.get("code") not in (None, "NOT_FOUND"):
                raise TemplateError(str(err.get("code")),
                                    str(err.get("message") or "信用查询失败"))
            raise TemplateError(
                "CREDIT_NOT_REGISTERED",
                f"该客户未登记信用额度，不能受理订单：{customer_id}",
                detail={"customer_id": str(customer_id),
                        "remedy": "运维在内核登记信用额度（set_credit_limit）后重试"})
        limit = _dec(credit.get("limit"), "信用额度 limit")
        ar = _dec(credit.get("ar_balance"), "应收余额 ar_balance")
        reserved = _dec(credit.get("reserved"), "已占用 reserved")
        available = _dec(credit.get("available"), "可用额度 available")
        if total > available:
            return {
                "accepted": False, "stage": "credit_check", "order_ref": None,
                "explanation": {
                    "customer_id": str(customer_id),
                    "limit": _fmt(limit), "ar_balance": _fmt(ar),
                    "reserved": _fmt(reserved), "available": _fmt(available),
                    "requested_amount": _fmt(total.quantize(Decimal("0.000001"))),
                    "shortfall": _fmt((total - available)
                                     .quantize(Decimal("0.000001"))),
                    "currency": self._currency,
                    "note": "订单金额超出可用信用额度（额度 = limit - 应收 - 已占用），"
                            "fail-closed 拒单；回款或调额后可重新下单",
                },
            }

        # ---- 3) 信用占用（账本记账；stable_id 幂等）----
        # 失效时点由模板层按单据类型给出：内核行业无关，不知道一张订单该活多久。
        # 未声明的占用无法被识别为孤儿（change: close-orphan-credit-reservations）。
        order_seed = f"{self._tenant}|{customer_id}|{day}|{uuid.uuid4().hex}"
        order_ref = _ref("SO", order_seed)
        credit_stable = hashlib.sha1(
            f"credit-reserve|{self._tenant}|{order_ref}".encode()).hexdigest()
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=_order_reservation_days())
        ).isoformat()
        reserve = self._kernel.reserve_credit(
            str(customer_id), credit_stable, _fmt(total.quantize(Decimal("0.000001"))),
            self._currency, source_ref=f"order:{order_ref}", expires_at=expires_at)

        # ---- 4) 订单提案（模板确认车道）----
        self._append({"record": "order", "ref": order_ref,
                      "request_id": uuid.uuid4().hex,
                      "event": "proposed", "status": "pending",
                      "payload": {
                          "customer_id": str(customer_id), "day": day,
                          "lines": priced,
                          "amount_total": _fmt(total.quantize(Decimal("0.000001"))),
                          "currency": self._currency,
                          "credit_reservation": {"stable_id": credit_stable,
                                                 "amount": _fmt(total.quantize(
                                                     Decimal("0.000001"))),
                                                 "kernel_result": reserve},
                      },
                      "requested_by": requested_by,
                      "note": "订单提案经确认车道：确认后履约移交"})
        return {"accepted": True, "order_ref": order_ref, "status": "pending",
                "request_id": self._latest(order_ref)["request_id"],
                "amount_total": _fmt(total.quantize(Decimal("0.000001"))),
                "currency": self._currency,
                "credit_reservation": {"stable_id": credit_stable,
                                       "amount": _fmt(total.quantize(Decimal("0.000001")))},
                "priced_lines": priced}

    def accept_prepaid_order(self, lines: list[dict[str, Any]], day: str,
                             *,
                             channel: str | None = None,
                             ship_to: dict[str, Any] | None = None,
                             buyer_ref: str | None = None,
                             requested_by: str = "storefront",
                             grant_budget: Any | None = None,
                             grant_jti: str | None = None,
                             budget_ledger: Any | None = None,
                             quoted: dict[str, Any] | None = None,
                             coupon_rule: dict[str, Any] | None = None,
                             promo_rules: list[dict[str, Any]] | None = None,
                             stock_reservation: dict[str, Any] | None = None,
                             buyer_note: str | None = None,
                             shipping_rule: dict[str, Any] | None = None,
                             stock_status: str = "unverified",
                             ordered_at: str | None = None) -> dict[str, Any]:
        """零售预付单受理（change establish-ai-native-ecommerce-stack 0.7/0.8）。

        与 `accept_order` 的差别只有三处，**其余全部复用**（同一张订单事件档、同一
        确认车道、同一履约移交、同一取价引擎）：

        1. 不需要客户档案：零售买家没有 `customer` 主数据记录，归属用 `buyer_ref`
           （下单渠道给的买家标识，可为空）。
        2. 取价走零售层（`resolve_retail_price`，按渠道），**不回落 B2B 三层**。
        3. **不碰信用额度**：不查 `query_credit`、不调 `reserve_credit`、不产生占用行。
           预付与赊销的区分写在订单事实的 `settlement_mode` 字段上，不靠「有没有客户
           档案」推断（spec `erp-credit-reservation`「预付单不进入信用占用生命周期」）。
        """
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "订单行不得为空")
        if not ship_to:
            raise TemplateError(
                "INVALID_ARGUMENT", "零售订单须提供收货联系信息（ship_to）",
                detail={"missing": "ship_to"})
        for field in ("name", "phone"):
            if not str(ship_to.get(field) or "").strip():
                raise TemplateError(
                    "INVALID_ARGUMENT", f"收货信息缺 {field}",
                    detail={"missing": f"ship_to.{field}"})
        if not channel:
            raise TemplateError(
                "INVALID_ARGUMENT", "零售订单须声明渠道（channel）——零售价按渠道取",
                detail={"missing": "channel"})

        # ---- 1) 取价（零售层，无可售零售价即拒）----
        # 带 `quoted` 时成交价取自那条报价（accept-quote 车道）：报价是由 ref 指定的
        # 一次性承诺，没有「按作用域自动匹配」的语义，所以不做第五个取价层（设计 D5）。
        # 无 `quoted` 时下面的取价路径**逐字节不变**（与阶 0 上产纪律一致）。
        quoted = quoted or None
        if quoted is not None:
            qprice = _dec(quoted.get("unit_price"), "报价单价")
            if qprice <= 0:
                raise TemplateError("INVALID_ARGUMENT", "报价单价须 > 0")
            qcur = str(quoted.get("currency") or self._currency)
            qref = str(quoted.get("quote_ref") or "")
            if not qref:
                raise TemplateError("INVALID_ARGUMENT", "quoted 须带 quote_ref（成交价须可回溯）",
                                    detail={"missing": "quoted.quote_ref"})
        priced: list[dict[str, Any]] = []
        total = Decimal(0)
        for ln in lines:
            code = str(ln.get("product_code") or "").strip()
            prod = self._master.find_by_code("product", code)
            if prod is None:
                raise TemplateError("NOT_FOUND", f"商品未建档：{code}")
            if prod.get("state") != "active":
                raise TemplateError("MASTER_DATA_STATE",
                                    f"商品非可售状态（{prod.get('state')}）：{code}")
            qty = _dec(ln.get("qty"), "订单数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", "订单数量须 > 0")
            if quoted is not None:
                # 报价成交：单价来自报价、币种来自报价；仍校验商品可售（主数据状态闸
                # 不因「谈好了」而跳过——停售商品不能因为有一条旧报价就卖出去）。
                quote = {
                    "tenant": self._tenant, "channel": channel, "product": code,
                    "day": day, "qty": str(qty), "sellable": True,
                    "unit_price": _fmt(qprice),
                    "line_total": _fmt((qprice * qty).quantize(Decimal("0.000001"))),
                    "currency": qcur,
                    "rule_chain": [{"layer": "quote", "rule_id": qref,
                                    "rate_source": f"quote/{qref}",
                                    "effect": f"报价单价 {qprice}"}],
                    "unsourced_skipped": [],
                    "caliber_note": "成交价取自报价（协商结果），不回落到零售层",
                }
            else:
                # 变体价覆盖零售层（change retail-loop-hardening）：变体声明了 price 就用它；
                # 缺价回落基础零售价。变体不存在即拒（不静默按基础价卖错规格）。
                variant_id = str(ln.get("variant_id") or "").strip()
                vprice = None
                vlabel = None
                if variant_id:
                    variants = (prod.get("payload") or {}).get("variants") or []
                    hit = next((v for v in variants
                                if isinstance(v, dict)
                                and str(v.get("id")) == variant_id), None)
                    if hit is None:
                        raise TemplateError(
                            "INVALID_ARGUMENT",
                            f"商品无此变体：{code}/{variant_id}",
                            detail={"product_code": code, "variant_id": variant_id})
                    vlabel = hit.get("label")
                    if hit.get("price") not in (None, ""):
                        vprice = hit.get("price")
                if vprice is not None:
                    try:
                        vamt = Decimal(str(vprice))
                    except (InvalidOperation, TypeError) as exc:
                        raise TemplateError(
                            "INVALID_ARGUMENT",
                            f"变体价格非法：{vprice!r}") from exc
                    if vamt <= 0:
                        raise TemplateError("INVALID_ARGUMENT", "变体价格须 > 0")
                    quote = {
                        "tenant": self._tenant, "channel": channel, "product": code,
                        "day": day, "qty": str(qty), "sellable": True,
                        "unit_price": _fmt(vamt),
                        "line_total": _fmt((vamt * qty).quantize(Decimal("0.000001"))),
                        "currency": self._currency,
                        "rule_chain": [{"layer": "variant", "rule_id": variant_id,
                                        "rate_source": f"variant/{code}/{variant_id}",
                                        "effect": f"变体单价 {vamt}"}],
                        "unsourced_skipped": [],
                        "caliber_note": "成交价取自变体价（覆盖零售层）",
                    }
                else:
                    quote = self._pricing.resolve_retail_price(
                        self._tenant, channel, code, day, qty)
                    if not quote.get("sellable"):
                        raise TemplateError(
                            "MASTER_DATA_STATE",
                            f"商品在当前渠道无可售零售价：{code}",
                            detail={"product_code": code, "channel": channel,
                                    "reason": quote.get("reason")})
                if variant_id:
                    quote["variant"] = {"id": variant_id, "label": vlabel}
                comps = (prod.get("payload") or {}).get("components")
                if comps:
                    quote["components"] = comps
            total += Decimal(quote["line_total"])
            priced.append({**quote, "unit": str(ln.get("unit") or "")})

        subtotal = total
        promo_record: dict[str, Any] | None = None
        # 自动满减（change storefront-ops-batch）：选满足门槛且立减最大的一档，先于券。
        if promo_rules:
            best = None
            for r in promo_rules:
                try:
                    th = Decimal(str(r.get("threshold")))
                    red = Decimal(str(r.get("reduce")))
                except (InvalidOperation, TypeError):
                    continue
                if red > 0 and subtotal >= th and (best is None or red > best[1]):
                    best = (r, red, th)
            if best is not None:
                disc = min(best[1], subtotal)
                total = subtotal - disc
                promo_record = {"id": best[0].get("id"), "threshold": _fmt(best[2]),
                                "reduce": _fmt(best[1]), "discount": _fmt(disc)}
        coupon_record: dict[str, Any] | None = None
        if coupon_rule:
            from .coupons import CouponBook
            CouponBook.check_min_total(coupon_rule, subtotal)
            discount = CouponBook.compute(coupon_rule, total)
            total = total - discount
            if total < 0:
                total = Decimal(0)
            coupon_record = {"code": coupon_rule.get("code"),
                             "kind": coupon_rule.get("kind"),
                             "value": coupon_rule.get("value"),
                             "discount": _fmt(discount)}
        # 订单级 discount = 满减 + 券（两者都已从 total 扣掉），保证
        # subtotal - discount + shipping_fee == amount_total。
        discount_total = (Decimal((promo_record or {}).get("discount") or "0")
                          + Decimal((coupon_record or {}).get("discount") or "0"))
        shipping_fee = Decimal(0)
        if shipping_rule:
            try:
                fee = Decimal(str(shipping_rule.get("fee") or 0))
            except (InvalidOperation, TypeError):
                fee = Decimal(0)
            free_over = shipping_rule.get("free_over")
            if free_over not in (None, ""):
                try:
                    if subtotal >= Decimal(str(free_over)):
                        fee = Decimal(0)
                except (InvalidOperation, TypeError):
                    pass
            if fee > 0:
                shipping_fee = fee
                total += fee
        amount = _fmt(total.quantize(Decimal("0.000001")))

        # ---- 1.5) 委托预算闸（agent 自主下单时唯一的上限）----
        # 价格是上面服务端取的，不接受调用方声明；有 budget 的委托超限即拒。
        # 无 budget（人或未限额度）→ 只受租户额度约束，本层放行（与
        # fd-mcp-registry 的 grant_budget 同语义）。
        budget_verdict = {"allowed": True, "reason": "no_grant_context"}
        if grant_budget is not None or grant_jti:
            from .order_budget import BudgetScope, enforce_order_budget

            scope = BudgetScope(grant_jti=str(grant_jti or "unknown"),
                                run_id=None)
            ledger = budget_ledger
            if ledger is None:
                ledger = _InMemoryBudgetLedger(self._log, self._tenant)
            budget_verdict = enforce_order_budget(
                ledger, scope=scope, budget=grant_budget, order_total=amount)
            if not budget_verdict.allowed:
                raise TemplateError(
                    "BUDGET_EXHAUSTED",
                    f"本次委托额度不足以支付本单：{budget_verdict.reason}",
                    detail={"grant_jti": str(grant_jti or ""),
                            "limit": budget_verdict.limit,
                            "used": budget_verdict.used,
                            "remaining": budget_verdict.remaining,
                            "order_total": amount})

        order_ref = _ref("SO", f"{self._tenant}|retail|{day}|{uuid.uuid4().hex}")
        self._append({"record": "order", "ref": order_ref,
                      "request_id": uuid.uuid4().hex,
                      "event": "proposed", "status": "pending",
                      "payload": {
                          "settlement_mode": "prepaid",
                          "customer_id": None,
                          "buyer_ref": buyer_ref,
                          "channel": channel,
                          "ship_to": dict(ship_to),
                          "day": day,
                          # 真实下单时刻（含时分秒）。`day` 只有日期，超时关单按它
                          # 算 TTL 会把同一整天不同时刻的单判成同一时刻（漂移到 UTC 午夜）。
                          "ordered_at": ordered_at or _now_iso(),
                          "lines": priced,
                          "amount_total": amount,
                          "subtotal": _fmt(subtotal.quantize(Decimal("0.000001"))),
                          "discount": _fmt(discount_total),
                "shipping_fee": _fmt(shipping_fee),
                          "shipping_fee": _fmt(shipping_fee),
                          **({"coupon": coupon_record} if coupon_record else {}),
                          **({"promo": promo_record} if promo_record else {}),
                          **({"stock_reservation": stock_reservation}
                             if stock_reservation else {}),
                          **({"buyer_note": str(buyer_note)[:200]} if buyer_note else {}),
                          "currency": self._currency,
                          # 库存核对状态（change retail-loop-hardening）：零售单无仓库/批次
                          # 映射，不硬拦；如实标 unverified，不谎称已核。
                          "stock_status": stock_status,
                          "grant_jti": grant_jti,
                          "budget_verdict": (budget_verdict if isinstance(budget_verdict, dict)
                                              else asdict(budget_verdict)),
                          **({"quote_ref": quoted["quote_ref"]}
                             if quoted is not None else {}),
                      },
                      "requested_by": requested_by,
                      "note": "零售预付单：不占信用额度；确认后移交履约，"
                              "到账事实另行登记（payment_received）"})
        return {"accepted": True, "order_ref": order_ref, "status": "pending",
                "request_id": self._latest(order_ref)["request_id"],
                "amount_total": amount, "currency": self._currency,
                "subtotal": _fmt(subtotal.quantize(Decimal("0.000001"))),
                "discount": _fmt(discount_total),
                "shipping_fee": _fmt(shipping_fee),
                **({"coupon": coupon_record} if coupon_record else {}),
                **({"promo": promo_record} if promo_record else {}),
                "settlement_mode": "prepaid",
                "payment_state": "awaiting_payment",
                "stock_status": stock_status,
                "priced_lines": priced,
                **({"quote_ref": quoted["quote_ref"]} if quoted is not None else {})}

    def confirm_order(self, request_id: str, *,
                      decided_by: str = "owner") -> dict[str, Any]:
        """订单确认（确认车道）→ 履约移交记录（handoff 到交付编排）。"""
        events = self._events()
        target = next((e for e in events
                       if e.get("request_id") == request_id
                       and e.get("status") == "pending"), None)
        if target is None:
            raise TemplateError("NOT_FOUND", f"待确认请求不存在或已裁决：{request_id}")
        # 预付单未到账不得确认（change establish-ai-native-ecommerce-stack 0.12）：
        # 确认会移交履约，等于放货；「未付款不发货」要在这一道挡住，而不是靠下游自觉。
        payload = target.get("payload") or {}
        if payload.get("settlement_mode") == "prepaid" \
                and not any(e.get("record") == "payment_received"
                            and e.get("order_ref") == target["ref"]
                            and e.get("status") == "accepted"
                            for e in events):
            raise TemplateError(
                "WORKFLOW_STATE",
                f"预付单尚未到账，不可确认（{target['ref']}）",
                detail={"order_ref": target["ref"], "payment_state": "awaiting_payment"})
        target["status"] = "confirmed"
        target["decided_by"] = decided_by
        target["decided_at_note"] = "confirmed-lane"
        self._log.rewrite(events)
        self._append({"record": "order", "ref": target["ref"],
                      "event": "confirmed", "status": "confirmed",
                      "payload": target.get("payload") or {},
                      "decided_by": decided_by, "request_id": request_id})
        order_ref = target["ref"]
        handoff_ref = _ref("FH", f"{self._tenant}|{order_ref}|handoff")
        self._append({"record": "fulfillment_handoff", "ref": handoff_ref,
                      "event": "created", "status": "open",
                      "payload": {"order_ref": order_ref,
                                  "lines": target["payload"]["lines"],
                                  "customer_id": target["payload"]["customer_id"]},
                      "note": "履约移交：交付编排（fulfillment）按商品行编排路径"})
        return {"order_ref": order_ref, "status": "confirmed",
                "handoff_ref": handoff_ref,
                "note": "订单确认并移交履约；收入/应收落账随交付确认经内核 proposal 车道"}

    def record_payment_received(self, order_ref: str, *, amount: str,
                                currency: str = "CNY",
                                received_at: str | None = None,
                                proof_ref: str = "",
                                idempotency_key: str | None = None,
                                recorded_by: str = "merchant") -> dict[str, Any]:
        """登记「收款到账」事实（change establish-ai-native-ecommerce-stack 0.11）。

        三条纪律：

        1. **只记事实，不落分录**：钱进的是商家自有账户，平台不代收、不留存。
           落分录等于虚增平台资产。这条事实不参与过账（`requires_posting: false`）。
        2. **幂等**：同一 `idempotency_key`（缺省=订单号+金额）重复登记返回首次结果，
           **不追加第二条事件**——重复确认不能变成二次入账。
        3. **不改订单状态**：它只是「钱到了」这个事实；订单一律经确认车道前进，
           两者是不同的事（到账早于确认、或确认后补记到账都合法）。
        """
        order = self._latest(order_ref)
        if order.get("record") != "order":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        try:
            amt = Decimal(str(amount))
        except (InvalidOperation, TypeError) as exc:
            raise TemplateError("INVALID_ARGUMENT", f"到账金额非法：{amount!r}") from exc
        if amt <= 0:
            raise TemplateError("INVALID_ARGUMENT", "到账金额须 > 0")
        if not str(proof_ref or "").strip():
            raise TemplateError(
                "INVALID_ARGUMENT", "到账登记须给凭据引用 proof_ref（银行流水/平台回单号）",
                detail={"missing": "proof_ref"})
        key = idempotency_key or f"{order_ref}|{_fmt(amt)}|{currency}"
        for ev in self._events():
            if ev.get("record") == "payment_received" \
                    and ev.get("idempotency_key") == key:
                return {"received": True, "order_ref": order_ref,
                        "payment_ref": ev.get("ref"), "duplicate": True,
                        "amount": ev.get("payload", {}).get("amount"),
                        "currency": ev.get("payload", {}).get("currency"),
                        "note": "同一幂等键已登记过：返回首次结果，事件层未新增"}
        payment_ref = _ref("PMT", f"{self._tenant}|{key}")
        self._append({
            # ref 用 payment_ref 而不是 order_ref：`_latest(order_ref)` 取的是该 ref 的
            # **最后一条**事件，付款事件若占用订单号的 ref 会把订单本身顶掉（实测）。
            "record": "payment_received", "ref": payment_ref,
            "order_ref": order_ref,
            "idempotency_key": key,
            "status": "accepted",
            "payload": {"order_ref": order_ref, "amount": _fmt(amt),
                        "currency": currency,
                        "received_at": received_at or datetime.now(
                            timezone.utc).isoformat(),
                        "proof_ref": str(proof_ref),
                        "requires_posting": False},
            "requested_by": str(recorded_by),
            "note": "收款到账事实：钱进商家自有账户，平台只记事实、不落分录、不经手资金",
        })
        return {"received": True, "order_ref": order_ref,
                "payment_ref": payment_ref, "duplicate": False,
                "amount": _fmt(amt), "currency": currency,
                "requires_posting": False}

    def amend_prepaid_order(self, order_ref: str, lines: list[dict[str, Any]],
                            day: str, *,
                            channel: str | None = None,
                            ship_to: dict[str, Any] | None = None,
                            requested_by: str = "storefront",
                            stock_reservation: dict[str, int] | None = None
                            ) -> dict[str, Any]:
        """修改**未付款的预付单**的商品行（ACP update）。

        只允许 pending + 未到账；按零售层重新取价，不信任调用方价格。旧提案事件标
        `superseded`，新事件同 ref、新 request_id，确认车道只会看到新的一条。
        收货信息缺省沿用原单。
        """
        ev = self._latest(order_ref)
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"预付单不存在：{order_ref}")
        if ev.get("status") == "cancelled":
            raise TemplateError("WORKFLOW_STATE", f"订单已取消，不可修改：{order_ref}")
        if ev.get("status") != "pending":
            raise TemplateError("WORKFLOW_STATE",
                                f"订单不可修改（当前 {ev.get('status')}）：{order_ref}")
        if any(e.get("record") == "payment_received"
               and e.get("order_ref") == order_ref
               and e.get("status") == "accepted"
               for e in self._events()):
            raise TemplateError("WORKFLOW_STATE",
                                f"订单已到账，不可修改：{order_ref}")
        if not lines:
            raise TemplateError("INVALID_ARGUMENT", "订单行不得为空")
        channel = channel or str(payload.get("channel") or "") or None
        if not channel:
            raise TemplateError("INVALID_ARGUMENT", "缺少渠道，无法按零售价重取")
        ship = dict(payload.get("ship_to") or {})
        if ship_to:
            ship.update({k: v for k, v in ship_to.items() if v})
        priced: list[dict[str, Any]] = []
        total = Decimal(0)
        for ln in lines:
            code = str(ln.get("product_code") or ln.get("item_id") or "").strip()
            prod = self._master.find_by_code("product", code)
            if prod is None:
                raise TemplateError("NOT_FOUND", f"商品未建档：{code}")
            if prod.get("state") != "active":
                raise TemplateError("MASTER_DATA_STATE",
                                    f"商品非可售状态（{prod.get('state')}）：{code}")
            qty = _dec(ln.get("qty") if "qty" in ln else ln.get("quantity"),
                       "订单数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", "订单数量须 > 0")
            quote = self._pricing.resolve_retail_price(
                self._tenant, channel, code, day)
            if not quote or not quote.get("sellable"):
                raise TemplateError("INVALID_ARGUMENT", f"无可售零售价：{code}")
            line_total = Decimal(str(quote["unit_price"])) * qty
            total += line_total
            priced.append({**quote, "qty": _fmt(qty),
                           "line_total": _fmt(line_total)})
        events = self._events()
        events = [e if not (e.get("ref") == order_ref
                            and e.get("record") == "order"
                            and e.get("status") == "pending") else {**e,
                                                                    "status": "superseded"}
                  for e in events]
        self._log.rewrite(events)
        new_payload = {**payload, "lines": priced,
                       "amount_total": _fmt(total), "currency": self._currency,
                       "ship_to": ship}
        # 改行要带走新的库存预占：原行的预占由调用方先释放，这里落新预占，
        # 取消时 _release_order_stock 才按新量回补（否则回补的是旧量）。
        if stock_reservation is not None:
            new_payload["stock_reservation"] = dict(stock_reservation)
            new_payload["stock_status"] = ("verified" if stock_reservation
                                           else "unverified")
        request_id = uuid.uuid4().hex
        self._append({"record": "order", "ref": order_ref,
                      "request_id": request_id,
                      "event": "amended", "status": "pending",
                      "payload": new_payload,
                      "requested_by": requested_by,
                      "note": "预付单改行：按零售层重取价；旧提案已 superseded"})
        return {"order_ref": order_ref, "status": "pending",
                "request_id": request_id, "amount_total": _fmt(total),
                "currency": self._currency,
                "settlement_mode": "prepaid",
                "payment_state": "awaiting_payment",
                "priced_lines": priced}

    def record_refund(self, order_ref: str, *, amount: str,
                      currency: str = "CNY", proof_ref: str = "",
                      idempotency_key: str | None = None,
                      recorded_by: str = "merchant") -> dict[str, Any]:
        """登记「退款已发生」事实（钱由商家线下退回；平台不经手资金、不落分录）。

        只允许对已到账的预付单；累计退款不得超过已到账金额；幂等键防重复登记。
        这是**事实留痕**，不是发起退款：没有退款执行接口。
        """
        order = self._latest(order_ref)
        payload = order.get("payload") or {}
        if order.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        events = self._events()
        paid = [e for e in events if e.get("record") == "payment_received"
                and e.get("order_ref") == order_ref
                and e.get("status") == "accepted"]
        if not paid:
            raise TemplateError("WORKFLOW_STATE", f"订单未到账，无法登记退款：{order_ref}")
        try:
            amt = Decimal(str(amount))
        except (InvalidOperation, TypeError) as exc:
            raise TemplateError("INVALID_ARGUMENT", f"退款金额非法：{amount!r}") from exc
        if amt <= 0:
            raise TemplateError("INVALID_ARGUMENT", "退款金额须 > 0")
        if not str(proof_ref or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "退款登记须给凭据引用 proof_ref",
                                detail={"missing": "proof_ref"})
        key = idempotency_key or f"{order_ref}|refund|{_fmt(amt)}"
        for ev in events:
            if ev.get("record") == "refund_recorded" \
                    and ev.get("idempotency_key") == key:
                return {"refunded": True, "order_ref": order_ref,
                        "refund_ref": ev.get("ref"), "duplicate": True,
                        "amount": (ev.get("payload") or {}).get("amount")}
        paid_total = sum(Decimal(str((e.get("payload") or {}).get("amount") or 0))
                         for e in paid)
        refunded = sum(Decimal(str((e.get("payload") or {}).get("amount") or 0))
                       for e in events if e.get("record") == "refund_recorded"
                       and e.get("order_ref") == order_ref
                       and e.get("status") == "accepted")
        if refunded + amt > paid_total:
            raise TemplateError(
                "INVALID_ARGUMENT",
                f"累计退款将超过已到账金额（已退 {refunded} + 本次 {amt} > {paid_total}）",
                detail={"refunded": _fmt(refunded), "amount": _fmt(amt),
                        "paid_total": _fmt(paid_total)})
        refund_ref = _ref("RF", f"{self._tenant}|{key}")
        self._append({"record": "refund_recorded", "ref": refund_ref,
                      "order_ref": order_ref, "idempotency_key": key,
                      "status": "accepted",
                      "payload": {"order_ref": order_ref, "amount": _fmt(amt),
                                  "currency": currency, "proof_ref": str(proof_ref),
                                  "requires_posting": False},
                      "requested_by": str(recorded_by),
                      "note": "退款已发生事实：钱由商家线下退回，平台只记事实、不落分录"})
        return {"refunded": True, "order_ref": order_ref, "refund_ref": refund_ref,
                "duplicate": False, "amount": _fmt(amt),
                "refunded_total": _fmt(refunded + amt),
                "requires_posting": False}

    def record_shipment(self, order_ref: str, *, carrier: str, tracking_no: str,
                        shipped_at: str | None = None,
                        idempotency_key: str | None = None,
                        recorded_by: str = "merchant") -> dict[str, Any]:
        """登记发货事实（change shop-v2）：仅已确认预付单可发；幂等；不触账本。

        只留「承运商 + 运单号 + 时间」这三件事——平台不调第三方物流、不出分录。
        事件用独立 ref（SHIP-…），不占订单号，`_latest(order_ref)` 照旧取订单事实。
        """
        order = self._latest(order_ref)
        payload = order.get("payload") or {}
        if order.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        if order.get("status") != "confirmed":
            raise TemplateError(
                "WORKFLOW_STATE",
                f"订单未确认，不可发货（当前 {order.get('status')}）：{order_ref}",
                detail={"order_ref": order_ref, "status": order.get("status")})
        carrier = str(carrier or "").strip()
        tracking_no = str(tracking_no or "").strip()
        if not carrier or not tracking_no:
            raise TemplateError("INVALID_ARGUMENT",
                                "发货须给承运商 carrier 与运单号 tracking_no",
                                detail={"missing": "carrier/tracking_no"})
        key = idempotency_key or f"{order_ref}|ship|{carrier}|{tracking_no}"
        for ev in self._events():
            if ev.get("record") == "shipment" and ev.get("idempotency_key") == key:
                p = ev.get("payload") or {}
                return {"shipped": True, "order_ref": order_ref,
                        "shipment_ref": ev.get("ref"), "duplicate": True,
                        "carrier": p.get("carrier"),
                        "tracking_no": p.get("tracking_no"),
                        "shipped_at": p.get("shipped_at")}
        ship_ref = _ref("SHIP", f"{self._tenant}|{key}")
        shipped = shipped_at or datetime.now(timezone.utc).isoformat()
        self._append({"record": "shipment", "ref": ship_ref, "order_ref": order_ref,
                      "idempotency_key": key, "status": "shipped",
                      "payload": {"order_ref": order_ref, "carrier": carrier,
                                  "tracking_no": tracking_no, "shipped_at": shipped,
                                  "requires_posting": False},
                      "requested_by": str(recorded_by),
                      "note": "发货事实：承运商 + 运单号；平台不调第三方物流、不出分录"})
        return {"shipped": True, "order_ref": order_ref, "shipment_ref": ship_ref,
                "duplicate": False, "carrier": carrier, "tracking_no": tracking_no,
                "shipped_at": shipped}

    def record_receipt(self, order_ref: str, *,
                       recorded_by: str = "buyer") -> dict[str, Any]:
        """买家确认收货（change storefront-buyer-completion）：仅已发货预付单；幂等。"""
        ev = self._latest(order_ref)
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        if ev.get("status") == "cancelled":
            raise TemplateError("WORKFLOW_STATE", f"订单已取消：{order_ref}")
        shipped = any(e.get("record") == "shipment" and e.get("order_ref") == order_ref
                      and e.get("status") == "shipped" for e in self._events())
        if not shipped:
            raise TemplateError("WORKFLOW_STATE", f"订单未发货，不能确认收货：{order_ref}")
        for e in self._events():
            if e.get("record") == "receipt" and e.get("order_ref") == order_ref                     and e.get("status") == "received":
                return {"received": True, "order_ref": order_ref,
                        "receipt_ref": e.get("ref"), "duplicate": True}
        ref = _ref("RC", f"{self._tenant}|{order_ref}|receipt")
        self._append({"record": "receipt", "ref": ref, "order_ref": order_ref,
                      "status": "received",
                      "payload": {"order_ref": order_ref, "requires_posting": False},
                      "requested_by": str(recorded_by),
                      "note": "买家确认收货（事实留痕）"})
        return {"received": True, "order_ref": order_ref, "receipt_ref": ref,
                "duplicate": False}

    def request_return(self, order_ref: str, reason: str, *,
                       requested_by: str = "buyer") -> dict[str, Any]:
        """买家退货申请（仅已到账；有 pending 则幂等）。"""
        ev = self._latest(order_ref)
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        if ev.get("status") == "cancelled":
            raise TemplateError("WORKFLOW_STATE", f"订单已取消：{order_ref}")
        paid = any(e.get("record") == "payment_received" and e.get("order_ref") == order_ref
                   and e.get("status") == "accepted" for e in self._events())
        if not paid:
            raise TemplateError("WORKFLOW_STATE", f"订单未到账，不能申请退货：{order_ref}")
        reason = str(reason or "").strip()[:200]
        if not reason:
            raise TemplateError("INVALID_ARGUMENT", "退货申请须填原因",
                                detail={"missing": "reason"})
        _evs = self._events()
        for _i, e in enumerate(_evs):
            if e.get("record") == "return_requested" and e.get("order_ref") == order_ref \
                    and e.get("status") == "pending":
                # 只有「尚未被裁决」的 pending 申请才算在途；被驳回/批准后买家可再申请。
                decided_after = any(
                    x.get("record") == "return_decision"
                    and x.get("order_ref") == order_ref for x in _evs[_i + 1:])
                if not decided_after:
                    return {"requested": True, "order_ref": order_ref,
                            "return_ref": e.get("ref"), "duplicate": True,
                            "reason": (e.get("payload") or {}).get("reason")}
        ref = _ref("RT", f"{self._tenant}|{order_ref}|return")
        self._append({"record": "return_requested", "ref": ref, "order_ref": order_ref,
                      "status": "pending",
                      "payload": {"order_ref": order_ref, "reason": reason},
                      "requested_by": str(requested_by),
                      "note": "买家退货申请（商家侧处理；退款另行登记事实）"})
        return {"requested": True, "order_ref": order_ref, "return_ref": ref,
                "duplicate": False, "reason": reason}

    def decide_return(self, order_ref: str, decision: str, reason: str = "",
                      *, decided_by: str = "merchant") -> dict[str, Any]:
        """商家处理退货申请（批准/驳回，幂等）。"""
        if decision not in ("approved", "rejected"):
            raise TemplateError("INVALID_ARGUMENT", f"退货决定须为 approved/rejected：{decision!r}")
        ev = self._latest(order_ref)
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        events = self._events()
        pending = [e for e in events if e.get("record") == "return_requested"
                   and e.get("order_ref") == order_ref and e.get("status") == "pending"]
        if not pending:
            raise TemplateError("WORKFLOW_STATE", f"无待处理退货申请：{order_ref}")
        # 幂等判据是「对**本笔** pending 申请已裁决」：按事件顺序只看 pending 申请
        # 之后出现的决定。上一笔申请（如被驳回后买家再申请）的决定不算重复。
        req_idx = max(i for i, e in enumerate(events)
                      if e.get("status") == "pending"
                      and e.get("record") == "return_requested"
                      and e.get("order_ref") == order_ref)
        for e in events[req_idx + 1:]:
            if e.get("record") == "return_decision" and e.get("order_ref") == order_ref:
                return {"decided": True, "order_ref": order_ref, "state": e.get("status"),
                        "decision_ref": e.get("ref"), "duplicate": True}
        ref = _ref("RD", f"{self._tenant}|{order_ref}|return-decision")
        self._append({"record": "return_decision", "ref": ref, "order_ref": order_ref,
                      "status": decision,
                      "payload": {"order_ref": order_ref, "reason": str(reason or "")[:200]},
                      "requested_by": str(decided_by),
                      "note": f"商家处理退货：{decision}"})
        return {"decided": True, "order_ref": order_ref, "state": decision,
                "decision_ref": ref, "duplicate": False}

    def cancel_prepaid_order(self, order_ref: str, reason: str, *,
                             requested_by: str = "storefront") -> dict[str, Any]:
        """取消**未付款的预付单**（零售/ACP）：不触核信用与资金。

        与 `cancel_order` 的差别只有一条：预付单没有信用占用，取消只留痕，不调
        `release_credit`（那条路会把 customer_id=None 交给内核）。已到账或已确认的
        单不可取消——退款不在这条链路里。
        """
        ev = self._latest(order_ref)
        payload = ev.get("payload") or {}
        if ev.get("record") != "order" or payload.get("settlement_mode") != "prepaid":
            raise TemplateError("NOT_FOUND", f"预付单不存在：{order_ref}")
        if ev.get("status") in ("cancelled",):
            return {"order_ref": order_ref, "status": "cancelled", "duplicate": True}
        if ev.get("status") != "pending":
            raise TemplateError("WORKFLOW_STATE",
                                f"订单不可取消（当前 {ev.get('status')}）：{order_ref}")
        if any(e.get("record") == "payment_received"
               and e.get("order_ref") == order_ref
               and e.get("status") == "accepted"
               for e in self._events()):
            raise TemplateError("WORKFLOW_STATE",
                                f"订单已到账，不可取消（退款不在本链路）：{order_ref}")
        self._append({"record": "order", "ref": order_ref,
                      "event": "cancelled", "status": "cancelled",
                      "payload": {"reason": reason,
                                  "settlement_mode": "prepaid"},
                      "requested_by": requested_by,
                      "note": "预付单取消：无信用占用可回冲，仅留痕"})
        return {"order_ref": order_ref, "status": "cancelled",
                "duplicate": False}

    def cancel_order(self, order_ref: str, reason: str, *,
                     requested_by: str = "agent") -> dict[str, Any]:
        """订单取消：信用释放（kernel release_credit 回冲）+ 取消留痕。"""
        po = self._latest(order_ref)
        if po.get("record") != "order" or po.get("status") not in ("pending", "confirmed"):
            raise TemplateError("WORKFLOW_STATE",
                                f"订单不可取消（当前 {po.get('status')}）：{order_ref}")
        res = po["payload"].get("credit_reservation") or {}
        release = self._kernel.release_credit(
            po["payload"]["customer_id"], res.get("stable_id"),
            released_by=requested_by, reason=f"order cancelled: {reason}")
        self._append({"record": "order", "ref": order_ref,
                      "event": "cancelled", "status": "cancelled",
                      "payload": {"reason": reason, "release": release},
                      "requested_by": requested_by,
                      "note": "订单取消：信用占用经内核 release_credit 回冲（账本记账）"})
        return {"order_ref": order_ref, "status": "cancelled",
                "credit_released": release}


# ---------------------------------------------------------------------------
# 售后编排（add-aftersale-lane）
# ---------------------------------------------------------------------------

#: 售后类型封闭集（契约 §6：退/换/补）。
AFTERSALE_KINDS = ("return", "exchange", "supplement")
#: 申请单状态集合。本期只产生 submitted；其余由处置面（运营侧）推进。
AFTERSALE_STATUSES = ("submitted", "accepted", "processing", "completed", "rejected")
#: 状态 → 给人看的一句话（详情里如实表达，不编造中间节点）。
_AFTERSALE_NOTES = {
    "submitted": "已受理，等待商家处置",
    "accepted": "商家已接单，等待处置",
    "processing": "处置中",
    "completed": "处置完成",
    "rejected": "已驳回（见驳回原因）",
}

#: 处置状态机（add-erp-aftersale-disposition）：终态不再迁移。
AFTERSALE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "submitted": ("accepted", "rejected"),
    "accepted": ("processing", "rejected"),
    "processing": ("completed", "rejected"),
}

#: 处置动作 → 目标状态。complete 需绑定已确认的库存单据（见 complete()）。
AFTERSALE_ACTIONS: dict[str, str] = {
    "accept": "accepted",
    "processing": "processing",
    "complete": "completed",
    "reject": "rejected",
}

#: 售后类型 → 处置完成所需的库存单据类型（退货入库 / 换货补发出库）。
_AFTERSALE_SETTLE_KIND = {"return": "receipt", "exchange": "issue",
                          "supplement": "issue"}


class AfterSalesOrchestrator:
    """售后申请受理与进度查询（客户侧）。

    边界（design D5）：申请是**流程记录**，不是入库事实。受理路径不写事件层——
    客户提出申请时货还没回来，此时落 `goods_returned` 等于凭空造一次入库。
    数量事实属于处置结果，随处置面（运营侧，尚未落地）一起定义。
    """

    def __init__(self, tenant_id: str, data_dir: str | Path,
                 master: MasterData, orders: "OrderOrchestrator | None" = None, *,
                 requested_by_default: str = "ue", kernel: Any = None,
                 inventory: Any = None):
        self._tenant = tenant_id
        self._master = master
        self._orders = orders
        #: 处置审计事实写事件层（requires_posting=false）；None 时如实跳过，不伪造。
        self._kernel = kernel
        #: 处置完成前核库存单据是否已过确认门；None 时完成态如实拒绝。
        self._inventory = inventory
        self._log = EventLog(Path(data_dir) / f"orchestration-{tenant_id}.jsonl")
        self._default_by = requested_by_default

    # ---- 事件档（与订单/采购共用一份）----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, record: dict[str, Any]) -> None:
        self._log.append({"schema": ORCH_SCHEMA, "tenant_id": self._tenant,
                          **record})

    # ---- 订单归属（越域与不存在同码，不泄露存在性）----

    def _own_order(self, order_ref: str, customer_id: str) -> dict[str, Any]:
        """自有订单合并态；他人订单与不存在的订单抛同一条 NOT_FOUND。"""
        if self._orders is None:
            raise TemplateError("UPSTREAM_UNAVAILABLE",
                                "售后编排未接到订单编排：无法核对订单归属")
        hits = [e for e in self._orders._events()
                if e.get("record") == "order" and e.get("ref") == order_ref]
        if not hits:
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        merged = dict(hits[0].get("payload") or {})
        if merged.get("customer_id") != customer_id:
            # 同一条错误、同一条文案：不区分「不存在」与「不是你的」。
            raise TemplateError("NOT_FOUND", f"订单不存在：{order_ref}")
        for ev in hits[1:]:
            if ev.get("event") in ("confirmed", "cancelled"):
                merged.update({k: v for k, v in (ev.get("payload") or {}).items()
                               if k in ("market_status", "cancelled_at")})
        merged["status"] = hits[-1].get("status")
        merged["event"] = hits[-1].get("event")
        return merged

    # ---- 申请号：可念、同租户内单调 ----

    def _next_ref(self) -> str:
        n = sum(1 for e in self._events() if e.get("record") == "aftersale") + 1
        prefix = "".join(ch for ch in self._tenant.upper() if ch.isalnum())[:8] or "TENANT"
        return f"AS-{prefix}-{n:06d}"

    # ---- 受理 ----

    def request_aftersale(self, customer_id: str, order_ref: str,
                          lines: list[dict[str, Any]], kind: str, *,
                          evidence: list[str] | None = None,
                          requested_by: str | None = None) -> dict[str, Any]:
        """受理售后申请：类型 → 订单归属 → 行与数量 → 落盘（design D3 的顺序）。

        数量上限按**订单行下单量**判（本期没有「已退多少」的回写口径），
        因此详情返回该行历史累计申请量，让重复申请可见而不是假装有合计上限。
        """
        kind_norm = str(kind or "").strip().lower()
        if kind_norm not in AFTERSALE_KINDS:
            raise TemplateError("INVALID_ARGUMENT",
                                f"售后类型须为 {'/'.join(AFTERSALE_KINDS)}，实为 {kind!r}")
        if not isinstance(lines, list) or not lines:
            raise TemplateError("INVALID_ARGUMENT", "售后申请须至少给一条订单行")

        order = self._own_order(str(order_ref or "").strip(), customer_id)
        order_lines: dict[str, Decimal] = {}
        for ln in order.get("lines") or []:
            code = str(ln.get("product") or ln.get("product_code") or "").strip()
            if code:
                order_lines[code] = _dec(ln.get("qty"), f"订单行 {code} 的下单量")

        norm: list[dict[str, Any]] = []
        for idx, ln in enumerate(lines, start=1):
            code = str(ln.get("product") or ln.get("product_code")
                       or ln.get("productCode") or "").strip()
            if not code:
                raise TemplateError("INVALID_ARGUMENT",
                                    f"第 {idx} 行缺商品编码（product/product_code）")
            if code not in order_lines:
                raise TemplateError("INVALID_ARGUMENT",
                                    f"第 {idx} 行商品 {code} 不在订单 {order_ref} 里")
            qty = _dec(ln.get("qty"), f"第 {idx} 行数量")
            if qty <= 0:
                raise TemplateError("INVALID_ARGUMENT", f"第 {idx} 行数量须 > 0")
            ordered = order_lines[code]
            if qty > ordered:
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"第 {idx} 行商品 {code} 申请 {_fmt(qty)} 超过下单量 {_fmt(ordered)}")
            norm.append({"product": code, "qty": _fmt(qty),
                         "unit": str(ln.get("unit") or "") or None})

        ref = self._next_ref()
        submitted_at = datetime.now(timezone.utc).isoformat()
        self._append({"record": "aftersale", "ref": ref,
                      "event": "requested", "status": "submitted",
                      "payload": {"order_ref": str(order_ref).strip(),
                                  "customer_id": str(customer_id),
                                  "kind": kind_norm, "lines": norm,
                                  "evidence": [str(x) for x in (evidence or [])],
                                  "submitted_at": submitted_at,
                                  "submitted_day": submitted_at[:10]},
                      "requested_by": requested_by or self._default_by,
                      "note": "售后申请受理（流程记录；不是入库事实）"})
        return {"requestId": ref, "orderId": str(order_ref).strip(),
                "kind": kind_norm, "lines": norm, "status": "submitted",
                "status_note": _AFTERSALE_NOTES["submitted"],
                "submitted_at": submitted_at,
                "next_action": "等待商家处置面推进（accepted→processing→completed）"}

    # ---- 处置面（add-erp-aftersale-disposition）----
    #
    # 申请是流程记录；处置是对同一条流程的**追加**记录。状态由记录折叠得出，
    # 不维护可变 status 列——否则会出现「状态列与记录不一致」的第二种真相。
    # 审计事实另写事件层（requires_posting=false），但不是状态真源。

    def _request_ev(self, ref: str) -> dict[str, Any]:
        hit = next((e for e in self._events()
                    if e.get("record") == "aftersale" and e.get("ref") == ref), None)
        if hit is None:
            raise TemplateError("NOT_FOUND", f"售后申请不存在：{ref}")
        return hit

    def _dispositions(self, ref: str) -> list[dict[str, Any]]:
        return [e for e in self._events()
                if e.get("record") == "aftersale_disposition"
                and e.get("ref") == ref]

    def owner_of(self, ref: str) -> str:
        """申请归属客户（运营侧越权核对用；不向客户侧泄露他人单号）。"""
        return str((self._request_ev(ref).get("payload") or {}).get("customer_id") or "")

    def _status_of(self, ref: str) -> str:
        self._request_ev(ref)
        rows = self._dispositions(ref)
        return str(rows[-1].get("status")) if rows else "submitted"

    def _dispose(self, ref: str, action: str, *, by: str,
                 reason: str | None = None,
                 inventory_ref: str | None = None) -> dict[str, Any]:
        target = AFTERSALE_ACTIONS[action]
        req = self._request_ev(ref)
        current = self._status_of(ref)
        existing = next((d for d in self._dispositions(ref)
                         if d.get("event") == action), None)
        if existing is not None:  # 同动作重放：幂等返回首次结果
            return {**self._view(req), "duplicate": True,
                    "disposition": self._disposition_view(existing)}
        if target not in AFTERSALE_TRANSITIONS.get(current, ()):
            raise TemplateError(
                "WORKFLOW_STATE",
                f"售后申请 {ref} 当前为 {current}，不能推进到 {target}；"
                f"允许的下一步：{'/'.join(AFTERSALE_TRANSITIONS.get(current, ())) or '无（终态）'}",
                detail={"ref": ref, "status": current, "action": action,
                        "allowed": list(AFTERSALE_TRANSITIONS.get(current, ()))})
        note = str(reason or "").strip() or None
        if action == "reject" and not note:
            raise TemplateError("INVALID_ARGUMENT",
                                "驳回必须给理由（reason）——这是后续追溯的唯一依据")
        if action == "complete":
            if not str(inventory_ref or "").strip():
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    "完成处置必须给出已确认的库存单据（inventory_ref）；"
                    "未确认的数量事实不能算完成")
            inventory_ref = str(inventory_ref).strip()
            self._assert_settled(req, inventory_ref)
        at = datetime.now(timezone.utc).isoformat()
        payload = {"action": action, "status": target, "by": str(by),
                   "at": at, "reason": note, "inventory_ref": inventory_ref}
        audit: dict[str, Any]
        if self._kernel is None:
            audit = {"skipped": "no_kernel"}
        else:
            out = self._kernel.ingest_event(
                "aftersale.disposition_recorded",
                f"aftersale:{ref}:{action}", at, payload, source_ref=ref)
            audit = {"event_id": out.get("id"), "status": out.get("status"),
                     "duplicate": bool(out.get("duplicate"))}
        self._append({"record": "aftersale_disposition", "ref": ref,
                      "event": action, "status": target, "payload": payload,
                      "disposed_by": str(by),
                      "note": note or _AFTERSALE_NOTES.get(target)})
        return {**self._view(req), "duplicate": False,
                "disposition": payload, "audit": audit}

    def _assert_settled(self, req: dict[str, Any], inventory_ref: str) -> None:
        if self._inventory is None:
            raise TemplateError("NOT_WIRED",
                                "售后处置未接到库存作业车道：无法核对入库/出库确认态")
        kind = _AFTERSALE_SETTLE_KIND[str((req.get("payload") or {}).get("kind"))]
        doc = self._inventory.document(inventory_ref)
        if str(doc.get("kind")) != kind:
            raise TemplateError(
                "INVALID_ARGUMENT",
                f"库存单据类型不符：{inventory_ref} 是 {doc.get('kind')}，"
                f"该售后类型需要 {kind}")
        if str(doc.get("status")) != "confirmed":
            raise TemplateError(
                "WORKFLOW_STATE",
                f"库存单据尚未确认（{inventory_ref} 当前 {doc.get('status')}）："
                "先过确认门，处置才能完成",
                detail={"inventory_ref": inventory_ref,
                        "status": doc.get("status"), "required": "confirmed"})

    def accept(self, ref: str, *, by: str = "ops",
               note: str | None = None) -> dict[str, Any]:
        return self._dispose(ref, "accept", by=by, reason=note)

    def start_processing(self, ref: str, *, by: str = "ops",
                         note: str | None = None) -> dict[str, Any]:
        return self._dispose(ref, "processing", by=by, reason=note)

    def complete(self, ref: str, inventory_ref: str, *, by: str = "ops",
                 note: str | None = None) -> dict[str, Any]:
        return self._dispose(ref, "complete", by=by, reason=note,
                             inventory_ref=inventory_ref)

    def reject(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        return self._dispose(ref, "reject", by=by, reason=reason)

    def _disposition_view(self, ev: dict[str, Any]) -> dict[str, Any]:
        payload = dict(ev.get("payload") or {})
        return {"action": ev.get("event"), "status": ev.get("status"),
                "at": payload.get("at"), "by": payload.get("by"),
                "reason": payload.get("reason"),
                "inventory_ref": payload.get("inventory_ref"),
                "note": _AFTERSALE_NOTES.get(str(ev.get("status")))}

    def dispositions(self, ref: str) -> dict[str, Any]:
        """运营侧读面：一条申请的全部处置记录（按追加顺序）。"""
        self._request_ev(ref)
        rows = [self._disposition_view(e) for e in self._dispositions(ref)]
        return {"ref": ref, "status": self._status_of(ref), "rows": rows}

    def aftersale_queue(self, *, status: str | None = None,
                        offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """运营侧队列：跨客户，按提交时刻倒序；状态读折叠后的当前值。"""
        rows: list[dict[str, Any]] = []
        for ev in self._events():
            if ev.get("record") != "aftersale":
                continue
            view = self._view(ev)
            if status and view["status"] != status:
                continue
            view["customerId"] = (ev.get("payload") or {}).get("customer_id")
            rows.append(view)
        rows.sort(key=lambda r: str(r.get("submitted_at") or ""), reverse=True)
        page = rows[offset: offset + limit]
        return {"rows": page, "total": len(rows), "offset": offset,
                "limit": limit, "returned": len(page)}

    # ---- 读面 ----

    def _view(self, ev: dict[str, Any]) -> dict[str, Any]:
        payload = dict(ev.get("payload") or {})
        ref = ev.get("ref")
        status = self._status_of(str(ref))
        lines = [dict(x) for x in payload.get("lines") or []]
        for ln in lines:
            ln["applied_total"] = _fmt(self._applied_total(
                payload.get("order_ref"), ln.get("product")))
        disp = self._dispositions(str(ref))
        last = (disp[-1].get("payload") or {}) if disp else {}
        return {"requestId": ref, "orderId": payload.get("order_ref"),
                "kind": payload.get("kind"), "lines": lines,
                "evidence": payload.get("evidence") or [],
                "status": status,
                "status_note": _AFTERSALE_NOTES.get(status, status),
                "submitted_at": payload.get("submitted_at"),
                "reject_reason": last.get("reason") if status == "rejected" else None,
                "settlement_ref": last.get("inventory_ref"),
                "disposed_by": last.get("by")}

    def _applied_total(self, order_ref: str | None, product: str | None) -> Decimal:
        """该订单-商品的历史累计申请量（含本次；不含已驳回）。"""
        total = Decimal(0)
        for ev in self._events():
            if ev.get("record") != "aftersale":
                continue
            payload = ev.get("payload") or {}
            if payload.get("order_ref") != order_ref:
                continue
            if ev.get("status") == "rejected":
                continue
            for ln in payload.get("lines") or []:
                if ln.get("product") == product:
                    total += _dec(ln.get("qty"), "申请量")
        return total

    def aftersale_requests(self, customer_id: str, *, status: str | None = None,
                           date_from: str | None = None, date_to: str | None = None,
                           offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """列表：只返回调用方自己的申请，按提交时刻倒序。"""
        rows: list[dict[str, Any]] = []
        for ev in self._events():
            if ev.get("record") != "aftersale":
                continue
            payload = ev.get("payload") or {}
            if payload.get("customer_id") != customer_id:
                continue
            view = self._view(ev)
            if status and view["status"] != status:
                continue
            day = str(payload.get("submitted_day") or "")
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
            rows.append(view)
        rows.sort(key=lambda r: str(r.get("submitted_at") or ""), reverse=True)
        page = rows[offset: offset + limit]
        return {"rows": page, "total": len(rows), "offset": offset,
                "limit": limit, "returned": len(page)}

    def aftersale_of(self, customer_id: str, ref: str) -> dict[str, Any]:
        """详情：他人单号与不存在单号同一条 NOT_FOUND。"""
        hit = next((e for e in self._events()
                    if e.get("record") == "aftersale" and e.get("ref") == ref), None)
        if hit is None or (hit.get("payload") or {}).get("customer_id") != customer_id:
            raise TemplateError("NOT_FOUND", f"售后申请不存在：{ref}")
        view = self._view(hit)
        view["timeline"] = [{"status": "submitted",
                             "at": (hit.get("payload") or {}).get("submitted_at"),
                             "note": _AFTERSALE_NOTES["submitted"]}]
        for ev in self._dispositions(ref):
            item = self._disposition_view(ev)
            view["timeline"].append(item)
        status = view["status"]
        if status == "rejected":
            view["next_action"] = f"已驳回：{view.get('reject_reason') or '见驳回原因'}"
        elif status == "completed":
            view["next_action"] = "处置完成"
        else:
            view["next_action"] = "等待商家处置面推进（accepted→processing→completed）"
        return view


# ---------------------------------------------------------------------------
# CRM 线索与拜访编排（add-crm-leads-visits）
# ---------------------------------------------------------------------------

#: 线索状态封闭集。本期只产生 `new`；推进（following/converted/dropped）没有端点，
#: 也就不假装能产生——状态字段先落库，将来加推进不需要迁移数据。
CRM_LEAD_STATUSES = ("new", "following", "converted", "dropped")


class CrmOrchestrator:
    """SE 业务员台的线索与拜访车道。

    边界（design D5）：线索/拜访是**编排流程记录**，不是事件层事实。事件层对
    `lead` 系名字有黑名单（无载体即拒），而「业务员记了一条线索」与「公司获取了
    一条可计量的销售线索事实」载体、归属、计量口径都不同——本类是前者。

    归属（design D3）：一条记录永远带 `owner_staff`。查询只返回本人的；拜访的
    客户主体必须在自己名下（`sales_rep` 对得上），线索主体必须是本人录入的。
    不满足时与「不存在」返回同一条 NOT_FOUND，不泄露存在性。
    """

    def __init__(self, tenant_id: str, data_dir: str | Path, master: MasterData):
        self._tenant = tenant_id
        self._master = master
        self._log = EventLog(Path(data_dir) / f"orchestration-{tenant_id}.jsonl")

    # ---- 事件档（与订单/采购/售后共用一份）----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, record: dict[str, Any]) -> None:
        self._log.append({"schema": ORCH_SCHEMA, "tenant_id": self._tenant,
                          **record})

    def _next_ref(self, record: str, prefix: str, staff: str) -> str:
        n = sum(1 for e in self._events()
                if e.get("record") == record
                and (e.get("payload") or {}).get("owner_staff") == staff) + 1
        tag = "".join(ch for ch in staff.upper() if ch.isalnum()) or "STAFF"
        return f"{prefix}-{tag}-{n:06d}"

    # ---- 归属校验 ----

    def _own_customer(self, staff: str, customer_id: str) -> dict[str, Any]:
        """名下客户；他人客户与不存在的客户抛同一条 NOT_FOUND（同文案）。"""
        snap = self._master.get_entity(str(customer_id or ""))
        if snap is None or snap.get("kind") != "customer" or \
                str((snap.get("payload") or {}).get("sales_rep") or "").strip() != staff:
            raise TemplateError("NOT_FOUND", f"客户不存在：{customer_id}")
        return snap

    def _own_lead(self, staff: str, lead_ref: str) -> dict[str, Any]:
        hit = next((e for e in self._events()
                    if e.get("record") == "lead" and e.get("ref") == lead_ref), None)
        if hit is None or \
                (hit.get("payload") or {}).get("owner_staff") != staff:
            raise TemplateError("NOT_FOUND", f"线索不存在：{lead_ref}")
        return hit

    # ---- 线索 ----

    def create_lead(self, staff: str, payload: dict[str, Any]) -> dict[str, Any]:
        """建线索：`name` 必填；状态只接受 `new`（推进没有车道，不假装有）。"""
        if not str(staff or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "缺业务员工号（线索必须归属到人）")
        name = str((payload or {}).get("name") or "").strip()
        if not name:
            raise TemplateError("INVALID_ARGUMENT", "线索名称必填（name）")
        status = str((payload or {}).get("status") or "new").strip() or "new"
        if status not in CRM_LEAD_STATUSES:
            raise TemplateError(
                "INVALID_ARGUMENT",
                f"线索状态须为 {'/'.join(CRM_LEAD_STATUSES)}，实为 {status!r}")
        if status != "new":
            # 只有建线索这一个动作；推进要改状态，而改状态需要一条有页面的车道。
            # 允许直接建一条 following 线索，等于让调用方跳过那次真实拜访。
            raise TemplateError(
                "INVALID_ARGUMENT",
                f"新建线索只能是 new（本期无线索状态推进车道）：{status}")

        ref = self._next_ref("lead", "LD", staff)
        created_at = datetime.now(timezone.utc).isoformat()
        rec = {"name": name, "owner_staff": str(staff),
               "created_at": created_at,
               "created_day": created_at[:10]}
        for key in ("phone", "company", "source", "note"):
            value = str((payload or {}).get(key) or "").strip()
            if value:
                rec[key] = value
        self._append({"record": "lead", "ref": ref, "event": "created",
                      "status": "new",
                      "payload": rec,
                      "requested_by": f"se:{staff}",
                      "note": "线索录入（流程记录；不写事件层）"})
        return {"leadId": ref, "status": "new", "name": name,
                "owner_staff": str(staff), "created_at": created_at}

    def leads_of(self, staff: str, *, status: str | None = None,
                 offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """本人线索池，按创建时刻倒序。"""
        rows: list[dict[str, Any]] = []
        for ev in self._events():
            if ev.get("record") != "lead":
                continue
            payload = ev.get("payload") or {}
            if payload.get("owner_staff") != staff:
                continue
            if status and ev.get("status") != status:
                continue
            rows.append({
                "leadId": ev.get("ref"), "status": ev.get("status"),
                "name": payload.get("name"),
                "phone": payload.get("phone"),
                "company": payload.get("company"),
                "source": payload.get("source"),
                "note": payload.get("note"),
                "created_at": payload.get("created_at"),
            })
        rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        page = rows[offset: offset + limit]
        return {"rows": page, "total": len(rows), "offset": offset,
                "limit": limit, "returned": len(page)}

    # ---- 拜访 ----

    def record_visit(self, staff: str, *, customer_id: str | None = None,
                     lead_ref: str | None = None, note: str = "",
                     location: str | None = None) -> dict[str, Any]:
        """拜访登记：纪要必填；客户/线索主体至少一个；定位只存调用方给的引用。

        定位（design D4）：设备侧采集要隐私声明过审，本类不采集、不推断、不补默认值。
        给了就原样存进 `location_ref`，没给就连这个键都不写——「没有位置」与
        「位置未知」在数据上必须可区分。
        """
        if not str(staff or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "缺业务员工号（拜访必须归属到人）")
        body = str(note or "").strip()
        if not body:
            raise TemplateError("INVALID_ARGUMENT",
                                "拜访纪要必填（这次见了谁、谈了什么）")
        cust = str(customer_id or "").strip()
        lead = str(lead_ref or "").strip()
        if not cust and not lead:
            raise TemplateError(
                "INVALID_ARGUMENT",
                "拜访须给出客户或线索（customerId / leadRef 至少一个）——"
                "没有对象的拜访无法归因")
        if cust:
            self._own_customer(staff, cust)   # 越域即 404
        if lead:
            self._own_lead(staff, lead)

        ref = self._next_ref("visit", "VS", staff)
        visited_at = datetime.now(timezone.utc).isoformat()
        payload: dict[str, Any] = {"owner_staff": str(staff), "note": body,
                                  "visited_at": visited_at,
                                  "visited_day": visited_at[:10]}
        if cust:
            payload["customer_id"] = cust
        if lead:
            payload["lead_ref"] = lead
        loc = str(location or "").strip()
        if loc:
            payload["location_ref"] = loc   # 原样存引用；不解析、不补默认
        self._append({"record": "visit", "ref": ref, "event": "created",
                      "status": "recorded", "payload": payload,
                      "requested_by": f"se:{staff}",
                      "note": "拜访登记（流程记录；定位仅存调用方引用）"})
        out = {"visitId": ref, "status": "recorded", "note": body,
               "visited_at": visited_at,
               "customerId": cust or None, "leadRef": lead or None}
        if loc:
            out["location"] = loc
        return out

    def visits_of(self, staff: str, *, date_from: str | None = None,
                  date_to: str | None = None, offset: int = 0,
                  limit: int = 50) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for ev in self._events():
            if ev.get("record") != "visit":
                continue
            payload = ev.get("payload") or {}
            if payload.get("owner_staff") != staff:
                continue
            day = str(payload.get("visited_day") or "")
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
            rows.append({
                "visitId": ev.get("ref"), "status": ev.get("status"),
                "note": payload.get("note"),
                "customerId": payload.get("customer_id"),
                "leadRef": payload.get("lead_ref"),
                "location": payload.get("location_ref"),
                "visited_at": payload.get("visited_at"),
            })
        rows.sort(key=lambda r: str(r.get("visited_at") or ""), reverse=True)
        page = rows[offset: offset + limit]
        return {"rows": page, "total": len(rows), "offset": offset,
                "limit": limit, "returned": len(page)}

    def today_visit_count(self, staff: str, day: str) -> int:
        """工作台「今日拜访」：与 visits_of 同一真源，不另算一遍。"""
        return sum(1 for ev in self._events()
                   if ev.get("record") == "visit"
                   and (ev.get("payload") or {}).get("owner_staff") == staff
                   and (ev.get("payload") or {}).get("visited_day") == day)


# ---- 开票申请车道（add-invoice-request-lane）--------------------------------
#
# 与售后/CRM 的车道不同，这条不走本地编排档：`invoice_requested` 是**已注册的
# 事件类型**（requires_posting=false，描述就是「只记事件，票据本体走客户渠道」），
# 而契约说的「进后台审核车道」正是内核的拟稿车道（submit_event → pending）加
# 确认门（decide_event，唯一改变事件状态的人工入口）。绕开它写 JSONL，等于
# 宣布一个已登记的类型没人用；用 ingest_event 直接接受，等于自动通过审核。

INVOICE_REQUEST_EVENT = "invoice_requested"
INVOICE_REQUEST_STATUSES = ("pending", "accepted", "rejected")
_TAX_ID_MAX = 32
_TAX_ID_MIN = 6
_TITLE_MAX = 200
_REF_MAX = 200


class InvoiceRequestLane:
    """UE 客户侧开票申请的受理与查询（design D1-D5）。

    状态不落本地（D2）：列表 = 内核投影 + 应用侧按客户过滤。任何本地状态副本
    都会与确认门分叉——「账本降投影」这条纪律对申请同样成立。
    """

    def __init__(self, tenant_id: str, client: KernelClient):
        self._tenant = tenant_id
        self._client = client

    # ---- 读投影 ----

    def _events_for(self, customer_ids: set[str], *, limit: int = 500
                    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """给定客户集合的申请事件（含已驳回）+ 内核给回的完整性声明。

        内核查询工具没有 payload 检索参数，只能在应用侧过滤——不为一个 WHERE
        去扩跨仓协议（design D2）。**一处过滤**：单客户与多客户共用这条路径，
        免得「客户列表」与「业务员待审列表」各写一套口径。
        """
        out = self._client.query_events(event_type=INVOICE_REQUEST_EVENT,
                                       lane="draft", limit=limit) or {}
        items = [e for e in (out.get("items") or [])
                 if str((e.get("payload") or {}).get("customer_id") or "") in customer_ids]
        return items, dict(out.get("completeness") or {})

    def _customer_events(self, customer_id: str, *, limit: int = 500
                         ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """单客户的申请事件（薄封装，见 `_events_for`）。"""
        return self._events_for({str(customer_id)}, limit=limit)

    @staticmethod
    def _seq_of(ref: str, customer_id: str) -> int:
        prefix = f"IR-{customer_id}-"
        if not str(ref or "").startswith(prefix):
            return 0
        tail = str(ref)[len(prefix):]
        return int(tail) if tail.isdigit() else 0

    def next_ref(self, customer_id: str) -> str:
        """申请号 IR-<客户>-000001：序号取该客户已有申请的最大值 +1。

        驳回的申请也占号——重用的号会让「上个月被驳回的那条」与「这个月这条」
        在电话里指向同一串字符（design D3）。
        """
        events, _ = self._customer_events(customer_id)
        biggest = max((self._seq_of(e.get("stable_id"), customer_id) for e in events),
                      default=0)
        return f"IR-{customer_id}-{biggest + 1:06d}"

    # ---- 校验（D4）----

    @staticmethod
    def _validate(customer_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """只做形态校验，不校验税号算法、不校验单据引用归属（design D4）。"""
        title = str(payload.get("title") or "").strip()
        if not title:
            raise TemplateError("INVALID_ARGUMENT", "发票抬头（title）必填")
        if len(title) > _TITLE_MAX:
            raise TemplateError("INVALID_ARGUMENT",
                                f"发票抬头超长（上限 {_TITLE_MAX} 字）")
        raw_tax = str(payload.get("taxId") or payload.get("tax_id") or "")
        tax = "".join(raw_tax.split()).upper()
        if not tax:
            raise TemplateError("INVALID_ARGUMENT", "税号（taxId）必填")
        if not (_TAX_ID_MIN <= len(tax) <= _TAX_ID_MAX):
            raise TemplateError("INVALID_ARGUMENT",
                                f"税号长度须在 {_TAX_ID_MIN}-{_TAX_ID_MAX} 之间")
        # 显式字符集：`str.isalnum()` 会把汉字也判成字母，用它等于没校验。
        # 短横线放行：部分辖区（如带分组前缀的 VAT 号）就是带 `-` 的形态。
        allowed = set("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-")
        if any(ch not in allowed for ch in tax):
            raise TemplateError("INVALID_ARGUMENT", "税号只能是数字、大写字母与短横线")
        order_id = str(payload.get("orderId") or payload.get("order_id") or "").strip()
        statement_id = str(payload.get("statementId")
                           or payload.get("statement_id") or "").strip()
        if not order_id and not statement_id:
            raise TemplateError(
                "INVALID_ARGUMENT",
                "开票申请须给出对账单或订单引用（statementId / orderId 至少一个）——"
                "没有单据的申请无法审核")
        if len(order_id) > _REF_MAX or len(statement_id) > _REF_MAX:
            raise TemplateError("INVALID_ARGUMENT", f"单据引用超长（上限 {_REF_MAX}）")
        return {"title": title, "tax": tax,
                "order_id": order_id, "statement_ref": statement_id}

    # ---- 受理 ----

    def submit_request(self, customer_id: str, payload: dict[str, Any]
                       ) -> dict[str, Any]:
        """受理开票申请：校验 → 编号 → 拟稿车道写入（pending）。

        **不采信调用方金额**：请求体里的 amount 一律丢弃，审核时按订单/对账单推定。
        单据金额是账务口径，不能由申请方填（design D4）。
        """
        cust = str(customer_id or "").strip()
        if not cust:
            raise TemplateError("INVALID_ARGUMENT", "缺客户身份（申请必须归属到客户）")
        clean = self._validate(cust, payload)

        delivery = str(payload.get("delivery") or "").strip()
        ref = self.next_ref(cust)
        body: dict[str, Any] = {
            "invoice_ref": ref,
            "customer_id": cust,
            "title": clean["title"],
            "tax_id": clean["tax"],
        }
        if clean["order_id"]:
            body["order_id"] = clean["order_id"]
        if clean["statement_ref"]:
            body["statement_ref"] = clean["statement_ref"]
        if delivery:
            body["delivery"] = delivery   # 没给就不写这个键，服务端不补默认

        out = self._client.submit_event(
            event_type=INVOICE_REQUEST_EVENT, stable_id=ref,
            occurred_at=datetime.now(timezone.utc).isoformat(),
            payload=body, source_ref=ref)
        return {
            "requestId": ref,
            "status": (out or {}).get("status") or "pending",
            "submitted_at": (out or {}).get("occurred_at"),
            "note": ("已受理，进后台审核车道；票据本体仍由客户既有开票渠道出具"
                     "（本服务不代开票、不生成票据文件）"),
        }

    # ---- 查询（D2）----

    def requests_for_customers(self, customer_ids: Any, *,
                               status: str | None = None,
                               date_from: str | None = None,
                               date_to: str | None = None) -> dict[str, Any]:
        """给定客户集合的申请列表：状态取内核投影，按提交时点倒序。

        **不分页**：统一壳（`envelope.paginate`）负责窗口、上限与续读标记。
        分两层各截一次，`total` 与 `rows_returned` 必然对不上。
        """
        want = str(status or "").strip()
        if want and want not in INVOICE_REQUEST_STATUSES:
            raise TemplateError("INVALID_ARGUMENT",
                                f"status 须为 {'/'.join(INVOICE_REQUEST_STATUSES)}")
        ids = {str(c) for c in (customer_ids or [])}
        if not ids:
            return {"rows": [], "total": 0}
        events, completeness = self._events_for(ids)
        rows: list[dict[str, Any]] = []
        for ev in events:
            pay = ev.get("payload") or {}
            day = str(ev.get("occurred_at") or "")[:10]
            if want and ev.get("status") != want:
                continue
            if date_from and day < str(date_from)[:10]:
                continue
            if date_to and day > str(date_to)[:10]:
                continue
            rows.append({
                "requestId": ev.get("stable_id"),
                "customerId": pay.get("customer_id"),
                "status": ev.get("status"),
                "title": pay.get("title"),
                "taxId": pay.get("tax_id"),
                "orderId": pay.get("order_id"),
                "statementId": pay.get("statement_ref"),
                "delivery": pay.get("delivery"),
                "submitted_at": ev.get("occurred_at"),
                "decided_at": ev.get("decided_at"),
            })
        rows.sort(key=lambda r: str(r.get("submitted_at") or ""), reverse=True)
        out: dict[str, Any] = {"rows": rows, "total": len(rows)}
        if completeness.get("truncated"):
            # 截断就说不完整：不允许让「没拉全」看起来像「就这么几条」。
            out["completeness"] = completeness
            out["note"] = (f"内核只回传了前 {completeness.get('returned')} 条"
                           f"（声明 {completeness.get('declared_total')} 条），"
                           "列表可能不全；请带状态或期间收窄后再查")
        return out

    def requests_of(self, customer_id: str, *, status: str | None = None,
                    date_from: str | None = None, date_to: str | None = None
                    ) -> dict[str, Any]:
        """单客户的申请列表（薄封装；与业务员待审列表同一真源）。"""
        return self.requests_for_customers(
            [customer_id], status=status, date_from=date_from, date_to=date_to)
