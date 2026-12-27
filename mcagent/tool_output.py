"""工具/命令结果文本格式化辅助（自 main.py 拆出，行为不变）。"""

from __future__ import annotations

import json
from typing import Any

from .autonomy import SILENT_TOKEN

TOOL_OUTPUT_LIMIT = 2000


def _clean(text: Any, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    text = text.replace("\x7f", "")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _format_command_result(result: Any) -> str:
    if isinstance(result, dict):
        executed = bool(result.get("executed"))
        output = _clean(str(result.get("output", "") or "")).strip()
        if executed:
            return "已执行：" + (output or "（无输出）")
        reason = output or _clean(str(result.get("reason", "") or "")) or "未知原因"
        return "执行失败：" + reason
    if isinstance(result, str) and result.strip():
        return _clean(result).strip()
    return "执行失败：模组返回了无法识别的结果"


def _autonomy_result_state(text: Any) -> tuple[bool, bool, str]:
    """把动作返回文本归为（成功, 中性, 失败说明）。"""

    body = str(text or "").strip()
    if not body:
        return False, False, "没有拿到执行结果"
    if "被叫停了" in body:
        return False, True, ""
    rejected_prefixes = (
        "没做成",
        "拒绝：",
        "拒绝:",
        "我现在不在线",
        "我现在死了",
        "当前执行后端不支持",
        "现在正忙",
        "受理结果未知",
        "没受理",
    )
    if body.startswith(rejected_prefixes) or "没做成" in body or "停下了" in body or "没受理" in body:
        return False, False, body[:160]
    return True, False, ""


def _is_silent_placeholder(text: Any) -> bool:
    body = str(text or "").strip().strip("`").strip().strip("'\"").strip()
    return body.upper() == SILENT_TOKEN


def _result_plain_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    getter = getattr(result, "get_plain_text", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            pass
    text = getattr(result, "text", "") or ""
    if text:
        return str(text).strip()
    chain = getattr(result, "chain", None)
    if isinstance(chain, (list, tuple)):
        parts = [str(getattr(item, "text", "") or "") for item in chain]
        return "".join(parts).strip()
    return ""


def _focus_json(ok: bool, error: str = "", message: str = "", **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": bool(ok)}
    if error:
        payload["error"] = error
    if message:
        payload["message"] = message
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)
