"""商家自管可售库存（change merchant-managed-stock）。

不接 ERP 仓库台账：商家直接给商品（或变体）设可售数量；下单时按行**原子预占**（fcntl 文件锁
做读改写），不足即拒，防超卖。取消回补。未跟踪的商品视为库存未知（读面 null，下单 unverified）。

存储：data_dir/stock-<tenant>.json，键 `code` 或 `code::variant`，值非负整数。
shortcut: flock 只在本机/单副本 PVC 上跨进程有效；多副本需共享锁。
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .errors import TemplateError


class _RedisLock:
    """最小 RESP 分布式锁（SET NX PX + DEL）。仅在 data_dir 为共享存储时有意义。"""

    def __init__(self, host: str, port: int, key: str, ttl_ms: int = 15000):
        self._addr = (host, port)
        self._key = key
        self._ttl = ttl_ms
        self._sock = None

    def _cmd(self, *parts: str) -> bytes:
        buf = f"*{len(parts)}\r\n".encode()
        for p in parts:
            b = str(p).encode()
            buf += f"${len(b)}\r\n".encode() + b + b"\r\n"
        self._sock.sendall(buf)  # type: ignore[union-attr]
        import socket as _s
        data = b""
        while not data.endswith(b"\r\n"):
            chunk = self._sock.recv(1024)  # type: ignore[union-attr]
            if not chunk:
                break
            data += chunk
        return data

    def __enter__(self):
        import socket as _s
        import time as _t
        import uuid as _u
        self._sock = _s.create_connection(self._addr, timeout=5)
        self._token = _u.uuid4().hex
        deadline = _t.monotonic() + 5
        while _t.monotonic() < deadline:
            if b"+OK" in self._cmd("SET", self._key, self._token, "NX", "PX", self._ttl):
                return self
            _t.sleep(0.05)
        raise TemplateError("WORKFLOW_STATE", "库存锁获取超时（Redis）")

    def __exit__(self, *exc):
        try:
            self._cmd("DEL", self._key)
        finally:
            if self._sock:
                self._sock.close()
                self._sock = None


def _key(code: str, variant_id: str | None = None) -> str:
    code = str(code or "").strip()
    vid = str(variant_id or "").strip()
    return f"{code}::{vid}" if vid else code


class StockStore:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"stock-{tenant_id}.json"
        self._history = Path(data_dir) / f"stock-history-{tenant_id}.jsonl"

    @contextmanager
    def _locked(self) -> Iterator[dict[str, int]]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        host = os.environ.get("REDIS_HOST")
        if host:
            with _RedisLock(host, int(os.environ.get("REDIS_PORT") or 6379),
                            f"stock-lock:{self._tenant}"):
                try:
                    data = json.loads(self._path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        data = {}
                except (FileNotFoundError, json.JSONDecodeError):
                    data = {}
                yield data
            return
        lock = self._path.with_suffix(".lock")
        fh = open(lock, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except (FileNotFoundError, json.JSONDecodeError):
                data = {}
            yield data
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _log(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        from datetime import datetime, timezone
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._history.parent.mkdir(parents=True, exist_ok=True)
        with self._history.open("a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps({"at": at, "tenant": self._tenant, **e},
                                    ensure_ascii=False) + "\n")

    def history(self, *, code: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        try:
            lines = self._history.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for ln in lines[-max(limit * 4, 100):]:
            try:
                e = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if code and not str(e.get("key", "")).startswith(code):
                continue
            out.append(e)
        return out[-limit:]

    def _write(self, data: dict[str, int]) -> None:
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)

    # ---- 读 ----
    def all(self) -> dict[str, int]:
        with self._locked() as data:
            return dict(data)

    def get(self, code: str, variant_id: str | None = None) -> int | None:
        with self._locked() as data:
            return data.get(_key(code, variant_id))

    # ---- 设/删 ----
    def set(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """设置或删除：item {code, variant_id?, qty}；qty 为 None/缺省 ⇒ 删除（转不跟踪）。"""
        with self._locked() as data:
            entries: list[dict[str, Any]] = []
            for it in items:
                code = str(it.get("code") or it.get("product_code") or "").strip()
                if not code:
                    raise TemplateError("INVALID_ARGUMENT", "库存项缺 code")
                key = _key(code, it.get("variant_id"))
                qty = it.get("qty")
                if qty in (None, ""):
                    data.pop(key, None)
                    entries.append({"kind": "set", "key": key, "qty": 0})
                    continue
                try:
                    n = int(qty)
                except (TypeError, ValueError) as exc:
                    raise TemplateError("INVALID_ARGUMENT",
                                        f"库存数量非法：{qty!r}") from exc
                if n < 0:
                    raise TemplateError("INVALID_ARGUMENT", "库存数量须 ≥ 0")
                data[key] = n
                entries.append({"kind": "set", "key": key, "qty": n})
            self._write(data)
            self._log(entries)
            return dict(data)

    # ---- 预占 / 回补 ----
    def reserve(self, lines: list[dict[str, Any]]) -> dict[str, Any]:
        """按行原子预占；只对已跟踪键扣减。任一跟踪键不足 ⇒ 整单不扣并抛错。"""
        need: dict[str, int] = {}
        for ln in lines:
            code = str(ln.get("product_code") or ln.get("code") or "").strip()
            if not code:
                continue
            qty = int(ln.get("qty") or 0)
            if qty <= 0:
                continue
            key = _key(code, ln.get("variant_id"))
            need[key] = need.get(key, 0) + qty
        with self._locked() as data:
            tracked = [k for k in need if k in data]
            for k in tracked:
                if need[k] > data[k]:
                    raise TemplateError(
                        "INVALID_ARGUMENT",
                        f"库存不足：{k} 可售 {data[k]}，需要 {need[k]}",
                        detail={"key": k, "available": data[k], "requested": need[k]})
            reserved = {}
            for k in tracked:
                data[k] -= need[k]
                reserved[k] = need[k]
            if reserved:
                self._write(data)
                self._log([{"kind": "reserve", "key": k, "delta": -n}
                           for k, n in reserved.items()])
        return {"reserved": reserved, "tracked": bool(tracked)}

    def release(self, reserved: dict[str, int]) -> None:
        """回补预占：只加回**当前仍跟踪**的键（未跟踪的不凭空造条目）。"""
        if not reserved:
            return
        with self._locked() as data:
            for k, n in reserved.items():
                if k in data:
                    data[k] = int(data[k]) + int(n)
            self._write(data)
            self._log([{"kind": "release", "key": k, "delta": int(n)}
                       for k, n in reserved.items() if k in data])
