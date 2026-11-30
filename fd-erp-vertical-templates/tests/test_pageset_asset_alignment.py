"""模板页面集资产的 key 必须与已上产客户端/服务端逐字一致。

为什么要有这道门：页面集 key 是**跨三仓的契约**——

    templates/<vertical>/pagesets/pack.json   （本仓：模板资产声明）
    paas/miniapp/src/pagesets/registry.ts     （客户端：页面、身份头、grants）
    fd-erp-vertical-api/.../pagesets.py       （服务端：/pagesets 载荷白名单）

三处任何一处不同名，后果都是**静默**的：模板装进客户工作区后那张卡片点不出
页面，或者页面在客户端根本不可见，而没有一条校验会红。2026-11-30 实测撞到：
`agriculture-traceability` 的资产还写着 `agriculture-traceability-ue` /
`home|list|detail`，而已上产的是 `agriculture.entry` / `home|records|batches`。

判据分两层：
1. 模板资产内部的 key 必须唯一且非空（本仓可判，永远跑）；
2. 兄弟仓在座时，每个 key 必须出现在客户端 registry 与服务端发布白名单里，
   并且 `pages` 必须是客户端该页面集页面路径的**子集**（模板声明的页面都得真存在）。
   兄弟仓不在座 → 如实 skip（CI 单仓 checkout 就是这样，不假绿）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FINDDATA = REPO.parent
TEMPLATES = REPO / "templates"

REGISTRY_TS = FINDDATA / "paas" / "miniapp" / "src" / "pagesets" / "registry.ts"
SERVER_PAGESETS = FINDDATA / "fd-erp-vertical-api" / "fd_erp_vertical_api" / "pagesets.py"


def _assets() -> list[tuple[str, dict]]:
    """所有声明了 pagesets 的模板资产（vertical, pack）。"""
    out: list[tuple[str, dict]] = []
    for path in sorted(TEMPLATES.glob("*/pagesets/pack.json")):
        pack = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(pack.get("pagesets"), list):
            out.append((path.parent.parent.name, pack))
    return out


def test_every_pageset_asset_declares_a_key_and_pages():
    """模板资产内部：key 非空唯一、pages 非空。任何时候都跑。"""
    assets = _assets()
    assert assets, "一个页面集资产都没找到——路径变了？"
    for vertical, pack in assets:
        keys: list[str] = []
        for i, ps in enumerate(pack["pagesets"]):
            key = str(ps.get("key") or "").strip()
            assert key, f"{vertical}: pagesets[{i}] 缺 key"
            assert isinstance(ps.get("pages"), list) and ps["pages"], (
                f"{vertical}: {key} 缺 pages")
            keys.append(key)
        assert len(keys) == len(set(keys)), f"{vertical}: 页面集 key 重复 {keys}"


def _client_registry() -> dict[str, list[str]]:
    """从 registry.ts 解析 key → 页面路径尾段（`pages/<ns>/<tail>` 的 tail）。"""
    text = REGISTRY_TS.read_text(encoding="utf-8")
    out: dict[str, list[str]] = {}
    for block in re.split(r"\n  \{\n", text):
        key = re.search(r'key: "([^"]+)"', block)
        if not key:
            continue
        paths = re.findall(r'path: "pages/[^/"]+/([^"]+)"', block)
        out[key.group(1)] = paths
    return out


def _server_published_keys() -> set[str]:
    text = SERVER_PAGESETS.read_text(encoding="utf-8")
    block = text.split("PUBLISHED_PAGESET_KEYS", 1)[1].split(")", 1)[0]
    return set(re.findall(r'"([a-z0-9.-]+)"', block))


def test_pageset_keys_match_the_shipped_client_and_server():
    """跨仓对齐：模板声明的 key 与页面必须在客户端 registry / 服务端白名单里。"""
    missing = [str(p) for p in (REGISTRY_TS, SERVER_PAGESETS) if not p.is_file()]
    if missing:
        pytest.skip("跨仓证据源不在位，无法核对：" + "、".join(missing))
    client = _client_registry()
    published = _server_published_keys()
    problems: list[str] = []
    for vertical, pack in _assets():
        for ps in pack["pagesets"]:
            key = str(ps["key"])
            if key not in client:
                problems.append(
                    f"{vertical}: 页集 key {key!r} 不在客户端 registry（"
                    f"{sorted(client)}）——装进客户工作区后卡片点不出页面")
                continue
            if key not in published:
                problems.append(
                    f"{vertical}: 页集 key {key!r} 不在服务端 PUBLISHED_PAGESET_KEYS（"
                    f"{sorted(published)}）——客户端永远收不到这条授权")
            unknown = [p for p in ps["pages"] if p not in client[key]]
            if unknown:
                problems.append(
                    f"{vertical}: {key} 声明了客户端没有的页面 {unknown}"
                    f"（客户端有 {client[key]}）")
    assert problems == [], "\n".join(problems)
