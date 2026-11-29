"""店面装修模型（change merchant-storefront-theming）。

一份主题声明 = 预设 + 白名单令牌覆盖。这里只做**纯计算**：不读 env、不碰文件、不拼 CSS。

两条硬纪律（spec `storefront-theming`）：

1. **装不坏**：格式非法或对比度不足的令牌一律丢弃并记 `rejected`，回落预设默认；
   输出永远是一套可读的已解析令牌。页面渲染只消费这个结果，不再二次合并。
2. **结构上不可注入**：颜色只认 `#rrggbb`，字体/密度是枚举查表——商家字符串
   永远不会进入样式表。调用方拿到的已是常量集。
"""
from __future__ import annotations

import re
from typing import Any

DEFAULT_PRESET = "wholesale"

#: 预设标识是公开契约（租户清单里写着），改名即破坏。
PRESETS: dict[str, dict[str, str]] = {
    "wholesale": {
        "paper": "#f4efe3", "ink": "#1f1a16", "accent": "#8e2b24",
        "font": "serif", "density": "comfortable",
    },
    "corner-shop": {
        "paper": "#fdf6ec", "ink": "#2b2118", "accent": "#b4442c",
        "font": "sans", "density": "compact",
    },
    "market": {
        "paper": "#f3ecd8", "ink": "#22301f", "accent": "#2f4a36",
        "font": "serif", "density": "comfortable",
    },
}

PRESET_IDS: tuple[str, ...] = tuple(PRESETS)

#: 令牌键白名单。颜色确定性顺序参与对比度校验（后设的令牌先被回退）。
COLOR_KEYS: tuple[str, ...] = ("paper", "ink", "accent")
ENUM_KEYS: tuple[str, ...] = ("font", "density")
FONTS: tuple[str, ...] = ("serif", "sans", "mono")
DENSITIES: tuple[str, ...] = ("comfortable", "compact")
TOKEN_KEYS: tuple[str, ...] = COLOR_KEYS + ENUM_KEYS

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

#: WCAG AA 正文标准。
MIN_CONTRAST = 4.5


