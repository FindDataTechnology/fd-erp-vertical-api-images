"""改行带走库存预占 + 真实下单时刻（change fix-storefront-transaction-consistency §1/§4，契约层）。

§1 判据：`amend_prepaid_order(stock_reservation=...)` 落进订单 payload，取消时
`_release_order_stock` 才按新量回补。旧实现 amend 不写 stock_reservation，
payload 仍是原行预占（改大后回补不足、改小后回补过多）。

§4 判据：下单事实带 `ordered_at`（含时刻），不再只有日期 `day`。

编排层契约测试（不碰 HTTP/库存账本本身）。
"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.masterdata import MasterData
from fd_erp_vertical_templates.orchestration import OrderOrchestrator
from fd_erp_vertical_templates.pricing import PricingRuleBook
from tests.test_supply_orchestration import FakeCreditKernel, _retail_for

DAY = "2026-12-03"
CHANNEL = "retail-online"
SHIP = {"name": "张三", "phone": "13800000000", "address": "示例地址"}


@pytest.fixture()
def retail_board(tmp_path):
    m = MasterData("tpl-supply", tmp_path / "data")
    sid = m.confirm_request(
        m.create_entity("supplier", {"code": "S001", "name": "供应商乙",
                                     "direct_ship": False})["request_id"],
        decided_by="owner")["entity_id"]
    for code in ("P001", "P002"):
        m.confirm_request(
            m.create_entity("product", {"code": code, "name": f"商品{code}",
                                        "units": [{"unit": "件", "kind": "base", "rate": 1}],
                                        "base_price": "100.00",
                                        "supplier_id": sid})["request_id"],
            decided_by="owner")
    book = PricingRuleBook("tpl-supply", tmp_path / "data", master=m)
    for code, price in (("P001", "120.00"), ("P002", "88.00")):
        book.confirm_rule(book.add_rule(_retail_for(code, price))["request_id"])
    kernel = FakeCreditKernel(available="0", reserved="0", ar="0", limit="0")
    return OrderOrchestrator("tpl-supply", tmp_path / "data", kernel, m, book)


def test_amend_carries_new_stock_reservation(retail_board):
    board = retail_board
    out = board.accept_prepaid_order(
        [{"product_code": "P001", "qty": 3}], DAY, channel=CHANNEL, ship_to=SHIP,
        stock_reservation={"P001": 3})
    ref = out["order_ref"]
    assert board._latest(ref)["payload"]["stock_reservation"] == {"P001": 3}

    board.amend_prepaid_order(
        ref, [{"product_code": "P002", "qty": 1}], DAY, channel=CHANNEL,
        stock_reservation={"P002": 1})
    latest = board._latest(ref)
    assert latest["event"] == "amended"
    assert latest["payload"]["stock_reservation"] == {"P002": 1}, latest["payload"]
    assert latest["payload"]["stock_status"] == "verified"


def test_amend_without_reservation_leaves_payload_field_absent(retail_board):
    """不传时不动 stock_reservation 键：老调用方行为不变。"""
    board = retail_board
    out = board.accept_prepaid_order(
        [{"product_code": "P001", "qty": 1}], DAY, channel=CHANNEL, ship_to=SHIP)
    ref = out["order_ref"]
    board.amend_prepaid_order(ref, [{"product_code": "P002", "qty": 1}],
                              DAY, channel=CHANNEL)
    assert board._latest(ref)["payload"].get("stock_reservation") in (None, {})


def test_prepaid_order_records_real_ordered_at(retail_board):
    """§4：下单事实带 ordered_at（含时刻），不再只有 day。"""
    board = retail_board
    out = board.accept_prepaid_order(
        [{"product_code": "P001", "qty": 1}], DAY, channel=CHANNEL, ship_to=SHIP)
    payload = board._latest(out["order_ref"])["payload"]
    oa = payload.get("ordered_at") or ""
    assert "T" in oa, f"ordered_at 应含时刻：{oa!r}"
    assert payload["day"] == DAY
