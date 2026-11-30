"""商家变更的暂存与审批车道（change merchant-write-lane）。

为什么单独一层：commerce-agents 的 MerchantBackend 与真实商家都需要「先提案、后审批、
再写线上」，而我们的主数据/取价本来就有确认车道（add_rule→confirm_rule、
set_lifecycle→confirm_request）。本模块把「暂存」放在两段确认之前：

    AI/商家 stage  →  文件里的 staged 变更（不碰线上）
    人工 apply     →  调既有确认车道（规则/生命周期），成功后标 applied
    人工 discard   →  只改本文件

只支持两类真实拥有写车道的动作：**零售价**与**商品上下架**。库存、促销、campaign
没有写车道，调用方应如实拒绝（适配器已这么做）。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .errors import TemplateError

KINDS = ("price", "listing", "content")

#: 商品生命周期里允许商家自助切换的两态。
LISTING_STATES = ("active", "stop_selling")


class ChangeStore:
    """单租户的暂存变更文件：data_dir/merchant-changes-<tenant>.json（原子写）。"""

    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"merchant-changes-{tenant_id}.json"

    # ---- 存储 ----
    def _load(self) -> list[dict[str, Any]]:
        try:
            body = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            raise TemplateError("WORKFLOW_STATE",
                                f"暂存变更文件不可读：{exc}") from exc
        return body.get("changes") or []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps({"tenant_id": self._tenant, "changes": rows},
                                  ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)

    # ---- 暂存 ----
    def stage(self, kind: str, items: list[dict[str, Any]], *,
              note: str | None = None, requested_by: str = "merchant") -> dict[str, Any]:
        if kind not in KINDS:
            raise TemplateError("INVALID_ARGUMENT",
                                f"变更类型须为 {KINDS}，收到 {kind!r}")
        rows = self._load()
        change = {"id": "CH-" + hashlib.sha1(
            f"{self._tenant}|{datetime.now(timezone.utc).isoformat()}|{len(rows)}"
            .encode()).hexdigest()[:10].upper(),
            "kind": kind,
            "items": self._validate_items(kind, items),
            "note": note,
            "status": "staged",
            "requested_by": requested_by,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "applied_at": None,
            "result": None}
        rows.append(change)
        self._save(rows)
        return change

    def list(self, *, status: str | None = None) -> list[dict[str, Any]]:
        rows = self._load()
        return [r for r in rows if status is None or r.get("status") == status]

    # ---- 应用 / 丢弃 ----
    def apply(self, change_id: str, *, master: Any, pricing: Any,
              decided_by: str = "owner") -> dict[str, Any]:
        rows = self._load()
        target = next((r for r in rows if r.get("id") == change_id), None)
        if target is None:
            raise TemplateError("NOT_FOUND", f"变更不存在：{change_id}")
        if target.get("status") != "staged":
            raise TemplateError("WORKFLOW_STATE",
                                f"变更不是待审批状态（当前 {target.get('status')}）")
        results = []
        if target["kind"] == "price":
            results = self._apply_price(target, pricing, decided_by)
        elif target["kind"] == "listing":
            results = self._apply_listing(target, master, decided_by)
        elif target["kind"] == "content":
            results = self._apply_content(target, master, decided_by)
        target["status"] = "applied"
        target["applied_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        target["result"] = results
        self._save(rows)
        return target

    def discard(self, change_id: str, *, decided_by: str = "owner",
                reason: str | None = None) -> dict[str, Any]:
        rows = self._load()
        target = next((r for r in rows if r.get("id") == change_id), None)
        if target is None:
            raise TemplateError("NOT_FOUND", f"变更不存在：{change_id}")
        if target.get("status") != "staged":
            raise TemplateError("WORKFLOW_STATE",
                                f"变更不是待审批状态（当前 {target.get('status')}）")
        target["status"] = "discarded"
        target["discarded_by"] = decided_by
        if reason:
            target["reason"] = str(reason)
        self._save(rows)
        return target

    # ---- 内部 ----
    @staticmethod
    def _validate_items(kind: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(items, list) or not items:
            raise TemplateError("INVALID_ARGUMENT", "items 须为非空数组")
        out = []
        for it in items:
            if not isinstance(it, dict):
                raise TemplateError("INVALID_ARGUMENT", "item 须为对象")
            code = str(it.get("product_code") or it.get("listing_id") or "").strip()
            if not code:
                raise TemplateError("INVALID_ARGUMENT", "item 缺 product_code",
                                    detail={"item": it})
            row = {"product_code": code}
            if kind == "content":
                row.update(ChangeStore._validate_content(it))
            elif kind == "price":
                price = str(it.get("price") or "").strip()
                try:
                    if float(price) <= 0:
                        raise ValueError
                except ValueError as exc:
                    raise TemplateError("INVALID_ARGUMENT",
                                        f"价格须为正数：{it.get('price')!r}",
                                        detail={"item": it}) from exc
                row["price"] = price
                row["channel"] = str(it.get("channel") or "").strip() or None
            else:
                state = str(it.get("state") or "").strip()
                if state not in LISTING_STATES:
                    raise TemplateError("INVALID_ARGUMENT",
                                        f"商品状态须为 {LISTING_STATES}，收到 {state!r}",
                                        detail={"item": it})
                row["state"] = state
            out.append(row)
        return out

    def _apply_price(self, change: dict[str, Any], pricing: Any,
                     decided_by: str) -> list[dict[str, Any]]:
        results = []
        today = date.today().isoformat()
        for it in change["items"]:
            channel = it.get("channel")
            if not channel:
                raise TemplateError("INVALID_ARGUMENT",
                                    f"改价缺少 channel：{it['product_code']}",
                                    detail={"item": it})
            scope = {"product_code": it["product_code"], "channel_id": channel}
            existing = getattr(pricing, "find_confirmed", lambda *a, **k: None)(
                "retail", scope)
            if existing:
                # 改价是「替换」不是「叠加」：旧规则标 superseded，否则同作用域冲突
                pricing.supersede(existing["rule_id"], decided_by=decided_by,
                                  reason=f"merchant change {change['id']}")
            rule = {"layer": "retail",
                    "scope": scope,
                    "scope": {"product_code": it["product_code"],
                              "channel_id": channel},
                    "price": it["price"], "valid_from": today,
                    "valid_to": "2099-12-31",
                    "rate_source": f"merchant/console/{self._tenant}/v1"}
            req = pricing.add_rule(rule)
            pricing.confirm_rule(req["request_id"], decided_by=decided_by)
            results.append({"product_code": it["product_code"],
                            "rule_id": req.get("rule_id"), "price": it["price"]})
        return results

    def _apply_listing(self, change: dict[str, Any], master: Any,
                       decided_by: str) -> list[dict[str, Any]]:
        results = []
        for it in change["items"]:
            snap = master.find_by_code("product", it["product_code"])
            if snap is None:
                raise TemplateError("NOT_FOUND",
                                    f"商品未建档：{it['product_code']}")
            req = master.set_lifecycle(snap["entity_id"], it["state"],
                                       requested_by=f"merchant:{decided_by}")
            master.confirm_request(req["request_id"])
            results.append({"product_code": it["product_code"],
                            "state": it["state"], "request_id": req["request_id"]})
        return results


    @staticmethod
    def _validate_content(it: dict[str, Any]) -> dict[str, Any]:
        """商品内容白名单校验（只收 name/description/specs/variants/images）。"""
        out: dict[str, Any] = {}
        if "name" in it:
            name = str(it["name"] or "").strip()
            if not name:
                raise TemplateError("INVALID_ARGUMENT", "商品名 name 不能为空")
            if len(name) > 200:
                raise TemplateError("INVALID_ARGUMENT", "商品名 name 超过 200 字")
            out["name"] = name
        if "description" in it:
            desc = str(it["description"] or "")
            if len(desc) > 5000:
                raise TemplateError("INVALID_ARGUMENT", "详情 description 超过 5000 字")
            low = desc.lower()
            if "<script" in low or "javascript:" in low:
                raise TemplateError("INVALID_ARGUMENT",
                                    "详情含脚本字样，已拒绝（富文本请用 Markdown）")
            out["description"] = desc
        if "specs" in it:
            specs = it["specs"]
            if not isinstance(specs, dict):
                raise TemplateError("INVALID_ARGUMENT", "specs 须为键值对象")
            out["specs"] = {str(k): str(v) for k, v in specs.items()}
            if len(out["specs"]) > 50:
                raise TemplateError("INVALID_ARGUMENT", "规格条目超过 50")
        if "variants" in it:
            vs = it["variants"]
            if not isinstance(vs, list):
                raise TemplateError("INVALID_ARGUMENT", "variants 须为数组")
            seen: set[str] = set()
            arr: list[dict[str, Any]] = []
            for v in vs:
                if not isinstance(v, dict):
                    raise TemplateError("INVALID_ARGUMENT", "变体须为对象")
                vid = str(v.get("id") or "").strip()
                if not vid:
                    raise TemplateError("INVALID_ARGUMENT", "变体缺 id")
                if vid in seen:
                    raise TemplateError("INVALID_ARGUMENT", f"变体 id 重复：{vid}")
                seen.add(vid)
                row: dict[str, Any] = {"id": vid, "label": str(v.get("label") or vid)}
                if v.get("price") not in (None, ""):
                    try:
                        pv = float(v["price"])
                    except (TypeError, ValueError) as exc:
                        raise TemplateError("INVALID_ARGUMENT",
                                            f"变体价格非法：{v.get('price')!r}") from exc
                    if pv <= 0:
                        raise TemplateError("INVALID_ARGUMENT", "变体价格须 > 0")
                    row["price"] = str(v["price"])
                arr.append(row)
            if len(arr) > 50:
                raise TemplateError("INVALID_ARGUMENT", "变体数量超过 50")
            out["variants"] = arr
        if "images" in it:
            imgs = it["images"]
            if not isinstance(imgs, list):
                raise TemplateError("INVALID_ARGUMENT", "images 须为数组")
            arr = []
            for u in imgs:
                s = str(u or "").strip()
                if not s:
                    continue
                if not (s.startswith("http://") or s.startswith("https://")
                        or s.startswith("/")):
                    raise TemplateError(
                        "INVALID_ARGUMENT",
                        f"图片须为 http(s) URL 或站内绝对路径：{s!r}")
                arr.append(s)
            if len(arr) > 12:
                raise TemplateError("INVALID_ARGUMENT", "图片数量超过 12")
            out["images"] = arr
        if "components" in it:
            comps = it["components"]
            if not isinstance(comps, list):
                raise TemplateError("INVALID_ARGUMENT", "components 须为数组")
            arr = []
            for c in comps:
                if not isinstance(c, dict):
                    raise TemplateError("INVALID_ARGUMENT", "组成项须为对象")
                code = str(c.get("product_code") or "").strip()
                if not code:
                    raise TemplateError("INVALID_ARGUMENT", "组成项缺 product_code")
                try:
                    q = int(c.get("qty"))
                except (TypeError, ValueError) as exc:
                    raise TemplateError("INVALID_ARGUMENT", "组成数量须为正整数") from exc
                if q <= 0:
                    raise TemplateError("INVALID_ARGUMENT", "组成数量须 > 0")
                arr.append({"product_code": code, "qty": q})
            if len(arr) > 50:
                raise TemplateError("INVALID_ARGUMENT", "组成项超过 50")
            out["components"] = arr
        if not out:
            raise TemplateError("INVALID_ARGUMENT", "内容变更无可写字段")
        return out

    def _apply_content(self, change: dict[str, Any], master: Any,
                       decided_by: str) -> list[dict[str, Any]]:
        results = []
        for it in change["items"]:
            snap = master.find_by_code("product", it["product_code"])
            if snap is None:
                raise TemplateError("NOT_FOUND",
                                    f"商品未建档：{it['product_code']}")
            changes = {k: it[k] for k in
                       ("name", "description", "specs", "variants", "images",
                        "components")
                       if k in it}
            req = master.update_entity(snap["entity_id"], changes,
                                       requested_by=f"merchant:{decided_by}")
            master.confirm_request(req["request_id"], decided_by=decided_by)
            results.append({"product_code": it["product_code"],
                            "fields": sorted(changes),
                            "reviewed_by": decided_by})
        return results
