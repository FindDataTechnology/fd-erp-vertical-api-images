"""自动满减规则（change storefront-ops-batch）。

商家配置「满 N 减 M」；下单自动选满足门槛且立减最大的一档，先于券应用。
存储：data_dir/promotions-<tenant>.json（flock 读改写）。
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator

from .errors import TemplateError


def _dec(v: Any, what: str) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what} 非法：{v!r}") from exc


def _day(v: Any) -> date:
    try:
        return date.fromisoformat(str(v))
    except (ValueError, TypeError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"日期非法：{v!r}") from exc


class PromoBook:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"promotions-{tenant_id}.json"

    @contextmanager
    def _locked(self) -> Iterator[list[dict[str, Any]]]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._path.with_suffix(".lock")
        fh = open(lock, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                rows = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(rows, list):
                    rows = []
            except (FileNotFoundError, json.JSONDecodeError):
                rows = []
            yield rows
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _write(self, rows: list[dict[str, Any]]) -> None:
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)

    def list(self) -> list[dict[str, Any]]:
        with self._locked() as rows:
            return list(rows)

    def upsert(self, rule: dict[str, Any]) -> dict[str, Any]:
        threshold = _dec(rule.get("threshold"), "门槛 threshold")
        reduce = _dec(rule.get("reduce"), "立减 reduce")
        if threshold <= 0:
            raise TemplateError("INVALID_ARGUMENT", "门槛 threshold 须 > 0")
        if reduce <= 0:
            raise TemplateError("INVALID_ARGUMENT", "立减 reduce 须 > 0")
        if reduce > threshold:
            raise TemplateError("INVALID_ARGUMENT", "立减不得大于门槛")
        vf, vt = rule.get("valid_from"), rule.get("valid_to")
        if vf and vt and _day(vf) > _day(vt):
            raise TemplateError("INVALID_ARGUMENT", "valid_from 晚于 valid_to")
        rec = {"id": str(rule.get("id") or ("PR-" + uuid.uuid4().hex[:8].upper())),
               "threshold": str(threshold), "reduce": str(reduce),
               "valid_from": vf or None, "valid_to": vt or None,
               "active": bool(rule.get("active", True))}
        with self._locked() as rows:
            rows[:] = [rec if r.get("id") == rec["id"] else r for r in rows]
            if not any(r.get("id") == rec["id"] for r in rows):
                rows.append(rec)
            self._write(rows)
        return rec

    def set_active(self, promo_id: str, active: bool) -> dict[str, Any]:
        with self._locked() as rows:
            hit = next((r for r in rows if r.get("id") == promo_id), None)
            if hit is None:
                raise TemplateError("NOT_FOUND", f"满减不存在：{promo_id}")
            hit["active"] = bool(active)
            self._write(rows)
            return hit

    def active(self, today: str | None = None) -> list[dict[str, Any]]:
        d = _day(today or date.today().isoformat())
        out = []
        for r in self.list():
            if not r.get("active"):
                continue
            if r.get("valid_from") and d < _day(r["valid_from"]):
                continue
            if r.get("valid_to") and d > _day(r["valid_to"]):
                continue
            out.append(r)
        return out
