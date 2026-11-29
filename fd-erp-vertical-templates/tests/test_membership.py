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


class _Kernel:
    def __init__(self):
        self.calls = []

    def submit_proposal(self, stable_id, lines, **kw):
        self.calls.append((stable_id, lines, kw))
        return {"id": len(self.calls), "status": "pending"}


def test_stored_value_submits_balanced_proposal(tmp_path):
    k = _Kernel()
    book = MembershipBook("tpl-rest", tmp_path / "data", kernel=k)
    m = book.create_member("13800000000")["ref"]
    book.topup(m, "100", external_ref="pay-1")
    book.gift(m, "10")
    book.consume(m, "30")
    assert [c[0] for c in k.calls] == [
        "member-store:SV-000001", "member-store:SV-000002", "member-store:SV-000003"]
    top = k.calls[0][1]
    assert top[0]["account_code"] == "1002" and top[0]["direction"] == "debit"
    assert top[1]["account_code"] == "2203" and top[1]["direction"] == "credit"
    consume = k.calls[2][1]
    assert consume[0]["account_code"] == "2203" and consume[0]["direction"] == "debit"
    assert consume[1]["account_code"] == "6001"
    # 调整不自动过账
    book.adjust(m, "-5", note="纠正")
    assert len(k.calls) == 3
