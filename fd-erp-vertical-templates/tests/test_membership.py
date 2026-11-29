"""会员与储值（erp-membership）：唯一、余额、积分、红线。"""
from __future__ import annotations

import pytest

from fd_erp_vertical_templates.errors import TemplateError
from fd_erp_vertical_templates.membership import MembershipBook


@pytest.fixture()
def book(tmp_path):
    return MembershipBook("tpl-rest", tmp_path / "data")


def test_member_identifier_is_unique(book):
    m = book.create_member("13800000000", name="张三")
    dup = book.create_member("13800000000", name="别名")
    assert dup["duplicate"] is True and dup["ref"] == m["ref"]
    assert len(book.members()) == 1


def test_topup_requires_external_ref_and_balance(book):
    m = book.create_member("13800000000")["ref"]
    with pytest.raises(TemplateError) as ei:
        book.topup(m, "100")
    assert "external_ref" in ei.value.message
    out = book.topup(m, "100", channel="wechat", external_ref="pay-1")
    assert out["balance"] == "100.00"
    assert book.stored_balance(m) == 100


def test_consume_cannot_go_negative(book):
    m = book.create_member("13800000000")["ref"]
    book.gift(m, "50")
    with pytest.raises(TemplateError) as ei:
        book.consume(m, "80")
    assert "余额不足" in ei.value.message
    out = book.consume(m, "30")
    assert out["balance"] == "20.00"


def test_adjust_requires_reason_and_cannot_go_negative(book):
    m = book.create_member("13800000000")["ref"]
    with pytest.raises(TemplateError):
        book.adjust(m, "-5", note="")
    with pytest.raises(TemplateError):
        book.adjust(m, "-5", note="纠正录错")  # 余额 0，扣成负数
    book.gift(m, "10")
    out = book.adjust(m, "-5", note="纠正录错")
    assert out["balance"] == "5.00"


def test_points_rules_and_balance(book):
    rule = book.create_points_rule("标准", "1", effective_from="2026-01-01",
                                   source="policy:v1")
    assert rule["rate"] == "1.00"
    assert book.active_points_rule("2026-06-01")["source"] == "policy:v1"
    assert book.active_points_rule("2025-12-01") is None
    m = book.create_member("13800000000")["ref"]
    book.earn_points(m, "100", reason="消费赠送", source_ref="SO-1")
    assert book.points_balance(m) == 100
    with pytest.raises(TemplateError):
        book.redeem_points(m, "120", reason="兑换")
    out = book.redeem_points(m, "40", reason="兑换")
    assert out["balance"] == "60"
    book.expire_points(m, "60", reason="到期")
    assert book.points_balance(m) == 0
    assert [r["kind"] for r in book.points_history(m)["rows"]] == [
        "earned", "redeemed", "expired"]
