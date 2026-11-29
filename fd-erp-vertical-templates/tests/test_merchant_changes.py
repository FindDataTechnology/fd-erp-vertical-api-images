"""商家变更暂存（change merchant-write-lane）：stage 不动线上，apply 才走确认车道。"""
from __future__ import annotations

from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.merchant_changes import ChangeStore


class FakePricing:
    def __init__(self, existing=None):
        self.rules = []
        self.existing = existing
        self.superseded = []

    def find_confirmed(self, layer, scope):
        return self.existing

    def supersede(self, rule_id, **kw):
        self.superseded.append(rule_id)
        return {"rule_id": rule_id, "status": "superseded"}

    def add_rule(self, rule):
        self.rules.append(rule)
        return {"request_id": "r1", "rule_id": "rule-1"}

    def confirm_rule(self, request_id, *, decided_by="owner"):
        return {"request_id": request_id, "decision": "confirmed"}


class FakeMaster:
    def find_by_code(self, kind, code):
        return {"entity_id": "e1"} if code == "SKU-1" else None

    def set_lifecycle(self, entity_id, state, **kw):
        return {"request_id": "l1", "state": state}

    def confirm_request(self, request_id):
        return {"request_id": request_id}


def test_stage_does_not_touch_live(tmp_path):
    store = ChangeStore("t", tmp_path)
    pricing, master = FakePricing(), FakeMaster()
    ch = store.stage("price", [{"product_code": "SKU-1", "price": "150",
                                "channel": "retail"}])
    assert ch["status"] == "staged" and not pricing.rules
    assert store.list(status="staged")[0]["id"] == ch["id"]


def test_apply_price_and_listing(tmp_path):
    store = ChangeStore("t", tmp_path)
    pricing, master = FakePricing(), FakeMaster()
    p = store.stage("price", [{"product_code": "SKU-1", "price": "150",
                               "channel": "retail"}])
    applied = store.apply(p["id"], master=master, pricing=pricing)
    assert applied["status"] == "applied" and pricing.rules[0]["price"] == "150"

    l = store.stage("listing", [{"product_code": "SKU-1", "state": "stop_selling"}])
    out = store.apply(l["id"], master=master, pricing=pricing)
    assert out["result"][0]["state"] == "stop_selling"

    with pytest_raises():
        store.apply(p["id"], master=master, pricing=pricing)


def test_price_replaces_existing_rule(tmp_path):
    store = ChangeStore("t", tmp_path)
    pricing = FakePricing(existing={"rule_id": "old-rule"})
    p = store.stage("price", [{"product_code": "SKU-1", "price": "150",
                               "channel": "retail"}])
    store.apply(p["id"], master=FakeMaster(), pricing=pricing)
    assert pricing.superseded == ["old-rule"]
    assert pricing.rules[0]["price"] == "150"


def test_invalid_payloads_rejected(tmp_path):
    store = ChangeStore("t", tmp_path)
    for kind, items in (("inventory", []),
                        ("price", [{"product_code": "SKU-1", "price": "0"}]),
                        ("listing", [{"product_code": "SKU-1", "state": "draft"}])):
        try:
            store.stage(kind, items)
        except TemplateError:
            continue
        raise AssertionError(f"应当拒绝：{kind}/{items}")


def pytest_raises():
    import contextlib

    @contextlib.contextmanager
    def cm():
        try:
            yield
        except TemplateError:
            return
        raise AssertionError("应当抛 TemplateError")
    return cm()
