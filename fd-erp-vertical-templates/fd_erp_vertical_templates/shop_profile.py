"""店铺运营控制（change storefront-store-controls）：营业开关 + 公告。

data_dir/shop-profile-<tenant>.json {open: bool, announcement: str}。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .errors import TemplateError


class ShopProfile:
    def __init__(self, tenant_id: str, data_dir: str | Path):
        self._tenant = tenant_id
        self._path = Path(data_dir) / f"shop-profile-{tenant_id}.json"

    def get(self) -> dict[str, Any]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"open": True, "announcement": ""}
        except (OSError, json.JSONDecodeError) as exc:
            raise TemplateError("WORKFLOW_STATE", f"店铺资料不可读：{exc}") from exc
        return {"open": bool(doc.get("open", True)),
                "announcement": str(doc.get("announcement") or "")}

    def set(self, *, open: Any = None, announcement: Any = None) -> dict[str, Any]:
        cur = self.get()
        if open is not None:
            cur["open"] = bool(open)
        if announcement is not None:
            text = str(announcement or "").strip()
            if len(text) > 500:
                raise TemplateError("INVALID_ARGUMENT", "公告超过 500 字")
            cur["announcement"] = text
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self._path)
        return cur
