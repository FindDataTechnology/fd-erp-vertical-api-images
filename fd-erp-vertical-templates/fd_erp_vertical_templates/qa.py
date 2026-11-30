"""商品问答（change storefront-qa-and-picklist）。

买家提问（待审）；商家批准/驳回并回答；公开只展示已通过问题与回答。data_dir/questions-<tenant>.json。
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .errors import TemplateError


class QaBook:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"questions-{tenant_id}.json"

    @contextmanager
    def _locked(self) -> Iterator[list[dict[str, Any]]]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._path.with_suffix(".lock")
        fh = open(lock, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                rows = json.loads(self._path.read_text(encoding="utf-8"))
                if not isinstance(rows, list):
                    rows = []
            except (FileNotFoundError, json.JSONDecodeError):
                rows = []
            yield rows
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _write(self, rows: list[dict[str, Any]]) -> None:
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)

    def add(self, product_code: str, question: str) -> dict[str, Any]:
        code = str(product_code or "").strip()
        q = str(question or "").strip()[:500]
        if not code or not q:
            raise TemplateError("INVALID_ARGUMENT", "提问须含商品与内容")
        rec = {"id": "QA-" + uuid.uuid4().hex[:10].upper(), "product_code": code,
               "question": q, "answer": "", "status": "pending",
               "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        with self._locked() as rows:
            rows.append(rec)
            self._write(rows)
        return rec

    def list(self, product_code: str | None = None,
             status: str | None = "approved") -> list[dict[str, Any]]:
        with self._locked() as rows:
            rows = [{**r, "status": r.get("status") or "approved"} for r in rows]
        if product_code:
            rows = [r for r in rows if r.get("product_code") == product_code]
        if status:
            rows = [r for r in rows if r.get("status") == status]
        return rows

    def set_status(self, qa_id: str, status: str) -> dict[str, Any]:
        if status not in ("approved", "rejected", "pending"):
            raise TemplateError("INVALID_ARGUMENT", f"状态非法：{status}")
        with self._locked() as rows:
            hit = next((r for r in rows if r.get("id") == qa_id), None)
            if hit is None:
                raise TemplateError("NOT_FOUND", f"问题不存在：{qa_id}")
            hit["status"] = status
            self._write(rows)
            return hit

    def answer(self, qa_id: str, answer: str) -> dict[str, Any]:
        body = str(answer or "").strip()[:1000]
        if not body:
            raise TemplateError("INVALID_ARGUMENT", "回答不能为空")
        with self._locked() as rows:
            hit = next((r for r in rows if r.get("id") == qa_id), None)
            if hit is None:
                raise TemplateError("NOT_FOUND", f"问题不存在：{qa_id}")
            hit["answer"] = body
            hit["status"] = "approved"
            self._write(rows)
            return hit
