"""营销事实生产适配器（change: wire-erp-fact-adapters）。

两个只读适配器，把外部载体读数幂等写入 ERP 事件层导入车道：
- Chatwoot 已关闭会话 → `marketing.desk.conversation_closed`
- Shopify 已付款订单 → `marketing.channel.order_paid`

纪律：不写载体侧、不读凭证进日志、不用时间戳做幂等键（对象 + 版本）。
没有真实凭据时 CLI 以退出码 2（未配置）结束，不伪造成功。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Any, Callable

#: transport: (method, url, headers) -> (status, body)
Transport = Callable[[str, str, dict[str, str]], "tuple[int, Any]"]

OK, BROKEN, UNCONFIGURED, UNREACHABLE = 0, 1, 2, 3


class FactError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _iso(value: Any) -> str:
    """载体时间可能是 Unix 秒或 ISO 字符串；内核 occurred_at 只收字符串。"""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return str(value or "")


def _httpx_transport(method: str, url: str,
                     headers: dict[str, str]) -> tuple[int, Any]:
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover
        raise FactError("NOT_WIRED", "httpx 未安装") from exc
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.request(method, url, headers=headers)
            return resp.status_code, resp.json()
    except Exception as exc:  # noqa: BLE001 — 网络层统一归不可达
        raise FactError("UNREACHABLE", f"{type(exc).__name__}: {exc}") from exc


class ChatwootClosedReader:
    """拉取 resolved 会话（只读）。token 只在请求头，不进日志。"""

    def __init__(self, base_url: str, token: str, account_id: str,
                 *, transport: Transport | None = None):
        self._base = str(base_url or "").rstrip("/")
        self._token = str(token or "")
        self._account = str(account_id or "")
        self._send = transport or _httpx_transport
        if not (self._base and self._token and self._account):
            raise FactError("UNCONFIGURED",
                            "Chatwoot 需 base_url/token/account_id")

    def closed(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            url = (f"{self._base}/api/v1/accounts/{self._account}/conversations"
                   f"?status=resolved&page={page}")
            status, body = self._send("GET", url,
                                      {"Authorization": f"Bearer {self._token}",
                                       "Accept": "application/json"})
            if status != 200 or not isinstance(body, dict):
                raise FactError("BROKEN",
                                f"Chatwoot 返回 {status}（页 {page}）")
            payload = (body.get("data") or {}).get("payload")
            if not payload:
                break
            for item in payload:
                conv_id = str(item.get("id") or "")
                if not conv_id:
                    continue
                meta = item.get("meta") or {}
                rows.append({
                    "conversation_ref": f"{self._account}:{conv_id}",
                    "closed_at": _iso(item.get("last_activity_at")
                                      or item.get("created_at")),
                    "channel": str(meta.get("channel") or ""),
                    "assignee_ref": str((meta.get("assignee") or {}).get("id") or ""),
                    "contact_ref": str((meta.get("sender") or {}).get("id") or ""),
                })
        return rows

    def events(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{
            "event_type": "marketing.desk.conversation_closed",
            "stable_id": f"chatwoot:conversation:{r['conversation_ref']}:closed",
            "occurred_at": r["closed_at"],
            "payload": {"conversation_ref": r["conversation_ref"],
                        "closed_at": r["closed_at"],
                        "channel": r["channel"],
                        "assignee_ref": r["assignee_ref"],
                        "contact_ref": r["contact_ref"]},
            "source_ref": f"chatwoot:{r['conversation_ref']}",
        } for r in rows]


class ChannelPaidReader:
    """Shopify 已付款订单 → 渠道付款事实（只读）。"""

    def __init__(self, store: str, *, reader: Any):
        self._store = str(store or "").strip()
        self._reader = reader
        if not self._store:
            raise FactError("UNCONFIGURED", "渠道适配器需 store")

    def paid(self, since: str | None = None) -> list[dict[str, Any]]:
        rows = self._reader.read_orders(since=since) if since else \
            self._reader.read_orders()
        out = []
        for r in rows:
            payload = r.get("raw") or r
            # Shopify 给的是 `PAID`（大写枚举）；大小写不能拿来判付款事实。
            status = str(r.get("status") or payload.get("financial_status")
                         or payload.get("displayFinancialStatus") or "").lower()
            if status != "paid":
                continue
            order_id = str(r.get("id") or payload.get("id") or "")
            if not order_id:
                continue
            out.append({
                "order_ref": f"{self._store}:{order_id}",
                "paid_at": str(r.get("occurred_at") or payload.get("processed_at")
                               or ""),
                "amount": str(r.get("amount") or payload.get("total_price") or ""),
                "currency": str(r.get("currency") or payload.get("currency") or ""),
                "channel": "shopify",
            })
        return out

    def events(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{
            "event_type": "marketing.channel.order_paid",
            "stable_id": f"shopify:order:{r['order_ref']}:paid",
            "occurred_at": r["paid_at"],
            "payload": {"order_ref": r["order_ref"], "paid_at": r["paid_at"],
                        "amount": r["amount"], "currency": r["currency"],
                        "channel": r["channel"]},
            "source_ref": f"connector:shopify_admin.orders:{r['order_ref']}",
        } for r in rows]


#: 事件类型 → 定时读者名（chain-probes.json 的 reader.name）。读数是派生面：
#: 「有代码」不算，「有读者且通电」才算——这里只如实并列两件事，不合成健康分。
READER_FOR = {
    "marketing.desk.conversation_closed": "fd-chatwoot-facts",
    "marketing.channel.order_paid": "fd-channel-facts",
}


def _reader_state(probes_path: Any, name: str) -> str:
    import json
    from pathlib import Path
    path = Path(probes_path)
    if not path.is_file():
        return "missing"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 台账不可解析按「判不出」
        return "unreadable"
    hit = next((x for x in body.get("probes") or []
                if (x.get("reader") or {}).get("name") == name), None)
    return str(hit.get("state") or "unregistered") if hit else "unregistered"


def fact_readout(kernel: Any, probes_path: Any) -> dict[str, Any]:
    """派生读数：每个事实类型的「事件数 / 最后写入时刻 / 定时读者状态」。"""
    out: dict[str, Any] = {}
    for event_type, reader in READER_FOR.items():
        item: dict[str, Any] = {"reader": reader,
                                "reader_state": _reader_state(probes_path, reader),
                                "count": None, "last_write": None}
        try:
            # 只算 accepted：冲正过的事实仍是历史，但读数不该把它当现存事实。
            head = kernel.query_events(event_type=event_type, status="accepted",
                                       limit=1)
            comp = head.get("completeness") or {}
            item["count"] = int(comp.get("declared_total") or 0)
            if item["count"]:
                # 上限只取一条：用 watermark（该过滤下最大事件 id）回退一位拿最新那条，
                # 不靠「读全量再取末条」——事件多了就是假成功。
                tail = kernel.query_events(event_type=event_type, status="accepted",
                                           limit=1,
                                           after_event_id=max(int(comp.get("watermark") or 0) - 1, 0))
                rows = tail.get("data") or []
                if rows:
                    item["last_write"] = rows[-1].get("occurred_at")
        except Exception as exc:  # noqa: BLE001 — 读不到就如实标错误，不填零
            item["error"] = f"{type(exc).__name__}: {exc}"
        out[event_type] = item
    return out


def ingest(kernel: Any, events: list[dict[str, Any]]) -> dict[str, Any]:
    """逐条导入车道写入；返回计数与错误（不吞错）。"""
    written = duplicates = 0
    errors: list[dict[str, Any]] = []
    for ev in events:
        try:
            out = kernel.ingest_event(ev["event_type"], ev["stable_id"],
                                      ev["occurred_at"], ev["payload"],
                                      source_ref=ev["source_ref"])
            if out.get("duplicate"):
                duplicates += 1
            else:
                written += 1
        except Exception as exc:  # noqa: BLE001 — 协议边界
            errors.append({"stable_id": ev["stable_id"],
                           "code": str(getattr(exc, "code", type(exc).__name__)),
                           "message": str(getattr(exc, "message", exc))})
    return {"written": written, "duplicates": duplicates,
            "errors": errors, "total": len(events)}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    from pathlib import Path
    ap = argparse.ArgumentParser(description="营销事实生产适配器")
    ap.add_argument("kind", choices=["chatwoot", "channels", "status"])
    ap.add_argument("--since", default="")
    ap.add_argument("--probes", default=str(Path(__file__).resolve().parents[2]
                                            / "fd-infra-deploy" / "tools" / "chain-probes.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    from .kernel_client import McpKernelClient
    kernel = McpKernelClient(
        url=os.environ.get("ERP_KERNEL_URL") or "",
        tenant_id=os.environ.get("ERP_TENANT_ID", "default"),
        token=os.environ.get("ERP_KERNEL_TOKEN") or None)

    if a.kind == "status":
        # 普查读者：跑完即 0（读数自身带错误，不把业务达标塞进退出码）。
        print(json.dumps({"ok": True, "event_types": fact_readout(kernel, a.probes)},
                         ensure_ascii=False))
        return OK

    try:
        if a.kind == "chatwoot":
            reader = ChatwootClosedReader(
                os.environ.get("CHATWOOT_BASE_URL", ""),
                os.environ.get("CHATWOOT_API_TOKEN", ""),
                os.environ.get("CHATWOOT_ACCOUNT_ID", ""))
            events = reader.events(reader.closed())
        else:
            from .connectors.shopify import ShopifyStoreReader
            store = os.environ.get("CHANNEL_STORE", "")
            reader = ChannelPaidReader(
                store, reader=ShopifyStoreReader(store,
                                                 os.environ.get("CHANNEL_SHOP_DOMAIN", "")))
            events = reader.events(reader.paid(a.since or None))
    except FactError as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "message": exc.message}, ensure_ascii=False))
        return UNCONFIGURED if exc.code == "UNCONFIGURED" else (
            UNREACHABLE if exc.code == "UNREACHABLE" else BROKEN)

    if a.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "events": events},
                         ensure_ascii=False))
        return OK
    out = ingest(kernel, events)
    print(json.dumps({"ok": not out["errors"], **out}, ensure_ascii=False))
    return OK if not out["errors"] else BROKEN


if __name__ == "__main__":
    sys.exit(main())
