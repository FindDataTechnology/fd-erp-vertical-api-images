"""农业溯源台账 P0（change: add-agriculture-traceability-vertical）。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.agriculture import AgricultureBook, TRACE_WHITELIST
from fd_erp_vertical_templates.errors import TemplateError


@pytest.fixture()
def book(tmp_path):
    return AgricultureBook("tpl-agri", tmp_path / "data")


def _base(book):
    return book.create_master("base", {"name": "示范农场", "manager": "张三",
                                       "contact": "13800000000"})["ref"]


def _plot(book, base):
    return book.create_master("plot", {"base": base, "code": "A1"})["ref"]


def _crop(book):
    return book.create_master("crop", {"name": "苦瓜", "category": "瓜果"})["ref"]


def _pesticide(book):
    return book.create_master("input", {
        "name": "甲氨基阿维菌素", "kind": "pesticide",
        "registration_no": "PD20200001", "interval_days": "7"})["ref"]


def test_pesticide_requires_registration_and_interval(book):
    with pytest.raises(TemplateError) as ei:
        book.create_master("input", {"name": "某农药", "kind": "pesticide"})
    assert "登记" in ei.value.message or "间隔期" in ei.value.message


def test_master_revision_and_void(book):
    base = _base(book)
    book.revise_master(base, {"manager": "李四"})
    assert book.masters("base")[0]["payload"]["manager"] == "李四"
    book.void_master(base, "录错")
    assert book.masters("base") == []
    assert book.masters("base", include_voided=True)[0]["voided"] is True


def test_safety_interval_blocks_early_harvest(book):
    base = _base(book)
    plot = _plot(book, base)
    crop = _crop(book)
    pest = _pesticide(book)
    book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                  "crop": crop, "qty": "10", "person": "张三"})
    book.record_operation("spray", {"date": "2026-11-10", "plot": plot,
                                    "input": pest, "dilution": "1:1000",
                                    "person": "张三"})
    with pytest.raises(TemplateError) as ei:
        book.record_operation("harvest", {"date": "2026-11-13", "plot": plot,
                                          "crop": crop, "qty": "5", "person": "张三"})
    assert "安全间隔期" in ei.value.message
    ok = book.record_operation("harvest", {"date": "2026-11-17", "plot": plot,
                                           "crop": crop, "qty": "5", "person": "张三"})
    assert ok["payload"]["date"] == "2026-11-17"


def test_batch_links_period_and_batch_scoped_ops(book):
    base = _base(book); plot = _plot(book, base); crop = _crop(book)
    book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                  "crop": crop, "qty": "10", "person": "张三"})
    batch = book.create_batch(plot, crop, "2026-11-01", "2026-11-30")
    book.record_operation("process", {"date": "2026-11-20", "batch": batch["ref"],
                                      "fresh_qty": "5", "dry_qty": "1",
                                      "method": "烘干", "person": "张三"})
    view = book.batch(batch["ref"])
    kinds = [op["kind"] for op in view["operations"]]
    assert "sow" in kinds and "process" in kinds


def test_trace_whitelist_and_void_token(book):
    base = _base(book); plot = _plot(book, base); crop = _crop(book)
    book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                  "crop": crop, "qty": "10", "person": "张三"})
    batch = book.create_batch(plot, crop, "2026-11-01", "2026-11-30")
    token = book.token_of(batch["ref"])
    assert len(token) >= 24
    trace = book.trace_by_token(token)
    assert set(trace) == set(TRACE_WHITELIST)
    assert trace["batch"] == batch["payload"]["code"]
    assert trace["origin"] == "示范农场"
    book.void_batch(batch["ref"], "测试作废")
    assert book.trace_by_token(token) is None
    assert book.trace_by_token("guess") is None


def test_later_spray_does_not_retroactively_block_earlier_harvest(book):
    """补录乱序：采收之后才打的药，不能把更早的采收判成违规。"""
    base = _base(book); plot = _plot(book, base); crop = _crop(book)
    pest = _pesticide(book)
    book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                  "crop": crop, "qty": "10", "person": "张三"})
    book.record_operation("spray", {"date": "2026-11-20", "plot": plot,
                                    "input": pest, "dilution": "1:1000",
                                    "person": "张三"})
    ok = book.record_operation("harvest", {"date": "2026-11-05", "plot": plot,
                                           "crop": crop, "qty": "5", "person": "张三"})
    assert ok["payload"]["date"] == "2026-11-05"


def test_reminders_lists_blocked_and_imminent(book):
    base = _base(book); plot = _plot(book, base)
    pest = _pesticide(book)
    book.record_operation("spray", {"date": "2026-12-01", "plot": plot,
                                    "input": pest, "dilution": "1:1000",
                                    "person": "张三"})  # safe 2026-12-08
    rows = book.reminders(days_ahead=3, today="2026-12-06")
    assert rows and rows[0]["status"] == "imminent"
    assert rows[0]["days_remaining"] == 2
    # 已过可采收日不再提醒
    assert book.reminders(days_ahead=3, today="2026-12-09") == []


def test_revision_revalidates_and_void_hides(book):
    base = _base(book); plot = _plot(book, base); crop = _crop(book)
    op = book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                       "crop": crop, "qty": "10", "person": "张三"})
    book.revise_operation(op["ref"], {"qty": "12"}, by="ops")
    assert book.operations()[0]["payload"]["qty"] == "12"
    hist = book.history("operation", op["ref"])
    assert len(hist) == 2
    assert hist[1]["event"] == "revised"
    assert hist[1]["changes"]["qty"] == {"before": "10", "after": "12"}
    assert hist[1]["by"] == "ops"
    book.void_operation(op["ref"], "录错")
    assert book.operations() == []
    assert book.operations(include_voided=True)[0]["voided"] is True
    assert book.history("operation", op["ref"])[-1]["event"] == "voided"


def test_operation_client_ref_is_idempotent(book):
    base = _base(book); plot = _plot(book, base); crop = _crop(book)
    a = book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                      "crop": crop, "qty": "10", "person": "张三"},
                              client_ref="ui-1")
    b = book.record_operation("sow", {"date": "2026-11-01", "plot": plot,
                                      "crop": crop, "qty": "10", "person": "张三"},
                              client_ref="ui-1")
    assert b["duplicate"] is True and b["ref"] == a["ref"]
    assert len(book.operations()) == 1
