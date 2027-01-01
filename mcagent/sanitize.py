"""模型可见工具返回清洗：失败文案翻译与工程字段剔除。

对外只给玩家能听懂的失败类别和一句话；异常原文与内部细节只进日志/审计。
词表与过滤字段都来自 ``config.sanitize``（配置缺失时退回 ``config`` 里的默认词表）。
"""

from __future__ import annotations

from typing import Any

from .config import (
    DEFAULT_DROP_DATA_FIELDS,
    DEFAULT_FAILURE_CATEGORIES,
    DEFAULT_GENERIC_REASON_TEXT,
    DEFAULT_REASON_LABELS,
)


def _sanitize_config(config: Any) -> Any:
    return getattr(config, "sanitize", None) if config is not None else None


def translate_reason(reason: Any, config: Any = None, *, strict: bool = False) -> str:
    """把失败原因代码翻成对外文案。

    ``strict=True`` 时未命中的原因（包括中文原文）一律走通用对外句，不回退原值；
    默认保留中文透传，兼容通知/目标里已有的中文原因。
    """

    scfg = _sanitize_config(config)
    labels = getattr(scfg, "reason_labels", None) or DEFAULT_REASON_LABELS
    generic = str(getattr(scfg, "generic_reason_text", "") or DEFAULT_GENERIC_REASON_TEXT)
    text = str(reason or "").strip()
    if not text:
        return generic
    key = text.lower()
    if key in labels:
        return labels[key]
    if key.startswith("move_"):
        tail = key[5:]
        tail_label = labels.get(tail)
        if tail_label:
            return f"移动失败（{tail_label}）"
        return generic if strict else f"移动失败（{tail}）"
    if not strict and any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    return generic


def failure_text(category: Any, config: Any = None, *, prefix: str = "没做成") -> str:
    """按配置的失败类别生成对外句：``前缀：类别，对外话``。"""

    scfg = _sanitize_config(config)
    categories = getattr(scfg, "failure_categories", None) or DEFAULT_FAILURE_CATEGORIES
    key = str(category or "").strip().lower()
    entry = categories.get(key) or categories.get("unknown") or DEFAULT_FAILURE_CATEGORIES["unknown"]
    label = str(entry.get("label") or "").strip()
    text = str(entry.get("text") or "").strip()
    if label and text:
        return f"{prefix}：{label}，{text}"
    return f"{prefix}：{text or label or '没做成。'}"


def drop_data_fields(config: Any = None) -> set[str]:
    scfg = _sanitize_config(config)
    fields = getattr(scfg, "drop_data_fields", None)
    if fields is None:
        fields = DEFAULT_DROP_DATA_FIELDS
    return {str(item).strip() for item in fields if str(item).strip()}


def strip_engineering_fields(value: Any, drop: set[str]) -> Any:
    """递归剔除回执 data 里的工程字段；window_id 等必需令牌不在过滤集合内。"""

    if isinstance(value, dict):
        return {
            key: strip_engineering_fields(item, drop)
            for key, item in value.items()
            if str(key) not in drop
        }
    if isinstance(value, list):
        return [strip_engineering_fields(item, drop) for item in value]
    return value
