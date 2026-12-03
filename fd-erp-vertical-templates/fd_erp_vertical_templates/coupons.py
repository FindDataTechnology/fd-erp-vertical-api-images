"""匿名零售优惠券（change storefront-coupons）。

零售匿名路径只走 retail 层（不回落 B2B 客户价/活动价），所以券不放进取价引擎，而是
对**订单小计**的一次性减免：商家建券、买家输码、服务端权威校验并在下单时应用。

存储：data_dir/coupons-<tenant>.json（原子写）。券码存大写，大小写不敏感。
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

from .errors import TemplateError

KINDS = ("percent", "amount")
_CENT = Decimal("0.01")


def _dec(value: Any, what: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what} 非法：{value!r}") from exc


def _day(v: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(v))
    except (ValueError, TypeError) as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what} 日期非法：{v!r}") from exc


class CouponBook:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"coupons-{tenant_id}.json"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """consume 的读改写整段持锁：券的 used_count 是「先读后写」，两个并发
        consume 各自读到同一个 used 就会一起加一（超发）。与 stock._locked 同款
        fcntl + 可选 Redis。shortcut: flock 只在本机/单副本 PVC 上跨进程有效；
        多副本需共享锁（与 stock 的同一已知限制）。"""
        host = os.environ.get("REDIS_HOST")
        if host:
            from .stock import _RedisLock
            with _RedisLock(host, int(os.environ.get("REDIS_PORT") or 6379),
                            f"coupons-lock:{self._tenant}"):
                yield
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path.with_suffix(".lock"), "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    # ---- 存储 ----
    def _load(self) -> list[dict[str, Any]]:
        try:
            body = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            raise TemplateError("WORKFLOW_STATE", f"券库不可读：{exc}") from exc
        return body.get("coupons") or []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps({"tenant_id": self._tenant, "coupons": rows},
                                  ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)

    # ---- 管理 ----
    def list(self) -> list[dict[str, Any]]:
        return self._load()

    def upsert(self, rule: dict[str, Any]) -> dict[str, Any]:
        code = str(rule.get("code") or "").strip().upper()
        if not code:
            raise TemplateError("INVALID_ARGUMENT", "券缺 code")
        kind = str(rule.get("kind") or "").strip()
        if kind not in KINDS:
            raise TemplateError("INVALID_ARGUMENT", f"券类型须为 {KINDS}，收到 {kind!r}")
        value = _dec(rule.get("value"), "券值")
        if kind == "percent" and not (Decimal(0) < value < Decimal(100)):
            raise TemplateError("INVALID_ARGUMENT", "percent 券值须在 (0,100) 开区间")
        if kind == "amount" and value <= 0:
            raise TemplateError("INVALID_ARGUMENT", "amount 券值须 > 0")
        min_total = _dec(rule.get("min_total", 0) or 0, "门槛 min_total")
        if min_total < 0:
            raise TemplateError("INVALID_ARGUMENT", "min_total 须 ≥ 0")
        vf = rule.get("valid_from")
        vt = rule.get("valid_to")
        if vf and vt and _day(vf, "valid_from") > _day(vt, "valid_to"):
            raise TemplateError("INVALID_ARGUMENT", "valid_from 晚于 valid_to")
        if vf:
            _day(vf, "valid_from")
        if vt:
            _day(vt, "valid_to")
        max_uses = int(rule.get("max_uses") or 0)
        if max_uses < 0:
            raise TemplateError("INVALID_ARGUMENT", "max_uses 须 ≥ 0（0=不限）")
        rows = self._load()
        existing = next((r for r in rows if r.get("code") == code), None)
        rec = {"code": code, "kind": kind, "value": str(value),
               "min_total": str(min_total),
               "valid_from": vf or None, "valid_to": vt or None,
               "max_uses": max_uses,
               "used_count": int((existing or {}).get("used_count") or 0),
               "active": bool(rule.get("active", True))}
        if existing is None:
            rows.append(rec)
        else:
            rows = [rec if r.get("code") == code else r for r in rows]
        self._save(rows)
        return rec

    def set_active(self, code: str, active: bool) -> dict[str, Any]:
        code = str(code or "").strip().upper()
        rows = self._load()
        hit = next((r for r in rows if r.get("code") == code), None)
        if hit is None:
            raise TemplateError("NOT_FOUND", f"券不存在：{code}")
        hit["active"] = bool(active)
        self._save(rows)
        return hit

    # ---- 结账 ----
    def validate(self, code: str, *, today: str | None = None) -> dict[str, Any]:
        """存在 + 启用 + 期内 + 未超次数；不通过即抛（点名原因）。不校验 min_total（需小计）。"""
        code = str(code or "").strip().upper()
        hit = next((r for r in self._load() if r.get("code") == code), None)
        if hit is None:
            raise TemplateError("INVALID_ARGUMENT", f"券不存在：{code}")
        if not hit.get("active"):
            raise TemplateError("INVALID_ARGUMENT", f"券已停用：{code}")
        d = _day(today or date.today().isoformat(), "today")
        if hit.get("valid_from") and d < _day(hit["valid_from"], "valid_from"):
            raise TemplateError("INVALID_ARGUMENT", f"券未到生效期：{code}")
        if hit.get("valid_to") and d > _day(hit["valid_to"], "valid_to"):
            raise TemplateError("INVALID_ARGUMENT", f"券已过期：{code}")
        mx = int(hit.get("max_uses") or 0)
        if mx and int(hit.get("used_count") or 0) >= mx:
            raise TemplateError("INVALID_ARGUMENT", f"券已用尽（{mx} 次）：{code}")
        return hit

    @staticmethod
    def check_min_total(rule: dict[str, Any], subtotal: Decimal) -> None:
        mt = _dec(rule.get("min_total", 0) or 0, "门槛 min_total")
        if subtotal < mt:
            raise TemplateError(
                "INVALID_ARGUMENT",
                f"未达到券使用门槛：小计 {subtotal} < {mt}",
                detail={"min_total": str(mt), "subtotal": str(subtotal)})

    @staticmethod
    def compute(rule: dict[str, Any], subtotal: Decimal) -> Decimal:
        """折扣额（≤小计，≥0，到分）。"""
        kind = rule.get("kind")
        val = _dec(rule.get("value"), "券值")
        if kind == "percent":
            disc = (subtotal * val / Decimal(100)).quantize(_CENT, ROUND_HALF_UP)
        else:
            disc = min(val, subtotal)
        return min(max(disc, Decimal(0)), subtotal)

    def consume(self, code: str) -> bool:
        """用券计次；达上限返回 False（调用方据此拒绝）。

        整段读改写持锁：否则并发下单各自读到同一个 used_count 后一起 +1，超发。
        """
        code = str(code or "").strip().upper()
        with self._locked():
            rows = self._load()
            hit = next((r for r in rows if r.get("code") == code), None)
            if hit is None:
                return False
            mx = int(hit.get("max_uses") or 0)
            used = int(hit.get("used_count") or 0)
            if mx and used >= mx:
                return False
            hit["used_count"] = used + 1
            self._save(rows)
            return True
