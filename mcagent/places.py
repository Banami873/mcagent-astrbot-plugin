"""已登记地点（places）的展示与合并。

地点有两类来源：
* 模组侧动态登记（``config/mcagent/places.json``，由 MC 内服主命令
  ``/mc place ...`` 或 LLM 工具 ``mc_place`` 写入，经 ``place.*`` RPC 读写）；
* 插件静态配置 ``player_client.places``（旧配置，只读保留）。

合并时同名以动态登记为准，静态配置仅作补充；不把逐块坐标清单交给模型，
这里只输出“地点名 + 坐标 + 维度 + 半径”等简短事实。
"""

from __future__ import annotations

from typing import Any

PLACE_SOURCE_LABELS = {
    "mc_command": "服主命令登记",
    "llm": "LLM 自行登记",
    "llm_tool": "LLM 自行登记",
    "rpc": "插件登记",
    "manual": "手工登记",
    "config": "插件配置（只读）",
}


def _num(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "?"
    rounded = round(number, 2)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def merge_places(dynamic: Any, static: Any) -> list[dict[str, Any]]:
    """动态地点在前（同名覆盖静态），静态配置地点去重后追加。"""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group, is_static in ((dynamic, False), (static, True)):
        if not isinstance(group, list):
            continue
        for item in group:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name in seen:
                continue
            entry = dict(item)
            entry["name"] = name
            if is_static:
                entry.setdefault("source", "config")
                entry["static"] = True
            merged.append(entry)
            seen.add(name)
    return merged


def place_line(place: dict[str, Any]) -> str:
    name = str(place.get("name") or "").strip()
    dim = str(place.get("dimension") or "minecraft:overworld")
    try:
        rng = int(place.get("range", 2))
    except (TypeError, ValueError):
        rng = 2
    source = str(place.get("source") or "")
    source_label = PLACE_SOURCE_LABELS.get(source, source or "未知来源")
    if place.get("static"):
        source_label = PLACE_SOURCE_LABELS["config"]
    try:
        stay = float(place.get("stay_seconds", 10.0))
    except (TypeError, ValueError):
        stay = 10.0
    return (
        f"- {name}：({_num(place.get('x'))}, {_num(place.get('y'))}, {_num(place.get('z'))})"
        f" 维度 {dim} 半径 {rng} 停留 {_num(stay)} 秒 来源 {source_label}"
    )


def format_places_for_llm(places: list[dict[str, Any]]) -> str:
    if not places:
        return "暂无已登记地点（服主可在 MC 用 /mc place set <名字> [x y z] 登记，或让你自行添加）。"
    lines = ["已登记地点（名字可直接作为 go/commission/任务参数里的 place）："]
    for place in places:
        lines.append(place_line(place))
    return "\n".join(lines)
