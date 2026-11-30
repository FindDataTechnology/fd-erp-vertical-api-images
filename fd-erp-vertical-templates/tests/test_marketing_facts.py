"""营销事实适配器（wire-erp-fact-adapters）：只读、幂等、不吞错。"""
from __future__ import annotations

from fd_erp_vertical_templates import marketing_facts as mf


def test_chatwoot_pages_and_builds_idempotent_events():
    def transport(method, url, headers):
        assert headers["Authorization"] == "Bearer tok"
        if "page=1" in url:
            return 200, {"data": {"payload": [{
                "id": 42, "last_activity_at": "2026-11-30T10:00:00Z",
                "meta": {"channel": "Channel::WebWidget",
                         "assignee": {"id": 7}, "sender": {"id": 9}}}]}}
        return 200, {"data": {"payload": []}}

    r = mf.ChatwootClosedReader("https://desk.example", "tok", "1",
                                transport=transport)
    events = r.events(r.closed())
    assert len(events) == 1
    ev = events[0]
    assert ev["event_type"] == "marketing.desk.conversation_closed"
    assert ev["stable_id"] == "chatwoot:conversation:1:42:closed"
    assert ev["payload"]["conversation_ref"] == "1:42"
    assert ev["payload"]["closed_at"] == "2026-11-30T10:00:00Z"


class _ShopReader:
    def read_orders(self, since=None):
        return [
            {"id": "o1", "status": "paid", "amount": "250", "currency": "USD",
             "occurred_at": "2026-11-30T09:00:00Z"},
            {"id": "o2", "status": "pending", "amount": "80", "currency": "USD"},
        ]


def test_channel_filters_paid_only():
    r = mf.ChannelPaidReader("demo-shop", reader=_ShopReader())
    events = r.events(r.paid())
    assert len(events) == 1
    assert events[0]["stable_id"] == "shopify:order:demo-shop:o1:paid"
    assert events[0]["payload"]["amount"] == "250"


def test_channel_accepts_shopify_uppercase_paid():
    """真实 Shopify 记录给 `PAID`（大写）；按小写比较是唯一能同时吃两种形态的口径。"""
    class _Upper:
        def read_orders(self, since=None):
            return [{"id": "gid://shopify/Order/1", "status": "PAID",
                     "amount": "2629.95", "currency": "USD",
                     "occurred_at": "2026-11-24T14:43:40Z"}]

    events = mf.ChannelPaidReader("s", reader=_Upper()).events(
        mf.ChannelPaidReader("s", reader=_Upper()).paid())
    assert len(events) == 1
    assert events[0]["payload"]["amount"] == "2629.95"


class _Kernel:
    def __init__(self):
        self.calls = []
        self.dups = set()

    def ingest_event(self, event_type, stable_id, occurred_at, payload,
                     source_ref=None):
        self.calls.append(stable_id)
        if stable_id in self.dups:
            return {"duplicate": True}
        self.dups.add(stable_id)
        if stable_id.endswith("bad"):
            raise RuntimeError("boom")
        return {"duplicate": False}


def test_ingest_counts_duplicates_and_errors():
    k = _Kernel()
    events = [
        {"event_type": "t", "stable_id": "a", "occurred_at": "", "payload": {},
         "source_ref": ""},
        {"event_type": "t", "stable_id": "a", "occurred_at": "", "payload": {},
         "source_ref": ""},
        {"event_type": "t", "stable_id": "bad", "occurred_at": "", "payload": {},
         "source_ref": ""},
    ]
    out = mf.ingest(k, events)
    assert out["written"] == 1 and out["duplicates"] == 1
    assert out["errors"] and out["errors"][0]["stable_id"] == "bad"


class _ReadKernel:
    """只实现读取面：按 event_type 回预置计数与最新一条。"""

    def __init__(self, rows=None, fail=()):
        self.rows = rows or {}
        self.fail = set(fail)

    def query_events(self, event_type=None, lane=None, status=None,
                     producer=None, limit=100, after_event_id=0):
        if event_type in self.fail:
            raise RuntimeError("kernel down")
        # 读数只算 accepted：冲正过的事实不进计数（与内核 status 过滤同口径）。
        assert status == "accepted", status
        total, last = self.rows.get(event_type, (0, None))
        rows = [{"event_id": i + 1, "occurred_at": last} for i in range(total)]
        return {"data": rows,
                "completeness": {"declared_total": total, "watermark": total,
                                 "truncated": False}}


def _probes(tmp_path, state):
    import json
    p = tmp_path / "chain-probes.json"
    p.write_text(json.dumps({"probes": [
        {"reader": {"name": "fd-chatwoot-facts"}, "state": state},
    ]}), encoding="utf-8")
    return p


def test_readout_reports_count_last_write_and_reader_state(tmp_path):
    k = _ReadKernel({"marketing.desk.conversation_closed": (2, "2026-11-30T10:00:00Z")})
    out = mf.fact_readout(k, _probes(tmp_path, "electrified"))
    desk = out["marketing.desk.conversation_closed"]
    assert desk["count"] == 2
    assert desk["last_write"] == "2026-11-30T10:00:00Z"
    assert desk["reader_state"] == "electrified"
    # 未登记的读者：如实 unregistered，不填成 electrified
    assert out["marketing.channel.order_paid"]["reader_state"] == "unregistered"
    assert out["marketing.channel.order_paid"]["count"] == 0
    assert out["marketing.channel.order_paid"]["last_write"] is None


def test_readout_marks_probe_only_and_missing_ledger(tmp_path):
    k = _ReadKernel()
    out = mf.fact_readout(k, _probes(tmp_path, "probe_only"))
    assert out["marketing.desk.conversation_closed"]["reader_state"] == "probe_only"
    missing = mf.fact_readout(k, tmp_path / "nope.json")
    assert missing["marketing.desk.conversation_closed"]["reader_state"] == "missing"


def test_readout_records_kernel_error_instead_of_zero(tmp_path):
    k = _ReadKernel(fail={"marketing.desk.conversation_closed"})
    out = mf.fact_readout(k, _probes(tmp_path, "electrified"))
    desk = out["marketing.desk.conversation_closed"]
    assert desk["count"] is None and desk["last_write"] is None
    assert "kernel down" in desk["error"]


def test_readout_does_not_count_reversal_events(tmp_path):
    """冲正事件也是 accepted，但它是「撤销」不是新事实：计数只算现存事实。"""
    class _K:
        def query_events(self, **kw):
            return {"data": [
                {"event_id": 2, "occurred_at": "2026-11-24T14:00:00Z",
                 "stable_id": "old"},
                {"event_id": 22, "occurred_at": "2026-11-24T14:43:40Z",
                 "stable_id": "rev", "reversal_of": "old"},
            ], "completeness": {"declared_total": 2, "watermark": 22,
                                "truncated": False}}

    out = mf.fact_readout(_K(), tmp_path / "none.json")
    assert out["marketing.channel.order_paid"]["count"] == 1
    assert out["marketing.channel.order_paid"]["last_write"] == "2026-11-24T14:00:00Z"
