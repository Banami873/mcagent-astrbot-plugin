"""组合任务模板与缺料/缺工具自动补做规则。

模板由管理员预先定义、代码展开，模型不能编造模板名或步骤；补做规则只根据任务
结果里返回的结构化缺口（missing / material_request / required / station_*）插入
已注册任务的采集、合成或放置步骤，不绕过能力层的工具与授权检查。
"""

from __future__ import annotations

import copy
import math
import re
from typing import Any

from .labels import TASK_LABELS

MAX_REPAIR_ROUNDS = 4
MAX_REPAIR_STEPS_PER_ROUND = 4
MAX_SAME_FAILURE_RETRIES = 2
MAX_ITEM_COUNT = 64

WOOD_TYPES = (
    "oak", "spruce", "birch", "jungle", "acacia",
    "dark_oak", "mangrove", "cherry", "pale_oak",
)

TRANSIENT_REASONS = frozenset({"no_path", "move_timeout", "move_failed", "timeout", "stuck"})
STATION_REASONS = frozenset({"station_required", "station_not_found", "not_interactable"})
FATAL_REASONS = frozenset({
    "region_not_authorized", "place_not_authorized", "out_of_scope",
    "region_too_small", "region_too_large", "terrain_uneven", "unsafe_geometry",
    "blueprint_invalid", "blueprint_too_large", "blueprint_conflict",
    "site_not_clear", "world_not_observed", "not_at_target", "dead", "died",
    "disconnected", "protected_block", "wrong_item", "inventory_full",
    "verification_failed", "invalid_params", "item_not_found",
    "no_suitable_position", "target_not_found", "out_of_range",
    "block_missing", "invalid_support", "unsupported", "blocked", "failed",
})

_ITEM_RE = re.compile(r"^[a-z0-9_]+$")
_LOG_RE = re.compile(r"^(?:stripped_)?[a-z0-9_]+_(?:log|wood|stem|hyphae)$")
_TOOL_TYPES = ("pickaxe", "axe", "shovel")

# 缺料物品到采集任务方块名的映射（未列出的矿石/方块按同名挖掘）。
_ITEM_TO_BLOCK = {
    "cobblestone": "stone",
    "cobbled_deepslate": "deepslate",
    "coal": "coal_ore",
    "raw_iron": "iron_ore",
    "raw_gold": "gold_ore",
    "raw_copper": "copper_ore",
    "diamond": "diamond_ore",
    "redstone": "redstone_ore",
    "lapis_lazuli": "lapis_ore",
    "emerald": "emerald_ore",
    "quartz": "nether_quartz_ore",
    "clay_ball": "clay",
    "dirt": "dirt",
    "sand": "sand",
    "gravel": "gravel",
}
_COLLECTABLE_BLOCKS = frozenset({
    "stone", "deepslate", "cobblestone", "dirt", "grass_block", "sand", "red_sand",
    "gravel", "clay", "andesite", "diorite", "granite", "netherrack", "obsidian",
    "soul_sand", "soul_soil", "basalt", "blackstone", "end_stone", "snow", "ice",
})
_CRAFTABLE_NAMES = frozenset({
    "stick", "crafting_table", "furnace", "chest", "barrel", "torch", "door",
    "bucket", "shears", "bed", "bow", "arrow", "shield", "boat", "ladder",
})
_CRAFTABLE_SUFFIXES = (
    "_planks", "_pickaxe", "_axe", "_shovel", "_sword", "_hoe", "_door",
    "_trapdoor", "_fence", "_fence_gate", "_sign", "_boat", "_button",
    "_pressure_plate", "_stairs", "_slab", "_wall", "_bricks",
)
_IRON_TIER_BLOCKS = frozenset({
    "gold_ore", "deepslate_gold_ore", "redstone_ore", "deepslate_redstone_ore",
    "diamond_ore", "deepslate_diamond_ore", "emerald_ore", "deepslate_emerald_ore",
    "obsidian", "ancient_debris", "crying_obsidian", "nether_gold_ore",
})
_STONE_TIER_BLOCKS = frozenset({
    "iron_ore", "deepslate_iron_ore", "copper_ore", "deepslate_copper_ore",
    "lapis_ore", "deepslate_lapis_ore", "deepslate", "cobbled_deepslate",
})

