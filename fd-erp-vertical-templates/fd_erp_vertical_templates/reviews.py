"""商品评价（change storefront-social-proof）。

匿名买家提交评分(1-5)+可选文字；自动通过（测试环境），商家可删除。展示平均分与列表。
存储：data_dir/reviews-<tenant>.json（flock 读改写）。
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


class ReviewBook:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"reviews-{tenant_id}.json"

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

    def add(self, product_code: str, rating: Any, text: str = "",
            image: str = "", images: list[str] | None = None) -> dict[str, Any]:
        code = str(product_code or "").strip()
        if not code:
            raise TemplateError("INVALID_ARGUMENT", "评价缺商品编码")
        try:
            r = int(rating)
        except (TypeError, ValueError) as exc:
            raise TemplateError("INVALID_ARGUMENT", f"评分非法：{rating!r}") from exc
        if r < 1 or r > 5:
            raise TemplateError("INVALID_ARGUMENT", "评分须为 1-5")
        body = str(text or "").strip()[:500]
        raw_imgs = list(images or [])
        if image and not raw_imgs:
            raw_imgs = [image]
        out_imgs = []
        for u in raw_imgs:
            s2 = str(u or "").strip()[:500]
            if not s2:
                continue
            if not (s2.startswith("http://") or s2.startswith("https://")
                    or s2.startswith("/")):
                raise TemplateError("INVALID_ARGUMENT", "评价图片须为 http(s) URL 或站内路径")
            out_imgs.append(s2)
        if len(out_imgs) > 3:
            raise TemplateError("INVALID_ARGUMENT", "评价图片最多 3 张")
        rec = {"id": "RV-" + uuid.uuid4().hex[:10].upper(), "product_code": code,
               "rating": r, "text": body, "status": "pending",
               "images": out_imgs, "image": (out_imgs[0] if out_imgs else None),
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

    def summary(self, product_code: str) -> dict[str, Any]:
        rows = self.list(product_code, status="approved")
        if not rows:
            return {"avg": None, "count": 0}
        avg = round(sum(int(r.get("rating") or 0) for r in rows) / len(rows), 2)
        return {"avg": avg, "count": len(rows)}

    def set_status(self, review_id: str, status: str) -> dict[str, Any]:
        if status not in ("approved", "rejected", "pending"):
            raise TemplateError("INVALID_ARGUMENT", f"评价状态非法：{status}")
        with self._locked() as rows:
            hit = next((r for r in rows if r.get("id") == review_id), None)
            if hit is None:
                raise TemplateError("NOT_FOUND", f"评价不存在：{review_id}")
            hit["status"] = status
            self._write(rows)
            return hit

    def reply(self, review_id: str, text: str) -> dict[str, Any]:
        body = str(text or "").strip()[:500]
        if not body:
            raise TemplateError("INVALID_ARGUMENT", "回复内容不能为空")
        with self._locked() as rows:
            hit = next((r for r in rows if r.get("id") == review_id), None)
            if hit is None:
                raise TemplateError("NOT_FOUND", f"评价不存在：{review_id}")
            hit["merchant_reply"] = body
            self._write(rows)
            return hit

    def delete(self, review_id: str) -> bool:
        with self._locked() as rows:
            before = len(rows)
            rows[:] = [r for r in rows if r.get("id") != review_id]
            self._write(rows)
            return len(rows) != before
