"""门店排班（erp-labor-scheduling）：门店隔离、冲突、留痕、工时算术。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.labor import LaborBook


@pytest.fixture()
def book(tmp_path):
    return LaborBook("tpl-rest", tmp_path / "data")


def _shift(book, store="S1", name="早班", start="09:00", end="17:00", cross=False):
    return book.create_shift(store, name, start, end, cross_day=cross)["ref"]


def test_overlapping_assignment_is_rejected(book):
    s1 = _shift(book)
    s2 = book.create_shift("S1", "晚班", "16:00", "22:00")["ref"]
    book.assign("S1", "E1", "2026-11-30", s1)
    with pytest.raises(TemplateError) as ei:
        book.assign("S1", "E1", "2026-11-30", s2)
    assert "冲突" in ei.value.message


def test_cross_day_shift_overlaps_next_morning(book):
    night = _shift(book, name="夜班", start="22:00", end="06:00", cross=True)
    morning = _shift(book, name="早班", start="05:00", end="09:00")
    book.assign("S1", "E1", "2026-11-30", night)
    with pytest.raises(TemplateError):
        book.assign("S1", "E1", "2026-12-01", morning)


def test_store_isolation(book):
    s1 = _shift(book, store="S1")
    s2 = _shift(book, store="S2")
    book.assign("S1", "E1", "2026-11-30", s1)
    assert book.roster("S1")
    assert book.roster("S2") == []
    with pytest.raises(TemplateError):
        book.assign("S2", "E1", "2026-11-30", s1)  # 班次不属于 S2


def test_revision_and_void_leave_trace(book):
    s1 = _shift(book)
    s2 = book.create_shift("S1", "晚班", "17:00", "22:00")["ref"]
    row = book.assign("S1", "E1", "2026-11-30", s1)
    book.revise(row["ref"], {"shift_ref": s2}, by="mgr")
    assert book.roster("S1")[0]["payload"]["shift_ref"] == s2
    book.void(row["ref"], "员工请假")
    assert book.roster("S1") == []
    hist = book.history(row["ref"])
    assert [h["event"] for h in hist] == ["created", "revised", "voided"]
    assert hist[1]["changes"]["shift_ref"]["after"] == s2


def test_hours_are_arithmetic_only(book):
    s1 = _shift(book)  # 8h
    book.assign("S1", "E1", "2026-11-30", s1)
    book.assign("S1", "E1", "2026-12-01", s1)
    out = book.hours("S1", date_from="2026-11-30", date_to="2026-12-01")
    assert out["total_hours"] == 16.0
    assert out["by_staff"]["E1"] == 16.0
    assert "不计算薪资" in out["caliber_note"]
