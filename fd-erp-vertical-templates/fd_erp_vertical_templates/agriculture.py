"""农业溯源台账（change: add-agriculture-traceability-vertical，P0 切片）。

与账务模板不同构：主体是**作业记录 + 批次 + 对外展示**，不是交易与分录。
本模块只做参考数据与流程记录（JSONL，追加式），不写内核事件、不产生分录；
出入库若需要数量事实，仍走库存作业车道的拟稿/确认门（本模块不代过门）。

存储形状（单文件 `agriculture-<tenant>.jsonl`，每行一条记录）：

    {"record":"master","kind":"base|plot|crop|input","ref":"AG-...",
     "event":"created|revised|voided","payload":{...},"at":"...","by":"..."}
    {"record":"operation","kind":"sow|fertilize|spray|harvest|process|stock_in|stock_out",
     "ref":"OP-...","event":"created|revised|voided","payload":{...},"at":"...","by":"..."}
    {"record":"batch","ref":"BT-...","event":"created|voided",
     "payload":{...},"at":"...","by":"..."}

状态一律由追加记录折叠得到：同 ref 的 `revised` 覆盖字段，`voided` 置作废；
默认查询隐藏作废，显式 `include_voided=True` 才可见。没有任何物理删除路径。
"""
from __future__ import annotations

import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .errors import TemplateError
from .eventlog import EventLog

AG_SCHEMA = "fd-erp-vertical-templates/agriculture/v1"

MASTER_KINDS = ("base", "plot", "crop", "input")
OP_KINDS = ("sow", "fertilize", "spray", "harvest", "process",
            "stock_in", "stock_out")
INPUT_KINDS = ("pesticide", "fertilizer")

#: 每类作业的必填字段（缺一即拒；字段名用中文语义的英文键）。
OP_REQUIRED: dict[str, tuple[str, ...]] = {
    "sow": ("date", "plot", "crop", "qty", "person"),
    "fertilize": ("date", "plot", "input", "qty", "person"),
    "spray": ("date", "plot", "input", "dilution", "person"),
    "harvest": ("date", "plot", "crop", "qty", "person"),
    "process": ("date", "batch", "fresh_qty", "dry_qty", "method", "person"),
    "stock_in": ("date", "batch", "qty", "destination", "person"),
    "stock_out": ("date", "batch", "qty", "destination", "person"),
}

#: 公开溯源页只暴露这些字段（白名单在渲染层再收口一次）。
TRACE_WHITELIST = ("batch", "product", "origin", "grower", "contact",
                   "timeline", "compliance")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _day(value: Any, what: str) -> str:
    text = str(value or "").strip()
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise TemplateError("INVALID_ARGUMENT", f"{what}须为 YYYY-MM-DD：{value!r}") from exc
    return text


