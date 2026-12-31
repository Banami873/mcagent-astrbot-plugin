"""中文行为名、状态名与工具名：给模型和玩家看的话里不出现内部任务名与英文枚举。"""

from __future__ import annotations

from typing import Any

TASK_LABELS = {
    "terrain.flatten": "整平",
    "woodcut.gather": "砍树",
    "mine.collect": "采集",
    "build.structure": "建造",
    "build.design": "按图建造",
    "place.station": "放置工作站",
    "craft.item": "合成",
    "ensure.item": "备料",
    "smelt.item": "熔炼",
    "farm.harvest": "收割",
    "inventory.unload": "卸货",
    "move.to": "走过去",
    "item.give": "送东西",
    "storage.deposit": "存放物品",
    "storage.withdraw": "取物品",
    "storage.organize": "整理仓储",
    "breed.animals": "繁殖动物",
    "shear.sheep": "剪羊毛",
}

STATUS_LABELS = {
    "pending": "等待中",
    "queued": "排队中",
    "active": "进行中",
    "running": "进行中",
    "paused": "已暂停",
    "completed": "已完成",
    "failed": "失败",
    "stopped": "已叫停",
    "rejected": "被拒绝",
    "missing_skill": "缺少能力",
    "skipped": "已跳过",
    "unknown_result": "结果未知",
    "blocked": "条件不满足",
    "suspended": "被抢占暂停",
    "cancelled": "已取消",
    "succeeded": "已完成",
    "unknown": "结果未知",
}

TOOL_LABELS = {"pickaxe": "镐子", "axe": "斧头", "shovel": "铲子"}


def task_label(task: Any) -> str:
    name = str(task or "").strip()
    if name.startswith("task:"):
        name = name[5:].strip().split(" ", 1)[0]
    if not name:
        return "这件事"
    return TASK_LABELS.get(name, name)


def status_label(status: Any) -> str:
    text = str(status or "").strip().lower()
    if not text:
        return "未知"
    return STATUS_LABELS.get(text, text)


def tool_label(kind: Any) -> str:
    return TOOL_LABELS.get(str(kind or "").strip().lower(), "合适的工具")
