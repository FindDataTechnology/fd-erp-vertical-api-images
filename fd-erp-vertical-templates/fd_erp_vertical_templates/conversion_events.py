"""店面转化事件（change shop-v2-content-conversion-fulfillment C）。

匿名、无 cookie：一条事件只带**服务端短期随机会话号** + 事件类型 + 可选商品/订单。
不种 cookie、不存设备指纹、不做跨站用户标识——会话号由店面页加载时取一次，仅用于
「同一会话同一级只计一次」的漏斗去重。

写入即事实（JSONL 追加），漏斗从事件派生；无事件时如实空，不虚构数字。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import TemplateError

#: 漏斗各级的事件类型（顺序即漏斗层级）。
KINDS = ("page_view", "product_view", "cart_add", "checkout_start")
#: 下单成功另记一类，单独计数（不进漏斗阶梯，避免与结账级重复）。
ORDER_KIND = "order_created"


class ConversionLog:
    """单租户转化事件档：data_dir/shop-events-<tenant>.jsonl（追加写）。"""

    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"shop-events-{tenant_id}.jsonl"

    def _events(self) -> list[dict[str, Any]]:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise TemplateError("WORKFLOW_STATE",
                                f"转化事件档不可读：{exc}") from exc
        out = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    def record(self, kind: str, *, session: str,
               product_code: str | None = None,
               order_ref: str | None = None,
               src: str | None = None) -> dict[str, Any]:
        if kind not in KINDS and kind != ORDER_KIND:
            raise TemplateError("INVALID_ARGUMENT",
                                f"事件类型须为 {KINDS + (ORDER_KIND,)}，收到 {kind!r}")
        session = str(session or "").strip()
        if not session:
            raise TemplateError("INVALID_ARGUMENT", "事件缺会话号 session")
        now = datetime.now(timezone.utc)
        from datetime import date as _date
        ev = {"schema": "shop-event/v1", "tenant_id": self._tenant,
              "kind": kind, "session": session[:64], "day": _date.today().isoformat(),
              "at": now.isoformat(timespec="seconds")}
        if product_code:
            ev["product_code"] = str(product_code)[:64]
        if order_ref:
            ev["order_ref"] = str(order_ref)[:64]
        host = str(src or "").strip().lower()
        host = host.replace("www.", "", 1) if host.startswith("www.") else host
        ev["src"] = (host[:64] or "direct")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return ev

    def sources(self, days: int = 30) -> list[dict[str, Any]]:
        from datetime import date as _date, timedelta as _td
        cutoff = (_date.today() - _td(days=days)).isoformat()
        counts: dict[str, int] = {}
        for e in self._events():
            if e.get("kind") != "page_view":
                continue
            if str(e.get("day") or "") < cutoff:
                continue
            s = str(e.get("src") or "direct")
            counts[s] = counts.get(s, 0) + 1
        return [{"src": k, "views": v}
                for k, v in sorted(counts.items(), key=lambda x: -x[1])[:10]]

    def funnel(self, day: str) -> dict[str, Any]:
        """某日漏斗：每级按去重会话数计；无事件如实 0。"""
        events = [e for e in self._events() if e.get("day") == day]
        sessions: dict[str, set[str]] = {k: set() for k in KINDS}
        for e in events:
            if e.get("kind") in sessions:
                sessions[e["kind"]].add(str(e.get("session") or ""))
        counts = {k: len(sessions[k]) for k in KINDS}
        top = counts["page_view"]
        return {"day": day, "counts": counts,
                "order_count": sum(1 for e in events if e.get("kind") == "order_created"),
                "conversion": (round(counts["checkout_start"] / top, 4)
                               if top else None),
                "has_data": bool(events)}

    def daily(self, days: int = 14) -> list[dict[str, Any]]:
        """最近 days 天（含空日）的漏斗，按日期升序。"""
        from datetime import timedelta
        from datetime import date as _date
        today = _date.today()
        out = []
        for i in range(days - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            f = self.funnel(d)
            out.append({"day": d, "counts": f["counts"],
                        "order_count": f["order_count"],
                        "conversion": f["conversion"]})
        return out
