"""店面装修模型（change merchant-storefront-theming）。

判据：预设都过得去可读性下限；坏令牌只丢弃不致命；未知预设记错误并回落；
清单闸口径对 rejected 也判红；解析幂等。
"""
from __future__ import annotations

from fd_erp_vertical_templates.storefront_theme import (
    DEFAULT_PRESET, PRESETS, contrast_ratio, parse_theme, theme_env, validate_theme)


def test_every_preset_is_readable():
    for name, tokens in PRESETS.items():
        assert contrast_ratio(tokens["ink"], tokens["paper"]) >= 4.5, name
        on_accent = min(contrast_ratio(tokens["paper"], tokens["accent"]),
                        contrast_ratio("#ffffff", tokens["accent"]))
        assert on_accent >= 4.5, name


def test_undeclared_uses_default():
    out = parse_theme(None)
    assert out["preset"] == DEFAULT_PRESET
    assert out["declared"] is False
    assert out["tokens"] == PRESETS[DEFAULT_PRESET]
    assert out["rejected"] == [] and out["errors"] == []


def test_valid_override_applies():
    out = parse_theme({"preset": "corner-shop",
                       "tokens": {"font": "mono", "density": "comfortable"}})
    assert out["tokens"]["font"] == "mono"
    assert out["tokens"]["density"] == "comfortable"
    assert out["rejected"] == []


def test_bad_json_degrades_not_raises():
    out = theme_env("{not json")
    assert out["preset"] == DEFAULT_PRESET
    assert out["declared"] is True
    assert out["errors"]


def test_unknown_preset_errors_and_falls_back():
    out = parse_theme({"preset": "nope"})
    assert out["preset"] == DEFAULT_PRESET
    assert out["errors"] and "nope" in out["errors"][0]


def test_injection_and_contrast_tokens_rejected():
    out = parse_theme({"preset": "wholesale", "tokens": {
        "paper": "url(javascript:alert(1))", "ink": "#ffffff",
        "bogus": "x", "font": "Comic Sans"}})
    keys = {r["key"] for r in out["rejected"]}
    assert keys == {"paper", "ink", "bogus", "font"}
    assert out["tokens"]["paper"] == PRESETS["wholesale"]["paper"]
    assert out["tokens"]["font"] == PRESETS["wholesale"]["font"]


def test_valid_color_override_kept():
    out = parse_theme({"preset": "market", "tokens": {"paper": "#f6efdd"}})
    assert out["tokens"]["paper"] == "#f6efdd"
    assert out["rejected"] == []


def test_manifest_gate_rejects_any_rejected_token():
    assert validate_theme(None) == []
    problems = validate_theme({"preset": "wholesale", "tokens": {"accent": "#eeeeee"}})
    assert any("accent" in p for p in problems)


def test_parse_is_idempotent():
    raw = {"preset": "market", "tokens": {"accent": "#2f4a36"}}
    assert parse_theme(raw) == parse_theme(raw)