class AgricultureBook:
    """农业溯源台账：档案、作业记录、批次、匿名展示。"""

    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._log = EventLog(Path(data_dir) / f"agriculture-{tenant_id}.jsonl")

    # ---- 读原始记录 ----

    def _events(self) -> list[dict[str, Any]]:
        return self._log.events()

    def _append(self, record: dict[str, Any]) -> None:
        self._log.append({"schema": AG_SCHEMA, "tenant_id": self._tenant, **record})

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
        return {"ref": ref, "kind": rows[0].get("kind"),
                "payload": payload, "voided": voided,
                "created_at": rows[0].get("at"), "created_by": rows[0].get("by"),
                "revision_count": sum(1 for e in rows if e.get("event") == "revised")}

    def _require(self, record_type: str, ref: str, *, allow_voided: bool = False
                 ) -> dict[str, Any]:
        row = self._fold(record_type, ref)
        if row is None or (row["voided"] and not allow_voided):
            raise TemplateError("NOT_FOUND", f"记录不存在或已作废：{ref}")
        return row

    def _next_ref(self, record_type: str, prefix: str) -> str:
        n = sum(1 for e in self._events()
                if e.get("record") == record_type) + 1
        return f"{prefix}-{n:06d}"

    def history(self, record_type: str, ref: str) -> list[dict[str, Any]]:
        """修订轨迹：逐条给 动作/时刻/操作人/改前/改后/变更字段。

        作废也留痕；没有物理删除路径。
        """
        rows = [e for e in self._events()
                if e.get("record") == record_type and e.get("ref") == ref]
        if not rows:
            raise TemplateError("NOT_FOUND", f"记录不存在：{ref}")
        folded: dict[str, Any] = {}
        out: list[dict[str, Any]] = []
        for ev in rows:
            before = dict(folded)
            event = str(ev.get("event"))
            payload = dict(ev.get("payload") or {})
            changes: dict[str, dict[str, Any]] = {}
            if event in ("created", "revised"):
                for k, v in payload.items():
                    if before.get(k) != v:
                        changes[k] = {"before": before.get(k), "after": v}
                folded.update(payload)
            elif event == "voided":
                changes = {"voided": {"before": False, "after": True}}
                folded["_voided"] = True
            out.append({"event": event, "at": ev.get("at"), "by": ev.get("by"),
                        "before": before, "after": dict(folded),
                        "changes": changes,
                        "reason": payload.get("reason")})
        return out

    # ---- 主数据 ----

    def create_master(self, kind: str, payload: dict[str, Any], *,
                      by: str = "ops") -> dict[str, Any]:
        kind = str(kind or "").strip()
        if kind not in MASTER_KINDS:
            raise TemplateError("INVALID_ARGUMENT",
                                f"档案类型须为 {'/'.join(MASTER_KINDS)}，实为 {kind!r}")
        data = dict(payload or {})
        if kind == "base":
            name = str(data.get("name") or "").strip()
            if not name:
                raise TemplateError("INVALID_ARGUMENT", "基地须有名称 name")
            data = {"name": name, "address": str(data.get("address") or ""),
                    "area": str(data.get("area") or ""),
                    "manager": str(data.get("manager") or ""),
                    "contact": str(data.get("contact") or "")}
        elif kind == "plot":
            base = str(data.get("base") or "").strip()
            code = str(data.get("code") or "").strip()
            if not base or not code:
                raise TemplateError("INVALID_ARGUMENT", "地块须有 base 与 code")
            self._require("master", base)  # 基地必须存在
            crops = [str(x) for x in data.get("crops") or []]
            for crop_ref in crops:
                crop_row = self._require("master", crop_ref)
                if crop_row["kind"] != "crop":
                    raise TemplateError("INVALID_ARGUMENT",
                                        f"地块的作物引用不是作物档案：{crop_ref}")
            data = {"base": base, "code": code,
                    "area": str(data.get("area") or ""),
                    "crops": crops}
        elif kind == "crop":
            name = str(data.get("name") or "").strip()
            if not name:
                raise TemplateError("INVALID_ARGUMENT", "作物须有名称 name")
            data = {"name": name, "category": str(data.get("category") or ""),
                    "cycle_days": str(data.get("cycle_days") or ""),
                    "params": dict(data.get("params") or {})}
        else:  # input
            name = str(data.get("name") or "").strip()
            sub = str(data.get("kind") or "").strip()
            if not name or sub not in INPUT_KINDS:
                raise TemplateError("INVALID_ARGUMENT",
                                    f"投入品须有 name 且 kind ∈ {'/'.join(INPUT_KINDS)}")
            interval = str(data.get("interval_days") or "").strip()
            if sub == "pesticide" and not interval:
                raise TemplateError("INVALID_ARGUMENT",
                                    "农药必须登记安全间隔期 interval_days")
            if sub == "pesticide" and not str(data.get("registration_no") or "").strip():
                raise TemplateError("INVALID_ARGUMENT", "农药必须登记登记证号 registration_no")
            data = {"name": name, "kind": sub,
                    "manufacturer": str(data.get("manufacturer") or ""),
                    "registration_no": str(data.get("registration_no") or ""),
                    "spec": str(data.get("spec") or ""),
                    "interval_days": interval}
        ref = self._next_ref("master", "AG-" + kind.upper())
        self._append({"record": "master", "kind": kind, "ref": ref,
                      "event": "created", "payload": data,
                      "at": _now(), "by": str(by)})
        return {"ref": ref, "kind": kind, **self._fold("master", ref)}

    def masters(self, kind: str | None = None, *, include_voided: bool = False
                ) -> list[dict[str, Any]]:
        refs = []
        for e in self._events():
            if e.get("record") != "master":
                continue
            if kind and e.get("kind") != kind:
                continue
            if e.get("ref") not in refs:
                refs.append(e.get("ref"))
        rows = [self._fold("master", r) for r in refs]
        return [row for row in rows if row and (include_voided or not row["voided"])]

    def revise_master(self, ref: str, changes: dict[str, Any], *,
                      by: str = "ops") -> dict[str, Any]:
        row = self._require("master", ref)
        patch = dict(changes or {})
        if not patch:
            raise TemplateError("INVALID_ARGUMENT", "修订须至少给一个字段")
        # 农药改间隔期/证号仍须保持必填
        merged = {**row["payload"], **patch}
        if row["kind"] == "input" and merged.get("kind") == "pesticide":
            if not merged.get("interval_days") or not merged.get("registration_no"):
                raise TemplateError("INVALID_ARGUMENT",
                                    "农药的登记证号与安全间隔期不可清空")
        self._append({"record": "master", "kind": row["kind"], "ref": ref,
                      "event": "revised", "payload": patch,
                      "at": _now(), "by": str(by)})
        return self._fold("master", ref)

    def void_master(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        if not str(reason or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "作废必须给理由")
        self._require("master", ref)
        self._append({"record": "master", "kind": self._fold("master", ref)["kind"],
                      "ref": ref, "event": "voided",
                      "payload": {"reason": str(reason)}, "at": _now(), "by": str(by)})
        return self._fold("master", ref, )

    # ---- 作业记录 ----

    def _validate_operation(self, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        required = OP_REQUIRED[kind]
        missing = [k for k in required if not str(data.get(k) or "").strip()]
        if missing:
            raise TemplateError("INVALID_ARGUMENT",
                                f"{kind} 缺必填字段：{', '.join(missing)}")
        data = dict(data)
        data["date"] = _day(data["date"], "记录日期 date")
        if "plot" in required:
            self._require("master", str(data["plot"]))
        if "crop" in required:
            self._require("master", str(data["crop"]))
        if "input" in required:
            inp = self._require("master", str(data["input"]))
            if inp["payload"].get("kind") not in INPUT_KINDS:
                raise TemplateError("INVALID_ARGUMENT", "投入品档案类型不合法")
        if kind == "spray":
            inp = self._require("master", str(data["input"]))
            days = str(inp["payload"].get("interval_days") or "").strip()
            try:
                n = int(days)
            except ValueError as exc:
                raise TemplateError("INVALID_ARGUMENT",
                                    "农药档案缺安全间隔期，不能登记打药") from exc
            data["safe_after"] = (date.fromisoformat(data["date"])
                                  + timedelta(days=n)).isoformat()
        if kind == "harvest":
            safe = self._safe_after_for(str(data["plot"]), str(data["date"]))
            if safe and date.fromisoformat(data["date"]) < date.fromisoformat(safe):
                raise TemplateError(
                    "INVALID_ARGUMENT",
                    f"未到安全间隔期：该地块最近施药可采收日为 {safe}，"
                    f"采收日期 {data['date']} 早于它")
        if "batch" in required:
            self._require("batch", str(data["batch"]))
        return data

    def _safe_after_for(self, plot: str, on_date: str) -> str | None:
        """该地块在 `on_date` **当日或之前**最近一次施药的可采收日。

        只算不晚于采收日的施药：补录历史时，采收之后才打的药不能反过来把
        早先的采收判成违规（2026-11-29 修正）。
        """
        latest: str | None = None
        for op in self.operations(kind="spray", include_voided=False):
            p = op["payload"]
            if str(p.get("plot")) != plot:
                continue
            if str(p.get("date") or "") > on_date:
                continue
            safe = str(p.get("safe_after") or "")
            if safe and (latest is None or safe > latest):
                latest = safe
        return latest

    def record_operation(self, kind: str, payload: dict[str, Any], *,
                         by: str = "ops", client_ref: str | None = None
                         ) -> dict[str, Any]:
        kind = str(kind or "").strip()
        if kind not in OP_KINDS:
            raise TemplateError("INVALID_ARGUMENT",
                                f"作业类型须为 {'/'.join(OP_KINDS)}，实为 {kind!r}")
        key = str(client_ref or "").strip()
        if key:
            for ev in self._events():
                if ev.get("record") == "operation" and ev.get("event") == "created" \
                        and (ev.get("payload") or {}).get("client_ref") == key:
                    return {**self._fold("operation", str(ev.get("ref"))),
                            "duplicate": True}
        data = self._validate_operation(kind, dict(payload or {}))
        if key:
            data["client_ref"] = key
        ref = self._next_ref("operation", "OP")
        self._append({"record": "operation", "kind": kind, "ref": ref,
                      "event": "created", "payload": data,
                      "at": _now(), "by": str(by)})
        return {"ref": ref, "kind": kind, **self._fold("operation", ref),
                "duplicate": False}

    def operations(self, *, kind: str | None = None, plot: str | None = None,
                   batch: str | None = None, date_from: str | None = None,
                   date_to: str | None = None, include_voided: bool = False
                   ) -> list[dict[str, Any]]:
        refs: list[str] = []
        for e in self._events():
            if e.get("record") != "operation":
                continue
            if kind and e.get("kind") != kind:
                continue
            if e.get("ref") not in refs:
                refs.append(e.get("ref"))
        rows = [self._fold("operation", r) for r in refs]
        out: list[dict[str, Any]] = []
        for row in rows:
            if row is None or (row["voided"] and not include_voided):
                continue
            p = row["payload"]
            if plot and str(p.get("plot")) != plot:
                continue
            if batch and str(p.get("batch")) != batch:
                continue
            day = str(p.get("date") or "")
            if date_from and day < date_from:
                continue
            if date_to and day > date_to:
                continue
            out.append(row)
        out.sort(key=lambda r: (str(r["payload"].get("date")), r["ref"]))
        return out

    def revise_operation(self, ref: str, changes: dict[str, Any], *,
                         by: str = "ops") -> dict[str, Any]:
        row = self._require("operation", ref)
        patch = dict(changes or {})
        if not patch:
            raise TemplateError("INVALID_ARGUMENT", "修订须至少给一个字段")
        merged = {**row["payload"], **patch}
        # 重新跑一遍校验（日期、引用、安全间隔期），防止改出违规数据
        self._validate_operation(row["kind"], merged)
        self._append({"record": "operation", "kind": row["kind"], "ref": ref,
                      "event": "revised", "payload": patch,
                      "at": _now(), "by": str(by)})
        return self._fold("operation", ref)

    def void_operation(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        if not str(reason or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "作废必须给理由")
        row = self._require("operation", ref)
        self._append({"record": "operation", "kind": row["kind"], "ref": ref,
                      "event": "voided", "payload": {"reason": str(reason)},
                      "at": _now(), "by": str(by)})
        return self._fold("operation", ref)

    # ---- 批次 ----

    def create_batch(self, plot: str, crop: str, start: str, end: str, *,
                     code: str | None = None, by: str = "ops") -> dict[str, Any]:
        plot_row = self._require("master", plot)
        crop_row = self._require("master", crop)
        start_d, end_d = _day(start, "批次起始日"), _day(end, "批次截止日")
        if end_d < start_d:
            raise TemplateError("INVALID_ARGUMENT", "批次截止日不得早于起始日")
        default = (f"{str(crop_row['payload'].get('name') or 'CROP')[:8]}"
                   f"-{str(plot_row['payload'].get('code') or 'PLOT')}"
                   f"-{start_d.replace('-', '')}")
        batch_code = str(code or default).strip()
        if not batch_code:
            raise TemplateError("INVALID_ARGUMENT", "批次号不能为空")
        ref = self._next_ref("batch", "BT")
        if any(str(b["payload"].get("code")) == batch_code for b in self.batches()):
            if code:  # 手填撞号直接拒；自动生成的加后缀
                raise TemplateError("INVALID_ARGUMENT", f"批次号已存在：{batch_code}")
            batch_code = f"{batch_code}-{ref[-4:]}"
        token = secrets.token_urlsafe(24)
        data = {"code": batch_code, "plot": plot, "crop": crop,
                "start": start_d, "end": end_d, "public_token": token}
        self._append({"record": "batch", "kind": "batch", "ref": ref,
                      "event": "created", "payload": data,
                      "at": _now(), "by": str(by)})
        return {"ref": ref, **self._fold("batch", ref)}

    def batches(self, *, include_voided: bool = False) -> list[dict[str, Any]]:
        refs: list[str] = []
        for e in self._events():
            if e.get("record") == "batch" and e.get("ref") not in refs:
                refs.append(e.get("ref"))
        rows = [self._fold("batch", r) for r in refs]
        return [r for r in rows if r and (include_voided or not r["voided"])]

    def batch(self, ref: str) -> dict[str, Any]:
        row = self._require("batch", ref)
        by_period = self.operations(plot=str(row["payload"].get("plot")),
                                    date_from=str(row["payload"].get("start")),
                                    date_to=str(row["payload"].get("end")))
        by_batch = self.operations(batch=ref)
        seen = {op["ref"] for op in by_period}
        ops = by_period + [op for op in by_batch if op["ref"] not in seen]
        linked = [op for op in ops
                  if op["payload"].get("batch") == ref
                  or op["payload"].get("crop") in (None, row["payload"].get("crop"))]
        linked.sort(key=lambda r: (str(r["payload"].get("date")), r["ref"]))
        return {**row, "operations": linked}

    def void_batch(self, ref: str, reason: str, *, by: str = "ops") -> dict[str, Any]:
        if not str(reason or "").strip():
            raise TemplateError("INVALID_ARGUMENT", "作废必须给理由")
        self._require("batch", ref)
        self._append({"record": "batch", "kind": "batch", "ref": ref,
                      "event": "voided", "payload": {"reason": str(reason)},
                      "at": _now(), "by": str(by)})
        return self._fold("batch", ref)

    # ---- 匿名溯源（白名单）----

    def trace_by_token(self, token: str) -> dict[str, Any] | None:
        token = str(token or "").strip()
        if not token:
            return None
        hit = next((b for b in self.batches()
                    if str(b["payload"].get("public_token")) == token), None)
        if hit is None:
            return None
        batch = self.batch(hit["ref"])
        plot = self._fold("master", str(batch["payload"].get("plot"))) or {}
        crop = self._fold("master", str(batch["payload"].get("crop"))) or {}
        base = self._fold("master", str(plot.get("payload", {}).get("base"))) or {}
        timeline = [{"type": op["kind"], "date": op["payload"].get("date"),
                     "note": _op_note(op)} for op in batch["operations"]]
        sprays = [op for op in batch["operations"] if op["kind"] == "spray"]
        safe_after = max([str(op["payload"].get("safe_after")) for op in sprays
                          if op["payload"].get("safe_after")] or [""])
        harvests = [op for op in batch["operations"] if op["kind"] == "harvest"]
        plot_ref = str(batch["payload"].get("plot"))
        compliant = True
        for op in harvests:
            harvest_day = str(op["payload"].get("date"))
            safe = self._safe_after_for(plot_ref, harvest_day)
            if safe and date.fromisoformat(harvest_day) < date.fromisoformat(safe):
                compliant = False
                break
        out = {
            "batch": batch["payload"].get("code"),
            "product": crop.get("payload", {}).get("name"),
            "origin": base.get("payload", {}).get("name"),
            "grower": base.get("payload", {}).get("manager"),
            "contact": base.get("payload", {}).get("contact"),
            "timeline": timeline,
            "compliance": {"safe_interval_met": compliant,
                           "safe_after": safe_after or None},
        }
        return {k: out[k] for k in TRACE_WHITELIST}

    def reminders(self, *, days_ahead: int = 3, today: str | None = None
                  ) -> list[dict[str, Any]]:
        """安全间隔期提醒（只读）：列出仍不可采收的地块与临近可采收日。

        `imminent` = 距可采收日 ≤ days_ahead；`blocked` = 还早。已过可采收日
        不再提醒（它已经可以采了），除非存在早于可采收日的采收记录（违规留痕）。
        """
        base_day = date.fromisoformat(today or date.today().isoformat())
        out: list[dict[str, Any]] = []
        for op in self.operations(kind="spray"):
            p = op["payload"]
            safe = str(p.get("safe_after") or "")
            if not safe:
                continue
            due = date.fromisoformat(safe)
            if due < base_day:
                continue
            remaining = (due - base_day).days
            out.append({"plot": p.get("plot"), "spray_ref": op["ref"],
                        "sprayed_on": p.get("date"), "safe_after": safe,
                        "days_remaining": remaining,
                        "status": "imminent" if remaining <= int(days_ahead)
                        else "blocked"})
        out.sort(key=lambda r: (r["safe_after"], str(r["plot"])))
        return out

    def token_of(self, batch_ref: str) -> str:
        return str(self._require("batch", batch_ref)["payload"].get("public_token"))

    def export_rows(self, *, batch: str | None = None, plot: str | None = None,
                    date_from: str | None = None, date_to: str | None = None
                    ) -> list[dict[str, Any]]:
        """导出用行（含作废标记；未知字段留空，不补默认值）。"""
        rows = self.operations(plot=plot, batch=batch, date_from=date_from,
                               date_to=date_to, include_voided=True)
        out: list[dict[str, Any]] = []
        for op in rows:
            p = op["payload"]
            out.append({"date": p.get("date") or "", "type": op["kind"],
                        "ref": op["ref"], "plot": p.get("plot") or "",
                        "crop": p.get("crop") or "",
                        "qty": p.get("qty") or p.get("dry_qty") or "",
                        "unit": p.get("unit") or "",
                        "person": p.get("person") or "",
                        "voided": "是" if op["voided"] else ""})
        return out


def _op_note(op: dict[str, Any]) -> str:
    p = op["payload"]
    kind = op["kind"]
    if kind == "spray":
        return f"打药 {p.get('input')}，安全间隔至 {p.get('safe_after')}"
    if kind == "fertilize":
        return f"施肥 {p.get('input')} {p.get('qty')}"
    if kind == "harvest":
        return f"采收 {p.get('qty')} kg"
    if kind == "process":
        return f"加工 {p.get('fresh_qty')}→{p.get('dry_qty')}"
    if kind in ("stock_in", "stock_out"):
        return f"{'入库' if kind == 'stock_in' else '出库'} {p.get('qty')} → {p.get('destination')}"
    return str(p.get("qty") or "")