_ITEM_TITLES = {
    "planks": "木板",
    "oak_planks": "橡木木板",
    "stick": "木棍",
    "crafting_table": "工作台",
    "furnace": "熔炉",
    "wooden_pickaxe": "木镐", "stone_pickaxe": "石镐", "iron_pickaxe": "铁镐",
    "wooden_axe": "木斧", "stone_axe": "石斧", "iron_axe": "铁斧",
    "wooden_shovel": "木铲", "stone_shovel": "石铲", "iron_shovel": "铁铲",
}

TEMPLATES: dict[str, dict[str, Any]] = {
    "iron_pickaxe": {
        "title": "做一把铁镐",
        "summary": "砍树备原木 → 合木板 → 合工作台 → 放下工作台 → 合木棍 → 合木镐 → 采石 → 合石镐 → 采铁矿 → 采煤 → 合熔炉 → 放下熔炉 → 烧铁 → 合铁镐",
        "params": {
            "region": {"required": True, "hint": "授权区域名（必填）"},
            "fuel": {"required": False, "hint": "熔炼燃料（可选，默认 coal）"},
        },
        "requires": ("woodcut.gather", "craft.item", "place.station", "mine.collect", "smelt.item"),
    },
    "cabin": {
        "title": "备料建小屋",
        "summary": "按尺寸估算原木和木板用量 → 砍树备原木 → 合木板 → 按尺寸搭小屋",
        "params": {
            "region": {"required": True, "hint": "授权区域名（必填）"},
            "width": {"required": False, "hint": "宽度（默认 5，1–15）"},
            "height": {"required": False, "hint": "高度（默认 3，1–12）"},
            "length": {"required": False, "hint": "长度（默认 5，1–15）"},
            "material": {"required": False, "hint": "木板种类（可选，默认 planks）"},
        },
        "requires": ("woodcut.gather", "craft.item", "build.structure"),
    },
}


def _bare(name: Any) -> str:
    return str(name or "").strip().lower().replace("minecraft:", "")


