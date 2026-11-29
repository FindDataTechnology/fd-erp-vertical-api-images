"""售后处置车道测试（change: add-erp-aftersale-disposition 2.x-3.x）。

判据：
  1. 状态机封闭：只能 submitted→accepted→processing→completed|rejected；
  2. 处置动作按「申请单号 + 动作」幂等，重复提交不新增记录与审计事实；
  3. 完成态必须绑定**已确认**的库存单据，类型还要对（退=入库、换/补=出库）；
  4. 受理/接单/审核零库存、零分录；处置审计走 ingest（requires_posting=false）；
  5. 客户侧详情只出现真实节点，驳回原因可见；跨客户详情仍 404。
"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.masterdata import MasterData
from fd_erp_vertical_templates.orchestration import (AfterSalesOrchestrator,
                                                     OrderOrchestrator)
from fd_erp_vertical_templates.pricing import PricingRuleBook

DAY = "2026-11-07"


class RecordingKernel:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self._n = 0

    def query_credit(self, customer_id):
        return {"limit": "1000", "ar_balance": "0",
                "reserved": "0", "available": "1000"}

    def reserve_credit(self, customer_id, stable_id, amount, currency, **kw):
        return {"stable_id": stable_id, "status": "reserved"}

    def release_credit(self, *a, **kw):
        return {"status": "released"}

    def ingest_event(self, event_type, stable_id, occurred_at, payload,
                     source_ref=None, provenance=None):
        self.calls.append(("ingest_event", {
            "event_type": event_type, "stable_id": stable_id,
            "payload": dict(payload)}))
        self._n += 1
        return {"id": self._n, "status": "accepted", "duplicate": False}

    def submit_event(self, *a, **kw):
        self.calls.append(("submit_event", {}))
        return {"id": 1, "status": "pending"}

    def project_event(self, *a, **kw):
        self.calls.append(("project_event", {}))
        return {"ok": True}

    def post_event(self, *a, **kw):
        self.calls.append(("post_event", {}))
        return {"ok": True}


class FakeInventory:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    def document(self, ref):
        hit = self.docs.get(ref)
        if hit is None:
            raise TemplateError("NOT_FOUND", f"库存作业单据不存在：{ref}")
        return dict(hit)


@pytest.fixture()
def env(tmp_path):
    data = tmp_path / "data"
    m = MasterData("tpl-supply", data)
    cid = m.confirm_request(m.create_entity(
        "customer", {"code": "C001", "name": "客户甲"})["request_id"],
        decided_by="owner")["entity_id"]
    other = m.confirm_request(m.create_entity(
        "customer", {"code": "C002", "name": "客户乙"})["request_id"],
        decided_by="owner")["entity_id"]
    sid = m.confirm_request(m.create_entity(
        "supplier", {"code": "S001", "name": "供应商",
                     "direct_ship": False})["request_id"],
        decided_by="owner")["entity_id"]
    m.confirm_request(m.create_entity("product", {
        "code": "P001", "name": "商品", "base_price": "100.00",
        "units": [{"unit": "件", "kind": "base", "rate": 1}],
        "supplier_id": sid})["request_id"], decided_by="owner")
    kernel = RecordingKernel()
    orders = OrderOrchestrator("tpl-supply", data, kernel, m,
                               PricingRuleBook("tpl-supply", data, master=m))
    order = orders.accept_order(cid, [{"product_code": "P001", "qty": 8,
                                       "unit": "件"}], DAY, requested_by="ue")
    orders.confirm_order(order["request_id"], decided_by="owner")
    inv = FakeInventory()
    aftersales = AfterSalesOrchestrator("tpl-supply", data, m, orders,
                                        kernel=kernel, inventory=inv)
    req = aftersales.request_aftersale(cid, order["order_ref"],
                                       [{"product": "P001", "qty": 2}], "return")
    kernel.calls.clear()
    return {"a": aftersales, "kernel": kernel, "inv": inv,
            "customer": cid, "other": other, "ref": req["requestId"]}


def test_happy_path_and_audit(env):
    a, ref = env["a"], env["ref"]
    out = a.accept(ref, by="se:s1")
    assert out["status"] == "accepted"
    a.start_processing(ref, by="se:s1")
    env["inv"].docs["IR-1"] = {"ref": "IR-1", "kind": "receipt",
                               "status": "confirmed"}
    done = a.complete(ref, "IR-1", by="se:s1")
    assert done["status"] == "completed"
    assert done["settlement_ref"] == "IR-1"
    detail = a.aftersale_of(env["customer"], ref)
    assert [x["status"] for x in detail["timeline"]] == [
        "submitted", "accepted", "processing", "completed"]
    ingests = [c for c in env["kernel"].calls if c[0] == "ingest_event"]
    assert len(ingests) == 3
    assert all(c[1]["event_type"] == "aftersale.disposition_recorded"
               for c in ingests)
    assert ingests[-1][1]["payload"]["inventory_ref"] == "IR-1"


def test_transition_order_is_enforced(env):
    a, ref = env["a"], env["ref"]
    with pytest.raises(TemplateError) as ei:
        a.start_processing(ref)  # 未接单不能处置
    assert ei.value.code == "WORKFLOW_STATE"
    a.accept(ref)
    with pytest.raises(TemplateError) as ei:
        a.complete(ref, "IR-1")  # 未进入处置中不能完成
    assert ei.value.code == "WORKFLOW_STATE"
    a.start_processing(ref)
    env["inv"].docs["IR-1"] = {"ref": "IR-1", "kind": "receipt",
                               "status": "confirmed"}
    a.complete(ref, "IR-1")
    with pytest.raises(TemplateError) as ei:
        a.reject(ref, "已完成后不能再驳回")
    assert ei.value.code == "WORKFLOW_STATE"


def test_terminal_states_do_not_move(env):
    a, ref = env["a"], env["ref"]
    a.reject(ref, "凭证不足")
    with pytest.raises(TemplateError) as ei:
        a.accept(ref)
    assert ei.value.code == "WORKFLOW_STATE"
    assert a.aftersale_of(env["customer"], ref)["status"] == "rejected"


def test_reject_requires_reason(env):
    with pytest.raises(TemplateError) as ei:
        env["a"].reject(env["ref"], "   ")
    assert ei.value.code == "INVALID_ARGUMENT"


def test_disposition_is_idempotent(env):
    a, ref = env["a"], env["ref"]
    first = a.accept(ref, by="se:s1")
    second = a.accept(ref, by="se:s1")
    assert second["duplicate"] is True
    assert second["status"] == first["status"]
    assert len(a.dispositions(ref)["rows"]) == 1
    assert len([c for c in env["kernel"].calls if c[0] == "ingest_event"]) == 1


def test_complete_requires_confirmed_matching_inventory(env):
    a, ref, inv = env["a"], env["ref"], env["inv"]
    a.accept(ref)
    a.start_processing(ref)
    with pytest.raises(TemplateError) as ei:
        a.complete(ref, "")
    assert ei.value.code == "INVALID_ARGUMENT"
    inv.docs["IR-1"] = {"ref": "IR-1", "kind": "receipt", "status": "pending"}
    with pytest.raises(TemplateError) as ei:
        a.complete(ref, "IR-1")
    assert ei.value.code == "WORKFLOW_STATE"
    assert "确认" in ei.value.message
    inv.docs["IO-1"] = {"ref": "IO-1", "kind": "issue", "status": "confirmed"}
    with pytest.raises(TemplateError) as ei:
        a.complete(ref, "IO-1")  # 退货必须是入库单
    assert ei.value.code == "INVALID_ARGUMENT"
    assert a.aftersale_of(env["customer"], ref)["status"] == "processing"


def test_request_and_accept_have_zero_inventory_side_effects(env):
    a, ref = env["a"], env["ref"]
    a.accept(ref)
    names = [c[0] for c in env["kernel"].calls]
    assert "submit_event" not in names
    assert "project_event" not in names
    assert "post_event" not in names
    assert names == ["ingest_event"]  # 只有审计事实


def test_customer_detail_only_shows_real_nodes(env):
    a, ref = env["a"], env["ref"]
    a.accept(ref, by="se:s1")
    detail = a.aftersale_of(env["customer"], ref)
    assert [x["status"] for x in detail["timeline"]] == ["submitted", "accepted"]
    assert detail["status"] == "accepted"


def test_queue_and_owner(env):
    a, ref = env["a"], env["ref"]
    assert a.owner_of(ref) == env["customer"]
    assert a.aftersale_queue()["total"] == 1
    a.accept(ref)
    assert a.aftersale_queue(status="accepted")["total"] == 1
    assert a.aftersale_queue(status="submitted")["total"] == 0


def test_cross_customer_detail_still_404(env):
    with pytest.raises(TemplateError) as ei:
        env["a"].aftersale_of(env["other"], env["ref"])
    assert ei.value.code == "NOT_FOUND"
