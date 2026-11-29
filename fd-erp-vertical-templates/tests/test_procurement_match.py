"""采购三方匹配（erp-procurement）：只读、逐行差异。"""
from __future__ import annotations

from fd_erp_vertical_templates.procurement_match import three_way_match

PO = [{"product_code": "P1", "qty": "10", "unit_price": "5", "tax_amount": "6.5"}]
RECV = [{"product_code": "P1", "qty": "10"}]
INV = [{"product_code": "P1", "qty": "10", "unit_price": "5", "tax_amount": "6.5"}]


def test_clean_match_has_no_diffs():
    out = three_way_match(PO, RECV, INV)
    assert out["diffs"] == []
    assert out["summary"]["diff_count"] == 0
    assert out["summary"]["line_count"] == 1


def test_over_receipt_and_price_tax_diffs():
    out = three_way_match(PO, [{"product_code": "P1", "qty": "12"}],
                          [{"product_code": "P1", "qty": "12",
                            "unit_price": "6", "tax_amount": "9"}])
    kinds = {d["kind"] for d in out["diffs"]}
    assert kinds == {"quantity", "price", "tax"}


def test_invoice_more_than_received_and_missing_invoice():
    out = three_way_match(PO, [{"product_code": "P1", "qty": "4"}],
                          [{"product_code": "P1", "qty": "6"}])
    assert any(d["kind"] == "quantity" and "发票多于收货" in d["detail"]
               for d in out["diffs"])
    out2 = three_way_match(PO, RECV, [])
    assert any(d["kind"] == "missing_invoice" for d in out2["diffs"])


def test_unexpected_line_and_price_unavailable():
    out = three_way_match([{"product_code": "P1", "qty": "1"}],
                          [{"product_code": "P1", "qty": "1"}],
                          [{"product_code": "P1", "qty": "1", "unit_price": "9"},
                           {"product_code": "P2", "qty": "1", "unit_price": "3"}])
    assert any(d["kind"] == "unexpected_line" and d["product_code"] == "P2"
               for d in out["diffs"])
    assert out["summary"]["price_unavailable"] == 1
    assert not any(d["kind"] == "price" for d in out["diffs"])