def _catalog_tasks(catalog: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if isinstance(catalog, dict):
        for name, item in catalog.items():
            out[str(name)] = item if isinstance(item, dict) else {}
    elif isinstance(catalog, list):
        for item in catalog:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = item
    return out


def templates_text() -> str:
    """任务目录里的组合模板概要（给模型看）。"""

    lines = ["可用组合模板（用 mc_task(action=template, template=模板名, params={...}) 启动）："]
    for name, meta in TEMPLATES.items():
        params = meta["params"]
        ptext = "，".join(f"{key}:{spec['hint']}" for key, spec in params.items())
        lines.append(f"- {name}（{meta['title']}）参数：{ptext}；步骤：{meta['summary']}")
    return "\n".join(lines)


def validate_template_params(name: str, params: Any) -> tuple[dict[str, Any] | None, str]:
    meta = TEMPLATES.get(str(name or "").strip())
    if meta is None:
        available = "、".join(TEMPLATES) or "无"
        return None, f"未定义模板 {name}（可用：{available}）"
    if params is None:
        raw: dict[str, Any] = {}
    elif isinstance(params, dict):
        raw = dict(params)
    else:
        return None, "模板参数必须是对象"
    allowed = set(meta["params"])
    extra = [str(key) for key in raw if key not in allowed]
    if extra:
        return None, f"模板 {name} 不支持参数 {'、'.join(extra)}（可用：{'、'.join(meta['params'])}）"
    region = raw.get("region")
    if isinstance(region, str):
        region = region.strip()
        if not region:
            return None, "模板缺少 region（授权区域名，必填）"
    elif isinstance(region, dict):
        if not region:
            return None, "模板缺少 region（授权区域名，必填）"
    else:
        return None, "模板缺少 region（授权区域名，必填）"
    if name == "iron_pickaxe":
        fuel = raw.get("fuel", "coal")
        if not isinstance(fuel, str) or not _ITEM_RE.match(fuel.strip()):
            return None, "fuel 必须是物品 ID（如 coal）"
        return {"region": region, "fuel": fuel.strip()}, ""
    width = raw.get("width", 5)
    height = raw.get("height", 3)
    length = raw.get("length", 5)
    for key, value, low, high in (
        ("width", width, 1, 15), ("height", height, 1, 12), ("length", length, 1, 15),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            return None, f"{key} 必须是整数"
        if value < low or value > high:
            return None, f"{key} 必须在 {low}–{high} 之间"
    material_raw = raw.get("material")
    if material_raw is None or (isinstance(material_raw, str) and not material_raw.strip()):
        material = "planks"
    elif isinstance(material_raw, str):
        text = material_raw.strip().lower()
        if text == "planks":
            material = "planks"
        elif text.endswith("_planks") and text[:-7] in WOOD_TYPES:
            material = text
        elif text in WOOD_TYPES:
            material = f"{text}_planks"
        else:
            return None, "material 必须是 planks 或有效木板种类（如 oak_planks）"
    else:
        return None, "material 必须是 planks 或有效木板种类（如 oak_planks）"
    return {
        "region": region, "width": width, "height": height, "length": length, "material": material,
    }, ""


def _step(task: str, title: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "task": task,
        "title": title,
        "params": copy.deepcopy(params),
        "status": "pending",
        "task_id": "",
        "reason": "",
        "started_at": None,
        "finished_at": None,
        "attempts": 0,
        "repair_rounds": 0,
        "failures": {},
    }


def expand_template(
    name: str, params: Any, catalog: Any = None
) -> tuple[list[dict[str, Any]] | None, str, str]:
    """校验参数与任务注册情况并展开模板步骤；返回（步骤, 目标描述, 错误原因）。"""

    meta = TEMPLATES.get(str(name or "").strip())
    if meta is None:
        _, err = validate_template_params(name, params)
        return None, "", err
    normalized, err = validate_template_params(name, params)
    if err:
        return None, "", err
    assert normalized is not None
    tasks = _catalog_tasks(catalog) if catalog is not None else None
    if tasks is not None:
        missing = [task for task in meta["requires"] if task not in tasks]
        if missing:
            return None, "", f"模板 {name} 需要的任务未注册：{'、'.join(missing)}"
    region = normalized["region"]
    if name == "iron_pickaxe":
        fuel = normalized["fuel"]
        steps = [
            _step("woodcut.gather", "砍树备原木", {"region": region, "count": 4}),
            _step("craft.item", "合木板", {"item": "planks", "count": _crafts_for("planks", 12), "region": region}),
            _step("craft.item", "合工作台", {"item": "crafting_table", "count": 1, "region": region}),
            _step("place.station", "放下工作台", {"region": region, "station": "crafting_table"}),
            _step("craft.item", "合木棍", {"item": "stick", "count": _crafts_for("stick", 4), "region": region}),
            _step("craft.item", "合木镐", {"item": "wooden_pickaxe", "count": 1, "region": region}),
            _step("mine.collect", "采石", {"region": region, "block": "stone", "count": 3}),
            _step("craft.item", "合石镐", {"item": "stone_pickaxe", "count": 1, "region": region}),
            _step("mine.collect", "采铁矿", {"region": region, "block": "iron_ore", "count": 3}),
            _step("mine.collect", "采煤", {"region": region, "block": "coal_ore", "count": 3}),
            _step("craft.item", "合熔炉", {"item": "furnace", "count": 1, "region": region}),
            _step("place.station", "放下熔炉", {"region": region, "station": "furnace"}),
            _step("smelt.item", "烧铁", {"region": region, "item": "raw_iron", "count": 3, "fuel": fuel}),
            _step("craft.item", "合铁镐", {"item": "iron_pickaxe", "count": 1, "region": region}),
        ]
        description = f"做一把铁镐（{meta['title']}）"
    else:
        width = normalized["width"]
        height = normalized["height"]
        length = normalized["length"]
        material = normalized["material"]
        # 按尺寸估算：四壁 + 屋顶的木板数，原木按每根 4 块木板折算。
        planks_est = width * length + max(0, 2 * (width + length) - 4) * height
        planks_est = max(1, planks_est)
        logs_est = min(MAX_ITEM_COUNT, max(1, int(math.ceil(planks_est / 4.0))))
        craft_count = _crafts_for(material, planks_est)
        steps = [
            _step(
                "woodcut.gather",
                f"砍树备原木（按尺寸估算约需原木 {logs_est}、木板 {planks_est}）",
                {"region": region, "count": logs_est},
            ),
            _step(
                "craft.item",
                "合木板",
                {"item": material, "count": craft_count, "region": region},
            ),
            _step(
                "build.structure",
                "按尺寸搭小屋",
                {
                    "region": region,
                    "shape": "room",
                    "width": width,
                    "height": height,
                    "length": length,
                    "material": material,
                },
            ),
        ]
        description = (
            f"备料建小屋（按尺寸估算约需原木 {logs_est}、木板 {planks_est}）"
        )
    if tasks is not None:
        for index, step in enumerate(steps, 1):
            item = tasks.get(step["task"])
            if item is None:
                continue
            known = item.get("params") if isinstance(item.get("params"), dict) else None
            if known is not None:
                unknown = [key for key in step["params"] if key not in known]
                if unknown:
                    return None, "", (
                        f"模板 {name} 第 {index} 步任务 {step['task']} 不支持参数 {'、'.join(unknown)}"
                    )
    return steps, description, ""


# ------------------------------------------------------------------ 自动补做规则


def missing_items(data: Any) -> list[dict[str, Any]]:
    """从任务结果数据中提取缺口清单（兼容 missing 与 material_request.items）。"""

    if not isinstance(data, dict):
        return []
    raw: list[Any] = []
    missing = data.get("missing")
    if isinstance(missing, list) and missing:
        raw = list(missing)
    else:
        material = data.get("material_request") if isinstance(data.get("material_request"), dict) else None
        items = material.get("items") if material else None
        if isinstance(items, list):
            raw = list(items)
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        item = _bare(entry.get("item"))
        if not item:
            accepts = entry.get("accepts") if isinstance(entry.get("accepts"), list) else []
            item = _bare(accepts[0]) if accepts else ""
        if not item:
            continue
        try:
            need = int(entry.get("need") or 0)
            have = int(entry.get("have") or 0)
            shortfall = entry.get("shortfall")
            shortfall_n = int(shortfall) if shortfall is not None else max(0, need - have)
        except (TypeError, ValueError):
            continue
        if shortfall_n <= 0:
            continue
        out.append({"item": item, "shortfall": shortfall_n})
    return out


def classify_failure(reason: Any, data: Any, step: Any = None) -> str:
    """把失败原因归类：material / tool / station / transient / fatal。"""

    text = str(reason or "").strip().lower()
    payload = data if isinstance(data, dict) else {}
    if text in TRANSIENT_REASONS:
        return "transient"
    if text in STATION_REASONS:
        return "station"
    if text == "no_tool" or payload.get("required"):
        return "tool"
    if text == "missing_materials" or missing_items(payload):
        return "material"
    if text in FATAL_REASONS:
        return "fatal"
    return "fatal"


def _is_log_item(name: str) -> bool:
    return name in ("log", "logs", "any_log") or bool(_LOG_RE.match(name))


def _is_craftable(name: str) -> bool:
    if name in _CRAFTABLE_NAMES:
        return True
    return any(name.endswith(suffix) for suffix in _CRAFTABLE_SUFFIXES)


def _craft_yield(item: str) -> int:
    """craft.item 的 count 是合成次数；木板与木棍每次产出 4 个，其余按 1 个算。"""

    name = _bare(item)
    if name == "planks" or name.endswith("_planks") or name == "stick":
        return 4
    return 1


def _crafts_for(item: str, need: int) -> int:
    need = max(1, int(need))
    per = _craft_yield(item)
    return max(1, min(MAX_ITEM_COUNT, int(math.ceil(need / float(per)))))


def _item_title(name: str) -> str:
    if name in _ITEM_TITLES:
        return _ITEM_TITLES[name]
    if name.endswith("_planks"):
        wood = name[:-7]
        return f"{wood} 木板"
    return name


def _region_params(region: Any) -> dict[str, Any]:
    return {"region": copy.deepcopy(region)} if region not in (None, "") else {}


def _item_step(item: str, count: int, region: Any) -> tuple[dict[str, Any] | None, str]:
    name = _bare(item)
    count = max(1, min(MAX_ITEM_COUNT, int(count)))
    if _is_log_item(name):
        if region in (None, ""):
            return None, "缺少区域，无法补做砍树"
        return _step(
            "woodcut.gather", f"补砍树备原木 ×{count}",
            {"region": copy.deepcopy(region), "count": count},
        ), ""
    if name in ("planks",) or name.endswith("_planks") or name in _CRAFTABLE_NAMES or _is_craftable(name):
        crafts = _crafts_for(name, count)
        produced = crafts * _craft_yield(name)
        params = {"item": "planks" if name == "planks" else name, "count": crafts}
        params.update(_region_params(region))
        return _step("craft.item", f"补合{_item_title(name)} ×{produced}", params), ""
    block = _ITEM_TO_BLOCK.get(name)
    if block is None and (name in _COLLECTABLE_BLOCKS or name.endswith("_ore")):
        block = name
    if block is not None:
        if region in (None, ""):
            return None, f"缺少区域，无法补采 {name}"
        return _step(
            "mine.collect", f"补采{_item_title(name)} ×{count}",
            {"region": copy.deepcopy(region), "block": block, "count": count},
        ), ""
    return None, f"不支持的补做物品 {name}"


def _order_key(step: dict[str, Any]) -> int:
    task = step["task"]
    if task == "woodcut.gather":
        return 0
    if task == "mine.collect":
        return 1
    if task == "craft.item":
        item = _bare(step["params"].get("item"))
        if item == "planks" or item.endswith("_planks"):
            return 2
        if item == "stick":
            return 3
        if item in ("crafting_table", "furnace"):
            return 4
        return 5
    if task == "place.station":
        return 6
    return 7


def _tool_tier(tool: str, block: str) -> str:
    if tool != "pickaxe":
        return "wooden"
    target = _bare(block)
    if target in _IRON_TIER_BLOCKS:
        return "iron"
    if target in _STONE_TIER_BLOCKS:
        return "stone"
    return "wooden"


def _tool_step(required: Any, data: dict[str, Any], step: dict[str, Any], region: Any) -> tuple[list[dict[str, Any]] | None, str]:
    raw = _bare(required)
    tool = raw if raw in _TOOL_TYPES else ""
    if not tool:
        for candidate in _TOOL_TYPES:
            if raw.endswith(f"_{candidate}"):
                tool = candidate
                break
    if not tool:
        return None, "缺少所需工具类型，补不出对应工具"
    params = step.get("params") if isinstance(step.get("params"), dict) else {}
    block = _bare(
        data.get("block") or params.get("block") or data.get("species") or params.get("species")
    )
    tier = _tool_tier(tool, block)
    item = f"{tier}_{tool}"
    craft_params: dict[str, Any] = {"item": item, "count": 1}
    craft_params.update(_region_params(region))
    return [_step("craft.item", f"补合{_item_title(item)}", craft_params)], ""


def _station_step(reason: str, step: dict[str, Any], region: Any) -> tuple[list[dict[str, Any]] | None, str]:
    task = str(step.get("task") or "")
    station = "furnace" if task == "smelt.item" else "crafting_table"
    if task == "place.station":
        station = _bare((step.get("params") or {}).get("station")) or station
    if reason == "station_required" and task == "smelt.item":
        station = "furnace"
    if region in (None, ""):
        return None, "缺少区域，无法补做并放置工作台/熔炉"
    title = "工作台" if station == "crafting_table" else "熔炉"
    return [
        _step(
            "craft.item", f"合{title}",
            {"item": station, "count": 1, "region": copy.deepcopy(region)},
        ),
        _step(
            "place.station", f"放下{title}",
            {"region": copy.deepcopy(region), "station": station},
        ),
    ], ""


def plan_repair(
    category: str,
    reason: Any,
    data: Any,
    step: dict[str, Any],
    *,
    region: Any = "",
) -> tuple[list[dict[str, Any]] | None, str, str]:
    """按失败类别生成补做步骤；返回（步骤列表, 说明, 错误原因）。"""

    payload = data if isinstance(data, dict) else {}
    steps: list[dict[str, Any]]
    if category == "material":
        items = missing_items(payload)
        if not items:
            return None, "", "缺少缺口清单，补不出对应步骤"
        merged: dict[tuple[str, str], int] = {}
        steps = []
        for entry in items:
            single, err = _item_step(entry["item"], entry["shortfall"], region)
            if err or single is None:
                return None, "", err or f"不支持的补做物品 {entry['item']}"
            key = (single["task"], _bare(single["params"].get("item") or single["params"].get("block")))
            merged[key] = min(MAX_ITEM_COUNT, merged.get(key, 0) + int(entry["shortfall"]))
            steps.append(single)
        # 合并同类步骤，保持依赖顺序（采集 → 木板 → 木棍 → 工作台/熔炉 → 其他合成）。
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        for single in steps:
            task = single["task"]
            key_item = _bare(single["params"].get("item") or single["params"].get("block"))
            key = (task, key_item, str(single["params"].get("station") or ""))
            if key in unique:
                if "count" in unique[key]["params"] and "count" in single["params"]:
                    unique[key]["params"]["count"] = min(
                        MAX_ITEM_COUNT,
                        int(unique[key]["params"]["count"]) + int(single["params"]["count"]),
                    )
                continue
            unique[key] = single
        ordered = sorted(unique.values(), key=_order_key)
        for single in ordered:
            if single["task"] == "craft.item" and "count" in single["params"]:
                item = _bare(single["params"].get("item"))
                produced = int(single["params"]["count"]) * _craft_yield(item)
                single["title"] = re.sub(r"×\d+$", f"×{produced}", single["title"])
            elif "count" in single["params"]:
                single["title"] = re.sub(r"×\d+$", f"×{single['params']['count']}", single["title"])
        steps = ordered
        note = "补做：" + "、".join(s["title"] for s in steps)
    elif category == "tool":
        steps, err = _tool_step(payload.get("required"), payload, step, region)
        if err or steps is None:
            return None, "", err or "缺少所需工具类型，补不出对应工具"
        note = "补做：" + "、".join(s["title"] for s in steps)
    elif category == "station":
        steps, err = _station_step(str(reason or "").strip().lower(), step, region)
        if err or steps is None:
            return None, "", err or "补不出工作台/熔炉"
        note = "补做：" + "、".join(s["title"] for s in steps)
    else:
        return None, "", "这类失败不自动补做"
    if len(steps) > MAX_REPAIR_STEPS_PER_ROUND:
        return None, "", f"本轮需要补做 {len(steps)} 步，超过每轮最多 {MAX_REPAIR_STEPS_PER_ROUND} 步"
    return steps, note, ""