def _luminance(color: str) -> float:
    h = color.lstrip("#")
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]

    def linear(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(c) for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    """两色的 WCAG 对比度（1–21）。输入须为已校验的 `#rrggbb`。"""
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _readable(tokens: dict[str, str]) -> bool:
    """已解析令牌是否满足可读性下限：正文对纸、强调色上的文字（取纸/白中更差者）。"""
    ink_paper = contrast_ratio(tokens["ink"], tokens["paper"])
    on_accent = min(contrast_ratio(tokens["paper"], tokens["accent"]),
                    contrast_ratio("#ffffff", tokens["accent"]))
    return ink_paper >= MIN_CONTRAST and on_accent >= MIN_CONTRAST


def parse_theme(raw: Any) -> dict[str, Any]:
    """把租户声明解析成「预设默认 ⊕ 通过校验的覆盖」。

    返回::

        {"preset": "wholesale",
         "declared": True,                 # 是否声明过（False=用系统默认）
         "tokens": {paper, ink, accent, font, density},   # 最终生效值
         "rejected": [{"key": ..., "value": ..., "reason": ...}],
         "errors": [str]}                 # 致命声明错误（未知预设/形状不对）

    坏**令牌**只丢弃不致命；坏**预设**记 errors，由调用方决定拒绝开张（清单闸）
    或降级渲染（运行时）。
    """
    if raw is None or raw == "" or raw == {}:
        return {"preset": DEFAULT_PRESET, "declared": False,
                "tokens": dict(PRESETS[DEFAULT_PRESET]),
                "rejected": [], "errors": []}
    if not isinstance(raw, dict):
        return {"preset": DEFAULT_PRESET, "declared": True,
                "tokens": dict(PRESETS[DEFAULT_PRESET]),
                "rejected": [], "errors": ["theme 须为对象"]}

    errors: list[str] = []
    rejected: list[dict[str, Any]] = []
    preset = raw.get("preset") or DEFAULT_PRESET
    if preset not in PRESETS:
        errors.append(f"未知预设 {preset!r}；可用：{list(PRESET_IDS)}")
        preset = DEFAULT_PRESET

    tokens = dict(PRESETS[preset])
    overrides = raw.get("tokens") or {}
    if not isinstance(overrides, dict):
        errors.append("tokens 须为对象")
        overrides = {}

    for key, value in overrides.items():
        if key not in TOKEN_KEYS:
            rejected.append({"key": key, "value": value, "reason": "非白名单键"})
            continue
        if key in ("font", "density"):
            allowed = FONTS if key == "font" else DENSITIES
            if value not in allowed:
                rejected.append({"key": key, "value": value,
                                 "reason": f"须为 {list(allowed)} 之一"})
                continue
            tokens[key] = value
            continue
        # 颜色令牌：格式 → 逐项应用后可读性（不达标则回退这一项）
        if not isinstance(value, str) or not _HEX_RE.match(value):
            rejected.append({"key": key, "value": value,
                             "reason": "颜色须为 #rrggbb 六位十六进制"})
            continue
        candidate = dict(tokens)
        candidate[key] = value
        if not _readable(candidate):
            rejected.append({"key": key, "value": value,
                             "reason": f"对比度不足 {MIN_CONTRAST}:1（与预设组合后不可读）"})
            continue
        tokens = candidate

    return {"preset": preset, "declared": True, "tokens": tokens,
            "rejected": rejected, "errors": errors}


def theme_env(raw: str | None) -> dict[str, Any]:
    """部署 env 的字符串形态（JSON）→ 已解析主题。

    坏 JSON 不抛异常：如实记错误并回落默认预设——店面不能因为一次配置手抖整页失败。
    """
    if not raw or not str(raw).strip():
        return parse_theme(None)
    import json

    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        out = parse_theme(None)
        out["declared"] = True
        out["errors"] = [f"theme 不是合法 JSON：{exc}"]
        return out
    return parse_theme(body)


def validate_theme(raw: Any) -> list[str]:
    """清单闸口径：任何 errors 或 rejected 都算不合格（开张前必须改干净）。"""
    parsed = parse_theme(raw)
    problems = list(parsed["errors"])
    for item in parsed["rejected"]:
        problems.append(f"令牌 {item['key']}={item['value']!r} 不可用：{item['reason']}")
    return problems


# ---- 租户主题文件（change merchant-storefront-console D3/D4）----
# 控制台保存的主题落在租户数据目录：文件 > env > 默认为解析优先级。
# 写用 tmp + os.replace，读者永远看不到半份；坏文件由调用方回落并标注原因。

THEME_FILENAME = "storefront-theme.json"


def theme_file_path(data_dir: str) -> "pathlib.Path":
    import pathlib

    return pathlib.Path(data_dir) / THEME_FILENAME


def read_theme_file(data_dir: str) -> tuple[Any | None, str | None]:
    """读租户主题文件：返回 (声明, 错误原因)。不存在 ⇒ (None, None)。"""
    path = theme_file_path(data_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"主题文件不可读：{exc}"
    import json

    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"主题文件不是合法 JSON：{exc}"
    if not isinstance(body, dict):
        return None, "主题文件须为 JSON 对象"
    return body, None


def write_theme_file(data_dir: str, theme: dict[str, Any]) -> None:
    """原子写：先写 .tmp 再 os.replace（并发读者只看到旧值或新值）。"""
    import json
    import os
    import pathlib

    path = theme_file_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = pathlib.Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(theme, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def delete_theme_file(data_dir: str) -> bool:
    """删除租户主题文件（恢复部署 env / 默认预设）。不存在返回 False。"""
    path = theme_file_path(data_dir)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
