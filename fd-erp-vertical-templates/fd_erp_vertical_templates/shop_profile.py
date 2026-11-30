"""店铺运营控制（change storefront-store-controls）：营业开关 + 公告。

data_dir/shop-profile-<tenant>.json {open: bool, announcement: str}。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, time as _time
from pathlib import Path
from typing import Any

from .errors import TemplateError


class ShopProfile:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"shop-profile-{tenant_id}.json"

    def get(self) -> dict[str, Any]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"open": True, "announcement": ""}
        except (OSError, json.JSONDecodeError) as exc:
            raise TemplateError("WORKFLOW_STATE", f"店铺资料不可读：{exc}") from exc
        hours = doc.get("hours")
        out = {"open": bool(doc.get("open", True)),
               "announcement": str(doc.get("announcement") or ""),
               "hours": hours if isinstance(hours, dict) else None}
        for k in ("about", "shipping_policy", "returns_policy"):
            out[k] = str(doc.get(k) or "")
        out["shipping_fee"] = str(doc.get("shipping_fee") or "0")
        out["free_shipping_over"] = (str(doc.get("free_shipping_over"))
                                     if doc.get("free_shipping_over") not in (None, "")
                                     else None)
        return out

    @staticmethod
    def _parse_hours(hours: Any) -> dict[str, Any] | None:
        if hours in (None, "", {}):
            return None
        if not isinstance(hours, dict):
            raise TemplateError("INVALID_ARGUMENT", "hours 须为对象或空")
        days = hours.get("days")
        if not isinstance(days, list) or not days:
            raise TemplateError("INVALID_ARGUMENT", "hours.days 须为非空数组(0-6)")
        out_days = []
        for d in days:
            try:
                n = int(d)
            except (TypeError, ValueError) as exc:
                raise TemplateError("INVALID_ARGUMENT", f"星期非法：{d!r}") from exc
            if n < 0 or n > 6:
                raise TemplateError("INVALID_ARGUMENT", "星期须为 0-6")
            out_days.append(n)

        def _t(v: Any) -> str:
            try:
                hh, mm = str(v).split(":")
                assert 0 <= int(hh) < 24 and 0 <= int(mm) < 60
                return f"{int(hh):02d}:{int(mm):02d}"
            except Exception as exc:  # noqa: BLE001
                raise TemplateError("INVALID_ARGUMENT", f"时间须为 HH:MM：{v!r}") from exc
        start, end = _t(hours.get("start")), _t(hours.get("end"))
        if start >= end:
            raise TemplateError("INVALID_ARGUMENT", "开始时间须早于结束时间（不支持跨夜）")
        return {"days": sorted(set(out_days)), "start": start, "end": end}

    def is_open(self, now: datetime | None = None) -> bool:
        doc = self.get()
        if not doc.get("open", True):
            return False
        hours = doc.get("hours")
        if not hours:
            return True
        now = now or datetime.now()
        if now.weekday() not in hours.get("days", []):
            return False
        t = now.strftime("%H:%M")
        return hours.get("start", "00:00") <= t < hours.get("end", "23:59")

    def set(self, *, open: Any = None, announcement: Any = None,
            hours: Any = None, **kwargs: Any) -> dict[str, Any]:
        cur = self.get()
        if open is not None:
            cur["open"] = bool(open)
        if announcement is not None:
            text = str(announcement or "").strip()
            if len(text) > 500:
                raise TemplateError("INVALID_ARGUMENT", "公告超过 500 字")
            cur["announcement"] = text
        if hours is not None:
            cur["hours"] = self._parse_hours(hours)
        if "shipping_fee" in kwargs:
            from decimal import Decimal, InvalidOperation
            try:
                fee = Decimal(str(kwargs["shipping_fee"] or "0"))
            except (InvalidOperation, TypeError) as exc:
                raise TemplateError("INVALID_ARGUMENT", "运费非法") from exc
            if fee < 0:
                raise TemplateError("INVALID_ARGUMENT", "运费须 ≥ 0")
            cur["shipping_fee"] = str(fee)
        if "free_shipping_over" in kwargs:
            from decimal import Decimal, InvalidOperation
            val = kwargs["free_shipping_over"]
            if val in (None, ""):
                cur["free_shipping_over"] = None
            else:
                try:
                    th = Decimal(str(val))
                except (InvalidOperation, TypeError) as exc:
                    raise TemplateError("INVALID_ARGUMENT", "包邮门槛非法") from exc
                if th < 0:
                    raise TemplateError("INVALID_ARGUMENT", "包邮门槛须 ≥ 0")
                cur["free_shipping_over"] = str(th)
        for k in ("about", "shipping_policy", "returns_policy"):
            if k in kwargs:
                text = str(kwargs[k] or "").strip()
                if len(text) > 2000:
                    raise TemplateError("INVALID_ARGUMENT", f"{k} 超过 2000 字")
                cur[k] = text
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)
        return cur
