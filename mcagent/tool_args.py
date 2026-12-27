"""LLM 工具参数解析与校验辅助（自 main.py 拆出，行为不变）。"""

from __future__ import annotations

import json
import math
from typing import Any


def _parse_tool_args(raw: Any, label: str = "args") -> tuple[dict[str, Any], str]:
    if raw is None:
        return {}, ""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}, ""
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            return {}, f"拒绝：{label} 不是合法 JSON 对象"
    if not isinstance(raw, dict):
        return {}, f"拒绝：{label} 必须是 JSON 对象（键值对）"
    return raw, ""


def _check_tool_arg_keys(args: dict[str, Any], allowed: tuple[str, ...]) -> str:
    extra = [str(key) for key in args if key not in allowed]
    if not extra:
        return ""
    allowed_text = "、".join(allowed) if allowed else "无"
    return f"拒绝：未知参数 {'、'.join(extra)}（可用参数：{allowed_text}）"


def _tool_number_arg(
    args: dict[str, Any], key: str, *, required: bool = True, default: float = 0.0
) -> tuple[float | None, str]:
    if key not in args or args[key] is None:
        if required:
            return None, f"拒绝：缺少必需参数 {key}"
        return float(default), ""
    value = args[key]
    if isinstance(value, bool):
        return None, f"拒绝：参数 {key} 必须是数字"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, f"拒绝：参数 {key} 必须是数字"
    if not math.isfinite(number):
        return None, f"拒绝：参数 {key} 必须是有限数字"
    return number, ""


def _tool_int_arg(
    args: dict[str, Any],
    key: str,
    *,
    required: bool = True,
    default: int = 0,
    minimum: int | None = None,
) -> tuple[int | None, str]:
    number, err = _tool_number_arg(args, key, required=required, default=float(default))
    if err:
        return None, err
    assert number is not None
    if number != int(number):
        return None, f"拒绝：参数 {key} 必须是整数"
    value = int(number)
    if minimum is not None and value < minimum:
        return None, f"拒绝：参数 {key} 不能小于 {minimum}"
    return value, ""


def _tool_bool_arg(args: dict[str, Any], key: str, *, default: bool = False) -> tuple[bool, str]:
    if key not in args or args[key] is None:
        return bool(default), ""
    value = args[key]
    if isinstance(value, bool):
        return value, ""
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True, ""
        if norm in {"false", "0", "no", "off"}:
            return False, ""
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value), ""
    return False, f"拒绝：参数 {key} 必须是布尔值（true/false）"


def _tool_str_arg(
    args: dict[str, Any], key: str, *, required: bool = True, default: str = ""
) -> tuple[str | None, str]:
    if key not in args or args[key] is None:
        if required:
            return None, f"拒绝：缺少必需参数 {key}"
        return str(default), ""
    value = args[key]
    if isinstance(value, (dict, list, tuple, set)):
        return None, f"拒绝：参数 {key} 必须是字符串"
    text = str(value).strip()
    if required and not text:
        return None, f"拒绝：缺少必需参数 {key}"
    return text, ""


def _tool_xyz_arg(args: dict[str, Any]) -> tuple[tuple[float, float, float] | None, str]:
    x, err = _tool_number_arg(args, "x")
    if err:
        return None, err
    y, err = _tool_number_arg(args, "y")
    if err:
        return None, err
    z, err = _tool_number_arg(args, "z")
    if err:
        return None, err
    assert x is not None and y is not None and z is not None
    return (x, y, z), ""
