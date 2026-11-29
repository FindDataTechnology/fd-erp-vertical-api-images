"""门店排班（change: deepen-restaurant-chain-template，erp-labor-scheduling）。

只到**工时事实**：班次模板、排班、调整留痕、冲突检测、计划工时聚合。
不计算薪资、不发放工资、不接考勤硬件。

存储：模板层追加式 JSONL（`labor-<tenant>.jsonl`），记录按门店隔离；
调整/作废都是追加记录，默认查询隐藏作废，显式可读。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from .errors import TemplateError
from .eventlog import EventLog

LABOR_SCHEMA = "fd-erp-vertical-templates/labor/v1"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _day(value: Any, what: str) -> str:
    text = str(value or "").strip()
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what}须为 YYYY-MM-DD：{value!r}") from exc
    return text


def _clock(value: Any, what: str) -> time:
    text = str(value or "").strip()
    try:
        return time.fromisoformat(text)
    except ValueError as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what}须为 HH:MM：{value!r}") from exc


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


class LaborBook:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._log = EventLog(Path(data_dir) / f"labor-{tenant_id}.jsonl")

    # ---- 基础 ----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, rec: dict[str, Any]) -> None:
        self._log.append({"schema": LABOR_SCHEMA, "tenant_id": self._tenant, **rec})

    def _fold(self, record_type: str, ref: str) -> dict[str, Any] | None:
        rows = [e for e in self._events()
                if e.get("record") == record_type and e.get("ref") == ref]
        if not rows:
            return None
        payload = dict(rows[0].get("payload") or {})
        voided = False
        for ev in rows[1:]:
            if ev.get("event") == "revised":
                payload.update(ev.get("payload") or {})
            elif ev.get("event") == "voided":
                voided = True
        return {"ref": ref, "kind": rows[0].get("kind"), "payload": payload,
                "voided": voided, "created_at": rows[0].get("at"),
                "created_by": rows[0].get("by")}

    def _require(self, record_type: str, ref: str) -> dict[str, Any]:
        row = self._fold(record_type, ref)
        if row is None or row["voided"]:
            raise TemplateError("NOT_FOUND", f"记录不存在或已作废：{ref}")
        return row

    def _next_ref(self, record_type: str, prefix: str) -> str:
        n = sum(1 for e in self._events() if e.get("record") == record_type) + 1
        return f"{prefix}-{n:06d}"

    # ---- 班次模板 ----

    def create_shift(self, store: str, name: str, start: str, end: str, *,
                     cross_day: bool = False, by: str = "ops") -> dict[str, Any]:
        store = str(store or "").strip()
        name = str(name or "").strip()
        if not store or not name:
            raise TemplateError("INVALID_ARGUMENT", "班次须有门店 store 与名称 name")
        start_t = _clock(start, "开始时间 start")
        end_t = _clock(end, "结束时间 end")
        if not cross_day and _minutes(end_t) <= _minutes(start_t):
            raise TemplateError("INVALID_ARGUMENT",
                                "非跨天班次的结束时间必须晚于开始时间")
        data = {"store": store, "name": name, "start": start_t.strftime("%H:%M"),
                "end": end_t.strftime("%H:%M"), "cross_day": bool(cross_day)}
        ref = self._next_ref("shift", "SHIFT")
        self._append({"record": "shift", "kind": "shift", "ref": ref,
                      "event": "created", "payload": data, "at": _now(), "by": str(by)})
        return {"ref": ref, **self._fold("shift", ref)}

    def shifts(self, store: str) -> list[dict[str, Any]]:
        store = str(store or "").strip()
        refs: list[str] = []
        for e in self._events():
            if e.get("record") != "shift":
                continue
            if (e.get("payload") or {}).get("store") != store:
                continue
            if e.get("ref") not in refs:
                refs.append(e.get("ref"))
        return [r for r in (self._fold("shift", x) for x in refs) if r]

    # ---- 排班 ----

    def _span(self, shift: dict[str, Any], day: str) -> tuple[int, int]:
        start = _minutes(_clock(shift["payload"]["start"], "开始"))
        end = _minutes(_clock(shift["payload"]["end"], "结束"))
        base = date.fromisoformat(day).toordinal() * 1440
        start_abs = base + start
        end_abs = base + end + (1440 if shift["payload"].get("cross_day") else 0)
        return start_abs, end_abs

    def assign(self, store: str, staff: str, day: str, shift_ref: str, *,
               by: str = "ops") -> dict[str, Any]:
        store = str(store or "").strip()
        staff = str(staff or "").strip()
        if not store or not staff:
            raise TemplateError("INVALID_ARGUMENT", "排班须有门店 store 与员工 staff")
        day = _day(day, "排班日期")
        shift = self._require("shift", shift_ref)
        if shift["payload"].get("store") != store:
            raise TemplateError("INVALID_ARGUMENT",
                                f"班次不属于门店 {store}：{shift_ref}")
        new_span = self._span(shift, day)
        # 跨天班次会与相邻日期的排班重叠：查 day-1..day+1 再比绝对分钟区间。
        d0 = date.fromisoformat(day)
        window_from = (d0 - timedelta(days=1)).isoformat()
        window_to = (d0 + timedelta(days=1)).isoformat()
        for existing in self.roster(store, date_from=window_from, date_to=window_to):
            p = existing["payload"]
            if p.get("staff") != staff:
                continue
            old_shift = self._require("shift", p["shift_ref"])
            old_span = self._span(old_shift, p["date"])
            if new_span[0] < old_span[1] and old_span[0] < new_span[1]:
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"排班冲突：{staff} 在 {day} 已有 {existing['ref']}"
                    f"（{p['shift_ref']}），与本次时间重叠")
        data = {"store": store, "staff": staff, "date": day, "shift_ref": shift_ref}
        ref = self._next_ref("roster", "RST")
        self._append({"record": "roster", "kind": "roster", "ref": ref,
                      "event": "created", "payload": data, "at": _now(), "by": str(by)})
        return {"ref": ref, **self._fold("roster", ref)}

    def roster(self, store: str, *, date_from: str | None = None,
               date_to: str | None = None, include_voided: bool = False
               ) -> list[dict[str, Any]]:
        store = str(store or "").strip()
        refs: list[str] = []
        for e in self._events():
            if e.get("record") != "roster":
                continue
            if (e.get("payload") or {}).get("store") != store:
                continue
            if e.get("ref") not in refs:
                refs.append(e.get("ref"))
        out: list[dict[str, Any]] = []
        for ref in refs:
            row = self._fold("roster", ref)
            if row is None or (row["voided"] and not include_voided):
                continue
            p = row["payload"]
            if date_from and str(p.get("date")) < date_from:
                continue
            if date_to and str(p.get("date")) > date_to:
                continue
            out.append(row)
        out.sort(key=lambda r: (str(r["payload"].get("date")), r["ref"]))
        return out

    def revise(self, ref: str, changes: dict[str, Any], *, by: str = "ops"
               ) -> dict[str, Any]:
        row = self._require("roster", ref)
        patch = dict(changes or {})
        if not patch:
            raise TemplateError("INVALID_ARGUMENT", "调整须至少给一个字段")
        if "shift_ref" in patch:
            self._require("shift", str(patch["shift_ref"]))
        self._append({"record": "roster", "kind": "roster", "ref": ref,
                      "event": "revised", "payload": patch,
                      "at": _now(), "by": str(by)})
        return self._fold("roster", ref)

    def void(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        if not str(reason or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "取消排班必须给理由")
        self._require("roster", ref)
        self._append({"record": "roster", "kind": "roster", "ref": ref,
                      "event": "voided", "payload": {"reason": str(reason)},
                      "at": _now(), "by": str(by)})
        return self._fold("roster", ref)

    def history(self, ref: str) -> list[dict[str, Any]]:
        rows = [e for e in self._events()
                if e.get("record") == "roster" and e.get("ref") == ref]
        if not rows:
            raise TemplateError("NOT_FOUND", f"排班不存在：{ref}")
        folded: dict[str, Any] = {}
        out: list[dict[str, Any]] = []
        for ev in rows:
            before = dict(folded)
            event = str(ev.get("event"))
            payload = dict(ev.get("payload") or {})
            changes = {k: {"before": before.get(k), "after": v}
                       for k, v in payload.items() if before.get(k) != v}
            if event in ("created", "revised"):
                folded.update(payload)
            out.append({"event": event, "at": ev.get("at"), "by": ev.get("by"),
                        "changes": changes, "reason": payload.get("reason")})
        return out

    # ---- 工时（只做算术）----

    def hours(self, store: str, *, date_from: str, date_to: str,
              staff: str | None = None) -> dict[str, Any]:
        date_from = _day(date_from, "起始日期")
        date_to = _day(date_to, "截止日期")
        if date_to < date_from:
            raise TemplateError("INVALID_ARGUMENT", "截止日期不得早于起始日期")
        total = 0
        by_staff: dict[str, int] = {}
        for row in self.roster(store, date_from=date_from, date_to=date_to):
            p = row["payload"]
            if staff and p.get("staff") != staff:
                continue
            shift = self._require("shift", p["shift_ref"])
            start, end = self._span(shift, str(p["date"]))
            minutes = max(0, end - start)
            total += minutes
            by_staff[str(p.get("staff"))] = by_staff.get(str(p.get("staff")), 0) + minutes
        return {"store": store, "date_from": date_from, "date_to": date_to,
                "total_hours": round(total / 60, 2),
                "by_staff": {k: round(v / 60, 2) for k, v in sorted(by_staff.items())},
                "caliber_note": "只做班次时长算术与聚合；不计算薪资/加班费/社保个税"}
