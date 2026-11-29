"""采购三方匹配（change: deepen-restaurant-chain-template，erp-procurement）。

只读：对齐采购单、收货、发票三侧，产出逐行差异。**不写任何单据、不触发付款**。

差异类型（封闭集）：
  quantity        数量不符（超收 / 发票多于收货 / 收货多于下单）
  price           单价不符（采购单有登记价时才比）
  tax             税额不符（采购单登记了预计税额时才比）
  missing_invoice 已收货但无发票
  unexpected_line 发票行不在采购单里
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def _dec(value: Any, what: str) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{what} 不是合法数字：{value!r}") from exc


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _by_code(lines: list[dict[str, Any]], *, what: str) -> dict[str, dict[str, Decimal]]:
    out: dict[str, dict[str, Decimal]] = {}
    for raw in lines or []:
        code = str(raw.get("product_code") or raw.get("product")
                   or raw.get("sku") or "").strip()
        if not code:
            raise ValueError(f"{what} 行缺商品编码")
        bucket = out.setdefault(code, {"qty": Decimal(0), "price": Decimal(0),
                                       "tax": Decimal(0), "price_seen": Decimal(0)})
        qty = _dec(raw.get("qty", raw.get("quantity")), f"{what} {code} 数量")
        bucket["qty"] += qty
        price = _dec(raw.get("unit_price", raw.get("price")), f"{what} {code} 单价")
        if price:
            bucket["price"] = price
            bucket["price_seen"] = Decimal(1)
        tax = _dec(raw.get("tax_amount", raw.get("tax")), f"{what} {code} 税额")
        bucket["tax"] += tax
    return out


def three_way_match(po_lines: list[dict[str, Any]],
                    received_lines: list[dict[str, Any]],
                    invoice_lines: list[dict[str, Any]]) -> dict[str, Any]:
    """返回 {"lines": [...], "diffs": [...], "summary": {...}}，只读。"""
    po = _by_code(po_lines, what="采购单")
    received = _by_code(received_lines, what="收货")
    invoice = _by_code(invoice_lines, what="发票")

    lines: list[dict[str, Any]] = []
    diffs: list[dict[str, Any]] = []
    for code in sorted(set(po) | set(invoice)):
        p = po.get(code, {"qty": Decimal(0), "price": Decimal(0), "tax": Decimal(0),
                          "price_seen": Decimal(0)})
        r = received.get(code, {"qty": Decimal(0)})
        i = invoice.get(code, {"qty": Decimal(0), "price": Decimal(0), "tax": Decimal(0)})
        row = {"product_code": code, "in_po": code in po,
               "ordered": _fmt(p["qty"]), "received": _fmt(r["qty"]),
               "invoiced": _fmt(i["qty"]),
               "po_price": _fmt(p["price"]) if p["price_seen"] else None,
               "invoice_price": _fmt(i["price"]) if i["price"] else None,
               "invoice_tax": _fmt(i["tax"]) if i["tax"] else None}
        lines.append(row)

        if code not in po:
            diffs.append({"kind": "unexpected_line", "product_code": code,
                          "detail": "发票行不在采购单里"})
            continue
        if r["qty"] > p["qty"]:
            diffs.append({"kind": "quantity", "product_code": code,
                          "detail": f"超收：下单 {row['ordered']}，收货 {row['received']}"})
        if i["qty"] > r["qty"]:
            diffs.append({"kind": "quantity", "product_code": code,
                          "detail": f"发票多于收货：收货 {row['received']}，"
                                    f"发票 {row['invoiced']}"})
        if r["qty"] > 0 and i["qty"] == 0:
            diffs.append({"kind": "missing_invoice", "product_code": code,
                          "detail": f"已收货 {row['received']}，无发票"})
        if p["price_seen"] and i["price"] and p["price"] != i["price"]:
            diffs.append({"kind": "price", "product_code": code,
                          "detail": f"单价不符：采购 {row['po_price']}，"
                                    f"发票 {row['invoice_price']}"})
        if p["tax"] and i["tax"] and p["tax"] != i["tax"]:
            diffs.append({"kind": "tax", "product_code": code,
                          "detail": f"税额不符：预计 {_fmt(p['tax'])}，"
                                    f"发票 {row['invoice_tax']}"})

    return {
        "lines": lines,
        "diffs": diffs,
        "summary": {
            "line_count": len(lines),
            "diff_count": len(diffs),
            "quantity_diffs": sum(1 for d in diffs if d["kind"] == "quantity"),
            "price_diffs": sum(1 for d in diffs if d["kind"] == "price"),
            "tax_diffs": sum(1 for d in diffs if d["kind"] == "tax"),
            "missing_invoice": sum(1 for d in diffs if d["kind"] == "missing_invoice"),
            "unexpected_lines": sum(1 for d in diffs if d["kind"] == "unexpected_line"),
            "price_unavailable": sum(1 for row in lines
                                     if row["in_po"] and row["po_price"] is None
                                     and row["invoiced"] != "0"),
        },
        "caliber_note": ("只读匹配：采购单/收货/发票三侧逐行对齐；"
                         "采购单未登记单价时不猜价差，计入 price_unavailable"),
    }
