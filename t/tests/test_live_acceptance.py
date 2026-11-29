"""live 验收台账四态（change: harden-erp-delivery-evidence 1.x）。

判据：未测 / 无效 / 失败 / 过期 都不算「已接通」，且四者文案可区分。
"""
from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_connector_status.py"
_spec = importlib.util.spec_from_file_location("_conn_status", MODULE_PATH)
assert _spec and _spec.loader
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

EVIDENCE = "fd-erp-vertical-templates/publish-record.json"


def _rec(**kw):
    base = {"provider": "kingdee", "action": "query_records",
            "instance_ref": "demo-tenant", "evidence": EVIDENCE,
            "accepted_by": "ops", "accepted_at": "2026-11-29",
            "revalidate_by": (date.today() + timedelta(days=30)).isoformat(),
            "result": "accepted"}
    base.update(kw)
    return base


def test_unmeasured_and_invalid_are_distinct():
    assert m.live_state(None)[0] == "unmeasured"
    state, detail = m.live_state({"provider": "kingdee"})
    assert state == "invalid" and "缺字段" in detail


def test_failed_result():
    assert m.live_state(_rec(result="failed"))[0] == "failed"


def test_missing_evidence():
    assert m.live_state(_rec(evidence="no/such/file"))[0] == "invalid"


def test_expired_record():
    state, detail = m.live_state(_rec(revalidate_by="2020-01-01"))
    assert state == "expired" and "2020-01-01" in detail


def test_valid_record():
    assert m.live_state(_rec())[0] == "valid"
