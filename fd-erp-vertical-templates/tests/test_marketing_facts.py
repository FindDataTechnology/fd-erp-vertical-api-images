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
