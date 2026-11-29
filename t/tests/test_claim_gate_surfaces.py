"""发布面闸的负例自证（change: harden-erp-delivery-evidence 5.2）。"""
from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "claim_gate.py"
_spec = importlib.util.spec_from_file_location("_claim_gate_mod", MODULE_PATH)
assert _spec and _spec.loader
g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(g)


def _record(**surface_overrides):
    base = {k: {"live": None, "measured_at": None, "revalidate_by": None,
                "evidence": "未测"} for k in g.REQUIRED_SURFACES}
    base.update(surface_overrides)
    return {"packs": {}, "surfaces": base}


def _claim(status="delivered", asserts_live=None, surface="erp-site.domain"):
    return {"id": "c1", "capability": "cap", "status": status,
            "evidence": [{"kind": "surface", "ref": surface}],
            **({"asserts_live": asserts_live} if asserts_live else {})}


def test_missing_surface_is_red():
    rec = _record()
    rec["surfaces"].pop("erp-site.domain")
    out = g._check_release({"claims": []}, rec)
    assert any(p["code"] == "SURFACE_MISSING" for p in out)


def test_delivered_claim_on_dead_surface_is_red():
    out = g._check_release({"claims": [_claim()]}, _record())
    assert any(p["code"] == "CLAIM_SURFACE_NOT_LIVE" for p in out)


def test_assert_live_without_live_surface_is_red():
    out = g._check_release({"claims": [_claim(asserts_live="erp-site.domain")]},
                           _record())
    assert any(p["code"] == "CLAIM_LIVE_UNRECORDED" for p in out)


def test_live_without_measured_at_is_red():
    rec = _record(**{"erp-site.domain": {"live": True, "measured_at": None,
                                         "revalidate_by": None}})
    out = g._check_release({"claims": []}, rec)
    assert any(p["code"] == "SURFACE_UNMEASURED" for p in out)


def test_expired_revalidation_is_red():
    expired = (date.today() - timedelta(days=1)).isoformat()
    rec = _record(**{"erp-site.domain": {"live": True,
                                         "measured_at": "2026-01-01T00:00:00Z",
                                         "revalidate_by": expired}})
    out = g._check_release({"claims": []}, rec)
    assert any(p["code"] == "SURFACE_STALE" for p in out)
