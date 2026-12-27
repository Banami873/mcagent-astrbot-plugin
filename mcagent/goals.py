"""持久目标与计划：目标状态机、有序步骤、校验、排队与追加要求。

追加要求后按需重新展开计划（replan）的语义对照自 Cogito 的 amend_goal
（提交 12c227c2，MIT，Copyright (c) 2026 MagicFoxDemon）。

目标与计划落盘在 ``data_dir/goals.json``（临时文件 + 原子替换），读不到或
损坏时安全降级为空表并记审计，不阻塞主流程。同一时刻同一来源只允许一条
进行中的目标，其余目标排队等待；步骤绑定已注册任务与语义参数，改计划必须
先通过任务目录校验。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .combo import (
    MAX_REPAIR_ROUNDS,
    MAX_SAME_FAILURE_RETRIES,
    classify_failure,
    plan_repair,
)
from .labels import TASK_LABELS, task_label
from .notifications import translate_reason

GOAL_STATUSES = ("queued", "active", "paused", "completed", "stopped", "failed")
GOAL_SOURCES = ("user", "autonomous")
STEP_STATUSES = ("pending", "running", "completed", "failed", "blocked", "stopped", "skipped")
TERMINAL_GOAL_STATUSES = ("completed", "stopped", "failed")
MAX_GOALS = 100
MAX_STEPS = 20
MAX_REQUIREMENTS = 20
MAX_TEXT = 240
MAX_PARAM_BYTES = 2000
_FORBIDDEN_PARAM_KEYS = frozenset({
    "x", "y", "z", "coords", "coord", "position", "target_position",
    "cells", "blocks", "block_list", "positions", "coordinates", "blueprint_blocks",
})


@dataclass(frozen=True)
class GoalResult:
    ok: bool
    created: bool
    goal: dict[str, Any] | None
    message: str = ""
    queued: bool = False
    position: int = 0
    replanned: bool = False


def _canonical_params(params: Any) -> str:
    payload = params if isinstance(params, dict) else {}
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


def _params_match(left: Any, right: Any) -> bool:
    return _canonical_params(left) == _canonical_params(right)


def _clean_text(value: Any, limit: int = MAX_TEXT) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: max(1, limit - 1)] + "…"
    return text


def _new_step(task: str, title: Any = None, params: Any = None) -> dict[str, Any]:
    name = str(task or "").strip()
    return {
        "task": name,
        "title": _clean_text(title or TASK_LABELS.get(name, task_label(name)), 40),
        "params": copy.deepcopy(params) if isinstance(params, dict) else {},
        "status": "pending",
        "task_id": "",
        "reason": "",
        "started_at": None,
        "finished_at": None,
        "attempts": 0,
        "repair_rounds": 0,
        "failures": {},
    }


def _catalog_map(catalog: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if isinstance(catalog, dict):
        items = catalog.items()
        for name, item in items:
            if isinstance(item, dict):
                out[str(name)] = item
            else:
                out[str(name)] = {"name": str(name), "params": item if isinstance(item, dict) else {}}
        return out
    if isinstance(catalog, list):
        for item in catalog:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            out[str(item["name"])] = item
    return out


def _looks_like_block_list(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    if all(isinstance(item, (list, tuple)) and len(item) == 3 for item in value):
        return True
    if all(isinstance(item, dict) and {"x", "y", "z"} <= set(item) for item in value):
        return True
    return False


def _validate_param_value(kind: Any, value: Any, label: str) -> str:
    text = str(kind or "").strip()
    if text.endswith("?"):
        text = text[:-1].strip()
    if not text:
        if _looks_like_block_list(value):
            return f"{label} 不能填逐块方块清单"
        if isinstance(value, (list, tuple)):
            return f"{label} 不能填列表"
        return ""
    if text.startswith("enum:"):
        options = [part for part in text[5:].split("|") if part]
        if not isinstance(value, str) or value not in options:
            return f"{label} 只能取 {'/'.join(options)}"
        return ""
    if text.startswith("int") or text.startswith("number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{label} 必须是数字"
        if text.startswith("int") and float(value) != int(value):
            return f"{label} 必须是整数"
        match = re.match(r"^(?:int|number)\s*(>=|<=|>|<)?\s*(-?\d+(?:\.\d+)?)?$", text)
        if match and match.group(1) and match.group(2) is not None:
            op, bound = match.group(1), float(match.group(2))
            num = float(value)
            ok = {
                ">=": num >= bound,
                "<=": num <= bound,
                ">": num > bound,
                "<": num < bound,
            }[op]
            if not ok:
                return f"{label} 必须 {op} {match.group(2)}"
        return ""
    if text == "bool":
        if not isinstance(value, bool):
            return f"{label} 必须是 true/false"
        return ""
    if text == "string":
        if not isinstance(value, str):
            return f"{label} 必须是字符串"
        return ""
    if text.startswith("region") or text.startswith("place") or text in ("anchor", "{x,y,z}") or "coord" in text:
        if isinstance(value, str):
            if not value.strip():
                return f"{label} 不能为空"
            return ""
        if isinstance(value, dict):
            if _looks_like_block_list(value.get("blocks") if isinstance(value.get("blocks"), list) else []):
                return f"{label} 不能填逐块方块清单"
            return ""
        return f"{label} 必须是名称字符串或范围对象"
    if _looks_like_block_list(value):
        return f"{label} 不能填逐块方块清单"
    if isinstance(value, (list, tuple, dict)):
        return f"{label} 必须是简单值"
    return ""


def validate_plan(steps: Any, catalog: Any) -> tuple[list[dict[str, Any]] | None, str]:
    """校验并规范化模型提出的计划步骤；不合法时返回中文原因。"""

    if not isinstance(steps, (list, tuple)) or not steps:
        return None, "计划至少要有一步"
    if len(steps) > MAX_STEPS:
        return None, f"计划最多 {MAX_STEPS} 步"
    tasks = _catalog_map(catalog)
    if not tasks:
        return None, "任务目录为空，无法校验计划"
    available = "、".join(list(tasks)[:8])
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(steps, 1):
        if not isinstance(raw, dict):
            return None, f"第 {index} 步必须是对象（含 task 与 params）"
        name = str(raw.get("task") or raw.get("name") or "").strip()
        if not name:
            return None, f"第 {index} 步缺少任务名"
        if name not in tasks:
            return None, f"第 {index} 步任务 {name} 未注册（可用：{available}）"
        params = raw.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return None, f"第 {index} 步参数必须是对象"
        if len(_canonical_params(params).encode("utf-8")) > MAX_PARAM_BYTES:
            return None, f"第 {index} 步参数太多"
        item = tasks[name]
        known = item.get("params") if isinstance(item.get("params"), dict) else None
        for key, value in params.items():
            key_text = str(key).strip()
            if not key_text:
                return None, f"第 {index} 步参数名不能为空"
            if key_text.lower() in _FORBIDDEN_PARAM_KEYS:
                return None, f"第 {index} 步参数 {key_text} 不能是坐标或逐块清单"
            if known is not None and key_text not in known:
                allowed = "、".join(known) or "无"
                return None, f"第 {index} 步任务 {name} 不支持参数 {key_text}（可用：{allowed}）"
            kind = known.get(key_text) if known is not None else ""
            err = _validate_param_value(kind, value, f"第 {index} 步参数 {key_text}")
            if err:
                return None, err
        title = _clean_text(raw.get("title") or TASK_LABELS.get(name, name), 40)
        normalized.append({
            "task": name,
            "title": title,
            "params": copy.deepcopy(params),
            "status": "pending",
            "task_id": "",
            "reason": "",
            "started_at": None,
            "finished_at": None,
        })
    return normalized, ""


class GoalManager:
    """目标与计划的持久化状态机（文件落盘，原子替换，读坏安全降级）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        audit: Any | None = None,
    ):
        self.path = Path(path)
        self.clock = clock
        self.audit = audit
        self.last_error = ""
        self._goals: list[dict[str, Any]] = []
        self._seq = 0
        self._load()

    # ------------------------------------------------------------------ storage
    def _audit(self, record: dict[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(record)
        except Exception:  # noqa: BLE001
            pass

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("goals"), list):
                raise ValueError("goals.json 结构不合法")
            goals: list[dict[str, Any]] = []
            for item in data["goals"]:
                goal = self._sanitize_goal(item)
                if goal is not None:
                    goals.append(goal)
            seen_active: set[str] = set()
            for goal in goals:
                if goal["status"] == "active":
                    if goal["source"] in seen_active:
                        goal["status"] = "queued"
                    else:
                        seen_active.add(goal["source"])
            self._goals = goals
            try:
                self._seq = max(int(data.get("seq") or 0), len(goals))
            except (TypeError, ValueError):
                self._seq = len(goals)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._goals = []
            self._seq = 0
            self._audit({"kind": "goal.load.degraded", "error": self.last_error[:160]})
            self._quarantine()

    def _quarantine(self) -> None:
        try:
            if not self.path.exists():
                return
            backup = self.path.with_name(f"{self.path.name}.corrupt")
            os.replace(self.path, backup)
        except OSError:
            pass

    @staticmethod
    def _sanitize_goal(item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        goal_id = str(item.get("goal_id") or "").strip()
        description = _clean_text(item.get("description"))
        source = str(item.get("source") or "").strip().lower()
        if not goal_id or not description or source not in GOAL_SOURCES:
            return None
        status = str(item.get("status") or "").strip().lower()
        if status not in GOAL_STATUSES:
            return None
        try:
            priority = int(item.get("priority") or 0)
            current_step = int(item.get("current_step") or 0)
        except (TypeError, ValueError):
            priority, current_step = 0, 0
        try:
            created_at = float(item.get("created_at") or 0.0)
            updated_at = float(item.get("updated_at") or created_at)
        except (TypeError, ValueError):
            created_at = updated_at = 0.0
        deadline = item.get("deadline")
        if deadline is not None:
            try:
                deadline = float(deadline)
            except (TypeError, ValueError):
                deadline = None
        steps: list[dict[str, Any]] = []
        raw_steps = item.get("steps")
        if isinstance(raw_steps, list):
            for raw in raw_steps[:MAX_STEPS]:
                if not isinstance(raw, dict):
                    continue
                task = str(raw.get("task") or "").strip()
                if not task:
                    continue
                step_status = str(raw.get("status") or "pending").strip().lower()
                if step_status not in STEP_STATUSES:
                    step_status = "pending"
                params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
                try:
                    attempts = max(0, int(raw.get("attempts") or 0))
                    repair_rounds = max(0, int(raw.get("repair_rounds") or 0))
                except (TypeError, ValueError):
                    attempts, repair_rounds = 0, 0
                failures: dict[str, int] = {}
                raw_failures = raw.get("failures")
                if isinstance(raw_failures, dict):
                    for key, value in raw_failures.items():
                        try:
                            count = int(value)
                        except (TypeError, ValueError):
                            continue
                        if count > 0:
                            failures[str(key)[:32]] = count
                steps.append({
                    "task": task,
                    "title": _clean_text(raw.get("title") or TASK_LABELS.get(task, task), 40),
                    "params": copy.deepcopy(params),
                    "status": step_status,
                    "task_id": str(raw.get("task_id") or "").strip(),
                    "reason": _clean_text(raw.get("reason")),
                    "started_at": raw.get("started_at"),
                    "finished_at": raw.get("finished_at"),
                    "attempts": attempts,
                    "repair_rounds": repair_rounds,
                    "failures": failures,
                })
        if current_step < 0:
            current_step = 0
        elif current_step > len(steps):
            current_step = len(steps)
        requirements: list[dict[str, Any]] = []
        raw_reqs = item.get("requirements")
        if isinstance(raw_reqs, list):
            for raw in raw_reqs[-MAX_REQUIREMENTS:]:
                if isinstance(raw, dict) and _clean_text(raw.get("text")):
                    requirements.append({
                        "text": _clean_text(raw.get("text")),
                        "at": raw.get("at"),
                    })
                elif isinstance(raw, str) and _clean_text(raw):
                    requirements.append({"text": _clean_text(raw), "at": None})
        repairs: list[dict[str, Any]] = []
        raw_repairs = item.get("repairs")
        if isinstance(raw_repairs, list):
            for raw in raw_repairs[-10:]:
                if not isinstance(raw, dict):
                    continue
                entry: dict[str, Any] = {
                    "at": raw.get("at"),
                    "step_index": raw.get("step_index"),
                    "step_title": _clean_text(raw.get("step_title"), 40),
                    "action": str(raw.get("action") or "").strip()[:24],
                    "category": str(raw.get("category") or "").strip()[:24],
                    "reason": _clean_text(raw.get("reason"), 80),
                    "attempt": raw.get("attempt"),
                    "round": raw.get("round"),
                    "note": _clean_text(raw.get("note"), 120),
                }
                inserted = raw.get("inserted")
                if isinstance(inserted, list):
                    entry["inserted"] = [
                        _clean_text(value, 40) for value in inserted[:8] if str(value or "").strip()
                    ]
                repairs.append(entry)
        try:
            repair_total = max(0, int(item.get("repair_total") or 0))
        except (TypeError, ValueError):
            repair_total = 0
        template = str(item.get("template") or "").strip()[:64]
        template_params = (
            copy.deepcopy(item.get("template_params"))
            if isinstance(item.get("template_params"), dict)
            else {}
        )
        return {
            "goal_id": goal_id,
            "description": description,
            "source": source,
            "priority": priority,
            "status": status,
            "requester": str(item.get("requester") or ""),
            "origin_kind": str(item.get("origin_kind") or ""),
            "origin_ref": str(item.get("origin_ref") or ""),
            "template": template,
            "template_params": template_params,
            "auto_advance": bool(item.get("auto_advance")),
            "steps": steps,
            "current_step": current_step,
            "reason": _clean_text(item.get("reason")),
            "requirements": requirements,
            "repairs": repairs,
            "repair_total": repair_total,
            "budget": copy.deepcopy(item.get("budget")) if isinstance(item.get("budget"), dict) else {},
            "deadline": deadline,
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _save(self) -> bool:
        payload = {"version": 1, "seq": self._seq, "goals": self._goals}
        tmp_path = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".goals-", suffix=".tmp", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            self.last_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            self._audit({"kind": "goal.save.failed", "error": self.last_error[:160]})
            return False

    def _trim(self) -> None:
        if len(self._goals) <= MAX_GOALS:
            return
        keep: list[dict[str, Any]] = []
        removable = [
            g for g in self._goals
            if g["status"] in TERMINAL_GOAL_STATUSES
        ]
        removable.sort(key=lambda g: (float(g.get("updated_at") or 0), g["goal_id"]))
        drop = set()
        for goal in removable:
            if len(self._goals) - len(drop) <= MAX_GOALS:
                break
            drop.add(goal["goal_id"])
        for goal in self._goals:
            if goal["goal_id"] not in drop:
                keep.append(goal)
        self._goals = keep

    # ------------------------------------------------------------------ helpers
    def _copy(self, goal: dict[str, Any] | None) -> dict[str, Any] | None:
        return copy.deepcopy(goal) if goal is not None else None

    def _find(self, goal_id: str) -> dict[str, Any] | None:
        for goal in self._goals:
            if goal["goal_id"] == goal_id:
                return goal
        return None

    def _active_raw(self, source: str | None = None) -> dict[str, Any] | None:
        for goal in self._goals:
            if goal["status"] != "active":
                continue
            if source is None or goal["source"] == source:
                return goal
        return None

    def _occupying_raw(self, source: str | None = None) -> dict[str, Any] | None:
        """占用同来源目标槽的目标：进行中或暂停（等待恢复/叫停）。"""

        for goal in self._goals:
            if goal["status"] not in ("active", "paused"):
                continue
            if source is None or goal["source"] == source:
                return goal
        return None

    def _queued_raw(self, source: str | None = None) -> list[dict[str, Any]]:
        rows = [
            g for g in self._goals
            if g["status"] == "queued" and (source is None or g["source"] == source)
        ]
        rows.sort(key=lambda g: (-int(g.get("priority") or 0), float(g.get("created_at") or 0), g["goal_id"]))
        return rows

    def _next_goal_id(self) -> str:
        existing = {g["goal_id"] for g in self._goals}
        while True:
            self._seq += 1
            candidate = f"g-{self._seq:04d}"
            if candidate not in existing:
                return candidate

    @staticmethod
    def _current_step(goal: dict[str, Any]) -> dict[str, Any] | None:
        steps = goal.get("steps") if isinstance(goal.get("steps"), list) else []
        index = int(goal.get("current_step") or 0)
        if 0 <= index < len(steps):
            return steps[index]
        return None

    @staticmethod
    def _step_label(step: dict[str, Any]) -> str:
        task = str(step.get("task") or "")
        return str(step.get("title") or TASK_LABELS.get(task, task_label(task)))

    def _promote_next(self, source: str) -> dict[str, Any] | None:
        if self._occupying_raw(source) is not None:
            return None
        queued = self._queued_raw(source)
        if not queued:
            return None
        goal = queued[0]
        now = self.clock()
        goal["status"] = "active"
        goal["reason"] = ""
        goal["updated_at"] = now
        self._audit({
            "kind": "goal.activated",
            "goal_id": goal["goal_id"],
            "source": source,
            "description": goal["description"],
        })
        return goal

    def _expire_due(self) -> bool:
        now = self.clock()
        changed = False
        for goal in self._goals:
            if goal["status"] in TERMINAL_GOAL_STATUSES or goal.get("deadline") is None:
                continue
            try:
                overdue = now >= float(goal["deadline"])
            except (TypeError, ValueError):
                overdue = False
            if not overdue:
                continue
            was_active = goal["status"] == "active"
            goal["status"] = "failed"
            goal["reason"] = "超出时限"
            goal["updated_at"] = now
            changed = True
            self._audit({
                "kind": "goal.expired",
                "goal_id": goal["goal_id"],
                "source": goal["source"],
                "description": goal["description"],
            })
            if was_active:
                self._promote_next(goal["source"])
        return changed

    # ------------------------------------------------------------------ queries
    def get(self, goal_id: str) -> dict[str, Any] | None:
        if self._expire_due():
            self._save()
        return self._copy(self._find(str(goal_id or "").strip()))

    def list_goals(self) -> list[dict[str, Any]]:
        if self._expire_due():
            self._save()
        return [copy.deepcopy(g) for g in self._goals]

    def active_goal(self, source: str | None = None) -> dict[str, Any] | None:
        if self._expire_due():
            self._save()
        return self._copy(self._occupying_raw(source))

    def queued_goals(self, source: str | None = None) -> list[dict[str, Any]]:
        if self._expire_due():
            self._save()
        return [copy.deepcopy(g) for g in self._queued_raw(source)]

    def current_step(self, goal: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(goal, dict):
            return None
        step = self._current_step(goal)
        return copy.deepcopy(step) if step is not None else None

    def goal_for_task(self, task_id: str) -> dict[str, Any] | None:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        for goal in self._goals:
            for step in goal.get("steps") or []:
                if str(step.get("task_id") or "") == tid:
                    return self._copy(goal)
        return None

    # ------------------------------------------------------------------ mutations
    def create_goal(
        self,
        *,
        goal_id: str = "",
        description: str,
        source: str = "user",
        priority: int = 0,
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        steps: Any = None,
        budget: dict[str, Any] | None = None,
        limit_seconds: float | None = None,
        template: str = "",
        template_params: dict[str, Any] | None = None,
        auto_advance: bool = False,
    ) -> GoalResult:
        self._expire_due()
        text = _clean_text(description)
        src = str(source or "").strip().lower()
        if not text:
            return GoalResult(False, False, None, "目标描述不能为空")
        if src not in GOAL_SOURCES:
            return GoalResult(False, False, None, "目标来源必须是 user 或 autonomous")
        gid = str(goal_id or "").strip()
        if gid:
            existing = self._find(gid)
            if existing is not None:
                if existing["description"] != text:
                    return GoalResult(False, False, self._copy(existing), "同号不同目标，拒绝")
                return GoalResult(True, False, self._copy(existing), "已存在相同目标")
        else:
            gid = self._next_goal_id()
        now = self.clock()
        normalized_steps: list[dict[str, Any]] = []
        if isinstance(steps, list):
            for raw in steps[:MAX_STEPS]:
                if not isinstance(raw, dict) or not str(raw.get("task") or "").strip():
                    continue
                normalized_steps.append(_new_step(
                    str(raw["task"]).strip(),
                    raw.get("title") or TASK_LABELS.get(str(raw["task"]).strip(), "这件事"),
                    raw.get("params") if isinstance(raw.get("params"), dict) else {},
                ))
        deadline = None
        if limit_seconds is not None:
            try:
                deadline = now + max(0.0, float(limit_seconds))
            except (TypeError, ValueError):
                deadline = None
        active_exists = self._occupying_raw(src) is not None
        goal = {
            "goal_id": gid,
            "description": text,
            "source": src,
            "priority": int(priority or 0),
            "status": "queued" if active_exists else "active",
            "requester": str(requester or ""),
            "origin_kind": str(origin_kind or ""),
            "origin_ref": str(origin_ref or ""),
            "template": str(template or "").strip()[:64],
            "template_params": copy.deepcopy(template_params) if isinstance(template_params, dict) else {},
            "auto_advance": bool(auto_advance),
            "steps": normalized_steps,
            "current_step": 0,
            "reason": "",
            "requirements": [],
            "repairs": [],
            "repair_total": 0,
            "budget": copy.deepcopy(budget) if isinstance(budget, dict) else {},
            "deadline": deadline,
            "created_at": now,
            "updated_at": now,
        }
        self._goals.append(goal)
        self._trim()
        self._save()
        queued = goal["status"] == "queued"
        self._audit({
            "kind": "goal.created",
            "goal_id": gid,
            "source": src,
            "description": text,
            "queued": queued,
        })
        if queued:
            self._audit({
                "kind": "goal.queued",
                "goal_id": gid,
                "source": src,
                "position": self._queue_position(gid, src),
            })
        return GoalResult(
            True, True, self._copy(goal), "已排队" if queued else "已创建",
            queued=queued, position=self._queue_position(gid, src) if queued else 0,
        )

    def _queue_position(self, goal_id: str, source: str) -> int:
        for index, goal in enumerate(self._queued_raw(source), 1):
            if goal["goal_id"] == goal_id:
                return index
        return 0

    def check_task_slot(self, source: str, task_name: str, params: Any = None) -> dict[str, Any]:
        """判断新任务应绑定到当前目标步骤、新建目标还是排队（只读判断，可能激活排队目标）。"""

        self._expire_due()
        src = str(source or "user").strip().lower()
        if src not in GOAL_SOURCES:
            src = "user"
        changed = False
        occupying = self._occupying_raw(src)
        if occupying is None:
            promoted = self._promote_next(src)
            if promoted is not None:
                occupying = promoted
                changed = True
        if changed:
            self._save()
        if occupying is not None:
            step = self._current_step(occupying)
            if step is None:
                return {"action": "bind", "goal_id": occupying["goal_id"]}
            if (
                str(step.get("task") or "") == str(task_name or "")
                and _params_match(step.get("params"), params)
            ):
                return {"action": "bind", "goal_id": occupying["goal_id"]}
            return {"action": "queue", "goal_id": ""}
        return {"action": "create", "goal_id": ""}

    def enqueue_task(
        self,
        source: str,
        task_name: str,
        params: Any = None,
        *,
        description: str = "",
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        priority: int = 0,
    ) -> GoalResult:
        self._expire_due()
        src = str(source or "user").strip().lower()
        if src not in GOAL_SOURCES:
            src = "user"
        name = str(task_name or "").strip()
        if not name:
            return GoalResult(False, False, None, "缺少任务名")
        gid = self._next_goal_id()
        now = self.clock()
        text = _clean_text(description or TASK_LABELS.get(name, task_label(name)))
        step = _new_step(name, TASK_LABELS.get(name, task_label(name)), params)
        goal = {
            "goal_id": gid,
            "description": text,
            "source": src,
            "priority": int(priority or 0),
            "status": "queued",
            "requester": str(requester or ""),
            "origin_kind": str(origin_kind or ""),
            "origin_ref": str(origin_ref or ""),
            "template": "",
            "template_params": {},
            "auto_advance": False,
            "steps": [step],
            "current_step": 0,
            "reason": "",
            "requirements": [],
            "repairs": [],
            "repair_total": 0,
            "budget": {},
            "deadline": None,
            "created_at": now,
            "updated_at": now,
        }
        self._goals.append(goal)
        self._trim()
        self._save()
        position = self._queue_position(gid, src)
        self._audit({
            "kind": "goal.created",
            "goal_id": gid,
            "source": src,
            "description": text,
            "queued": True,
        })
        self._audit({
            "kind": "goal.queued",
            "goal_id": gid,
            "source": src,
            "position": position,
        })
        return GoalResult(True, True, self._copy(goal), "已排队", queued=True, position=position)

    def bind_task(
        self,
        slot: dict[str, Any] | None,
        *,
        task_id: str,
        task_name: str,
        params: Any = None,
        description: str = "",
        requester: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
        source: str = "user",
        priority: int = 0,
    ) -> GoalResult:
        self._expire_due()
        tid = str(task_id or "").strip()
        name = str(task_name or "").strip()
        if not tid or not name:
            return GoalResult(False, False, None, "缺少任务号或任务名")
        src = str(source or "user").strip().lower()
        if src not in GOAL_SOURCES:
            src = "user"
        now = self.clock()
        action = str((slot or {}).get("action") or "")
        goal: dict[str, Any] | None = None
        if action == "bind":
            candidate = self._find(str((slot or {}).get("goal_id") or ""))
            if candidate is not None and candidate["status"] in ("active", "paused"):
                goal = candidate
        if goal is None:
            occupying = self._occupying_raw(src)
            if occupying is not None:
                step = self._current_step(occupying)
                if step is not None and (
                    str(step.get("task") or "") != name or not _params_match(step.get("params"), params)
                ):
                    return GoalResult(False, False, self._copy(occupying), "当前目标计划的下一步不匹配")
                if step is not None and str(step.get("task_id") or "").strip():
                    return GoalResult(False, False, self._copy(occupying), "当前步骤已绑定其他任务")
                goal = occupying
            else:
                promoted = self._promote_next(src)
                goal = promoted
        created = False
        if goal is None:
            gid = self._next_goal_id()
            text = _clean_text(description or TASK_LABELS.get(name, task_label(name)))
            goal = {
                "goal_id": gid,
                "description": text,
                "source": src,
                "priority": int(priority or 0),
                "status": "active",
                "requester": str(requester or ""),
                "origin_kind": str(origin_kind or ""),
                "origin_ref": str(origin_ref or ""),
                "template": "",
                "template_params": {},
                "auto_advance": False,
                "steps": [],
                "current_step": 0,
                "reason": "",
                "requirements": [],
                "repairs": [],
                "repair_total": 0,
                "budget": {},
                "deadline": None,
                "created_at": now,
                "updated_at": now,
            }
            self._goals.append(goal)
            created = True
        if not goal.get("steps"):
            goal["steps"] = [_new_step(name, TASK_LABELS.get(name, task_label(name)), params)]
            goal["current_step"] = 0
        step = self._current_step(goal)
        if step is None:
            return GoalResult(False, False, self._copy(goal), "目标没有可执行的步骤")
        if str(step.get("task") or "") != name or not _params_match(step.get("params"), params):
            return GoalResult(False, False, self._copy(goal), "当前目标计划的下一步不匹配")
        if str(step.get("task_id") or "").strip() and str(step.get("task_id")) != tid:
            return GoalResult(False, False, self._copy(goal), "当前步骤已绑定其他任务")
        if str(step.get("task_id") or "") != tid:
            step["attempts"] = int(step.get("attempts") or 0) + 1
        step["task_id"] = tid
        step["status"] = "running"
        step["started_at"] = now
        step["reason"] = ""
        goal["status"] = "active"
        goal["updated_at"] = now
        self._trim()
        self._save()
        if created:
            self._audit({
                "kind": "goal.created",
                "goal_id": goal["goal_id"],
                "source": src,
                "description": goal["description"],
                "queued": False,
            })
        self._audit({
            "kind": "goal.step.started",
            "goal_id": goal["goal_id"],
            "task_id": tid,
            "task": name,
            "step_index": int(goal.get("current_step") or 0),
        })
        return GoalResult(True, created, self._copy(goal), "")

    def set_plan(self, goal_id: str, steps: Any) -> GoalResult:
        if self._expire_due():
            self._save()
        goal = self._find(str(goal_id or "").strip())
        if goal is None:
            return GoalResult(False, False, None, "目标不存在")
        if goal["status"] in TERMINAL_GOAL_STATUSES:
            return GoalResult(False, False, self._copy(goal), "目标已结束，不能改计划")
        if not isinstance(steps, list) or not steps:
            return GoalResult(False, False, self._copy(goal), "计划至少要有一步")
        if len(steps) > MAX_STEPS:
            return GoalResult(False, False, self._copy(goal), f"计划最多 {MAX_STEPS} 步")
        normalized: list[dict[str, Any]] = []
        for raw in steps:
            if not isinstance(raw, dict) or not str(raw.get("task") or "").strip():
                return GoalResult(False, False, self._copy(goal), "计划步骤缺少任务名")
            if str(raw.get("status") or "") == "running" or str(raw.get("task_id") or "").strip():
                return GoalResult(False, False, self._copy(goal), "当前步骤正在执行，先叫停再改计划")
            task = str(raw["task"]).strip()
            normalized.append(_new_step(
                task,
                raw.get("title") or TASK_LABELS.get(task, task),
                raw.get("params") if isinstance(raw.get("params"), dict) else {},
            ))
        current = self._current_step(goal)
        if current is not None and str(current.get("status") or "") == "running" and str(current.get("task_id") or ""):
            return GoalResult(False, False, self._copy(goal), "当前步骤正在执行，先叫停再改计划")
        goal["steps"] = normalized
        goal["current_step"] = 0
        goal["reason"] = ""
        goal["repairs"] = []
        goal["repair_total"] = 0
        goal["auto_advance"] = True
        goal["updated_at"] = self.clock()
        self._save()
        self._audit({
            "kind": "goal.plan.updated",
            "goal_id": goal["goal_id"],
            "steps": [step["task"] for step in normalized],
        })
        return GoalResult(True, False, self._copy(goal), "")

    def _append_repair(
        self,
        goal: dict[str, Any],
        *,
        step_index: int,
        step_title: str,
        action: str,
        category: str = "",
        reason: Any = "",
        attempt: int = 0,
        round_no: int = 0,
        inserted: list[str] | None = None,
        note: str = "",
    ) -> None:
        now = self.clock()
        entry: dict[str, Any] = {
            "at": now,
            "step_index": step_index,
            "step_title": _clean_text(step_title, 40),
            "action": action,
            "category": category,
            "reason": _clean_text(reason, 80),
            "attempt": attempt,
            "round": round_no,
            "note": _clean_text(note, 120),
        }
        if inserted:
            entry["inserted"] = [_clean_text(item, 40) for item in inserted[:8]]
        repairs = goal.get("repairs") if isinstance(goal.get("repairs"), list) else []
        repairs.append(entry)
        goal["repairs"] = repairs[-10:]
        goal["repair_total"] = int(goal.get("repair_total") or 0) + 1

    @staticmethod
    def _reset_step_pending(step: dict[str, Any]) -> None:
        step["status"] = "pending"
        step["task_id"] = ""
        step["reason"] = ""
        step["started_at"] = None
        step["finished_at"] = None

    @staticmethod
    def _normalize_inserted(raw: Any) -> dict[str, Any]:
        item = raw if isinstance(raw, dict) else {}
        return _new_step(
            str(item.get("task") or "").strip(),
            item.get("title"),
            item.get("params") if isinstance(item.get("params"), dict) else {},
        )

    @staticmethod
    def _repair_history_text(step: dict[str, Any]) -> str:
        attempts = int(step.get("attempts") or 0)
        rounds = int(step.get("repair_rounds") or 0)
        parts: list[str] = []
        if attempts:
            parts.append(f"已尝试 {attempts} 次")
        if rounds:
            parts.append(f"自动补做 {rounds} 轮")
        return "、".join(parts)

    @staticmethod
    def _region_for_step(goal: dict[str, Any], step: dict[str, Any], data: Any) -> Any:
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        for value in (params.get("region"), data.get("region") if isinstance(data, dict) else None):
            if value not in (None, ""):
                return value
        for item in goal.get("steps") or []:
            if not isinstance(item, dict):
                continue
            other = item.get("params") if isinstance(item.get("params"), dict) else {}
            if other.get("region") not in (None, ""):
                return other.get("region")
        return ""

    def _pause_after_failure(
        self,
        goal: dict[str, Any],
        step: dict[str, Any],
        step_index: int,
        tid: str,
        status: str,
        reason_raw: str,
        detail: str,
        *,
        category: str,
        note: str,
        exhausted: bool,
    ) -> GoalResult:
        now = self.clock()
        if status == "paused":
            step["status"] = "blocked"
            step["reason"] = detail or reason_raw or "blocked"
            kind = "goal.step.blocked"
        else:
            step["status"] = "failed"
            step["reason"] = reason_raw or detail or "failed"
            kind = "goal.step.failed"
        step["finished_at"] = now
        base = translate_reason(detail or reason_raw or ("blocked" if status == "paused" else "failed"))
        summary = self._repair_history_text(step)
        extra = "；".join(part for part in (summary, note) if part)
        goal["status"] = "paused"
        goal["reason"] = (
            f"步骤{'卡住' if status == 'paused' else '失败'}：{base}"
            + (f"（{extra}）" if extra else "")
        )
        goal["auto_advance"] = False
        goal["updated_at"] = now
        self._append_repair(
            goal,
            step_index=step_index,
            step_title=self._step_label(step),
            action="paused",
            category=category,
            reason=reason_raw or detail,
            attempt=int(step.get("attempts") or 0),
            round_no=int(step.get("repair_rounds") or 0),
            note=note,
        )
        self._audit({
            "kind": kind,
            "goal_id": goal["goal_id"],
            "task_id": tid,
            "task": step.get("task"),
            "reason": reason_raw or detail,
            "category": category,
        })
        self._audit({
            "kind": "goal.paused",
            "goal_id": goal["goal_id"],
            "reason": goal["reason"],
        })
        if exhausted:
            self._audit({
                "kind": "goal.repair.exhausted",
                "goal_id": goal["goal_id"],
                "task_id": tid,
                "task": step.get("task"),
                "category": category,
                "reason": reason_raw or detail,
                "attempts": int(step.get("attempts") or 0),
                "repair_rounds": int(step.get("repair_rounds") or 0),
                "note": note,
            })
        self._save()
        return GoalResult(True, False, self._copy(goal), "")

    def _handle_step_failure(
        self,
        goal: dict[str, Any],
        step: dict[str, Any],
        step_index: int,
        tid: str,
        status: str,
        reason_raw: str,
        detail: str,
        result_data: Any,
    ) -> GoalResult:
        now = self.clock()
        data = result_data if isinstance(result_data, dict) else {}
        category = classify_failure(reason_raw or detail, data, step)
        failures = step.get("failures") if isinstance(step.get("failures"), dict) else {}
        count = int(failures.get(category, 0)) + 1
        attempts = int(step.get("attempts") or 0)
        rounds = int(step.get("repair_rounds") or 0)
        step_title = self._step_label(step)
        if category == "fatal":
            return self._pause_after_failure(
                goal, step, step_index, tid, status, reason_raw, detail,
                category=category, note="这类失败不自动绕过", exhausted=False,
            )
        if category == "transient":
            if count > MAX_SAME_FAILURE_RETRIES:
                return self._pause_after_failure(
                    goal, step, step_index, tid, status, reason_raw, detail,
                    category=category, note=f"同类失败已重试 {MAX_SAME_FAILURE_RETRIES} 次",
                    exhausted=True,
                )
            failures[category] = count
            step["failures"] = failures
            self._reset_step_pending(step)
            goal["status"] = "active"
            goal["auto_advance"] = True
            goal["reason"] = ""
            goal["updated_at"] = now
            self._append_repair(
                goal, step_index=step_index, step_title=step_title, action="retry",
                category=category, reason=reason_raw or detail, attempt=attempts,
                round_no=rounds, note=f"同类失败第 {count} 次重试",
            )
            self._audit({
                "kind": "goal.step.retried",
                "goal_id": goal["goal_id"],
                "task_id": tid,
                "task": step.get("task"),
                "category": category,
                "reason": reason_raw or detail,
                "attempt": count,
                "step_index": step_index,
            })
            self._save()
            return GoalResult(True, False, self._copy(goal), "")
        if count > MAX_SAME_FAILURE_RETRIES:
            return self._pause_after_failure(
                goal, step, step_index, tid, status, reason_raw, detail,
                category=category, note=f"同类失败已重试 {MAX_SAME_FAILURE_RETRIES} 次",
                exhausted=True,
            )
        if rounds >= MAX_REPAIR_ROUNDS:
            return self._pause_after_failure(
                goal, step, step_index, tid, status, reason_raw, detail,
                category=category, note=f"每步最多补做 {MAX_REPAIR_ROUNDS} 轮",
                exhausted=True,
            )
        region = self._region_for_step(goal, step, data)
        inserted, note, err = plan_repair(
            category, reason_raw or detail, data, step, region=region,
        )
        steps = goal.get("steps") if isinstance(goal.get("steps"), list) else []
        if err or not inserted:
            return self._pause_after_failure(
                goal, step, step_index, tid, status, reason_raw, detail,
                category=category, note=f"补不出对应步骤：{err or '缺少缺口数据'}",
                exhausted=True,
            )
        if len(steps) + len(inserted) > MAX_STEPS:
            return self._pause_after_failure(
                goal, step, step_index, tid, status, reason_raw, detail,
                category=category, note=f"计划总步数超过 {MAX_STEPS} 步",
                exhausted=True,
            )
        failures[category] = count
        step["failures"] = failures
        step["repair_rounds"] = rounds + 1
        self._reset_step_pending(step)
        inserted_steps = [self._normalize_inserted(raw) for raw in inserted]
        steps[step_index:step_index] = inserted_steps
        goal["steps"] = steps
        goal["current_step"] = step_index
        goal["status"] = "active"
        goal["auto_advance"] = True
        goal["reason"] = ""
        goal["updated_at"] = now
        titles = [item["title"] for item in inserted_steps]
        self._append_repair(
            goal, step_index=step_index, step_title=step_title, action="inserted",
            category=category, reason=reason_raw or detail, attempt=attempts,
            round_no=rounds + 1, inserted=titles, note=note,
        )
        self._audit({
            "kind": "goal.repair.inserted",
            "goal_id": goal["goal_id"],
            "task_id": tid,
            "task": step.get("task"),
            "category": category,
            "reason": reason_raw or detail,
            "step_index": step_index,
            "round": rounds + 1,
            "attempt": attempts,
            "inserted": [item["task"] for item in inserted_steps],
            "note": note,
        })
        self._save()
        return GoalResult(True, False, self._copy(goal), "")

    def sync_task_result(
        self,
        task: dict[str, Any] | None,
        *,
        result_data: Any = None,
        result_reason: str = "",
    ) -> GoalResult:
        """把根任务终态回写到绑定的计划步骤，并推进、自动补做重试或停下目标。"""

        if not isinstance(task, dict):
            return GoalResult(False, False, None, "缺少任务")
        if self._expire_due():
            self._save()
        tid = str(task.get("task_id") or "").strip()
        if not tid:
            return GoalResult(False, False, None, "缺少任务号")
        goal: dict[str, Any] | None = None
        step: dict[str, Any] | None = None
        step_index = -1
        for candidate in self._goals:
            for index, item in enumerate(candidate.get("steps") or []):
                if str(item.get("task_id") or "") == tid:
                    goal, step, step_index = candidate, item, index
                    break
            if goal is not None:
                break
        if goal is None or step is None:
            return GoalResult(False, False, None, "没有关联目标")
        if step.get("status") not in ("pending", "running"):
            return GoalResult(True, False, self._copy(goal), "")
        status = str(task.get("status") or "").strip().lower()
        run_status = str(task.get("run_status") or "").strip().lower()
        reason_raw = str(task.get("reason") or result_reason or "").strip()
        now = self.clock()
        next_step = None
        if status == "completed":
            step["status"] = "completed"
            step["reason"] = ""
            step["finished_at"] = now
            goal["updated_at"] = now
            self._audit({
                "kind": "goal.step.completed",
                "goal_id": goal["goal_id"],
                "task_id": tid,
                "task": step.get("task"),
                "step_index": step_index,
            })
            steps = goal.get("steps") or []
            following = None
            for index in range(step_index + 1, len(steps)):
                if str(steps[index].get("status") or "") == "pending":
                    following = index
                    break
            if following is None:
                goal["current_step"] = len(steps)
                goal["status"] = "completed"
                goal["reason"] = ""
                goal["auto_advance"] = False
                self._audit({
                    "kind": "goal.completed",
                    "goal_id": goal["goal_id"],
                    "description": goal["description"],
                })
                promoted = self._promote_next(goal["source"])
                if promoted is not None:
                    next_step = self._current_step(promoted)
            else:
                goal["current_step"] = following
                goal["auto_advance"] = True
                next_step = steps[following]
                self._audit({
                    "kind": "goal.step.advanced",
                    "goal_id": goal["goal_id"],
                    "next_task": next_step.get("task"),
                    "step_index": following,
                })
            self._save()
            return GoalResult(True, False, self._copy(goal), "")
        if status == "failed":
            return self._handle_step_failure(
                goal, step, step_index, tid, "failed", reason_raw,
                reason_raw or "failed", result_data,
            )
        if status == "stopped":
            step["status"] = "stopped"
            step["reason"] = reason_raw or "stopped"
            step["finished_at"] = now
            goal["status"] = "stopped"
            goal["reason"] = reason_raw or "已叫停"
            goal["auto_advance"] = False
            goal["updated_at"] = now
            self._audit({
                "kind": "goal.step.stopped",
                "goal_id": goal["goal_id"],
                "task_id": tid,
                "task": step.get("task"),
            })
            self._audit({
                "kind": "goal.stopped",
                "goal_id": goal["goal_id"],
                "description": goal["description"],
                "reason": goal["reason"],
            })
            promoted = self._promote_next(goal["source"])
            if promoted is not None:
                next_step = self._current_step(promoted)
            self._save()
            return GoalResult(True, False, self._copy(goal), "")
        if status == "paused":
            if run_status in ("suspended", "preempted"):
                # 被更高优先级任务抢占：步骤继续等待，不判失败。
                return GoalResult(True, False, self._copy(goal), "")
            detail = str(task.get("notify_detail") or reason_raw or run_status or "blocked")
            return self._handle_step_failure(
                goal, step, step_index, tid, "paused",
                reason_raw or run_status or "blocked", detail, result_data,
            )
        if status in ("rejected", "missing_skill"):
            step["status"] = "failed"
            step["reason"] = reason_raw or status
            step["finished_at"] = now
            goal["status"] = "failed"
            goal["reason"] = f"步骤被拒绝：{translate_reason(reason_raw or status)}"
            goal["auto_advance"] = False
            goal["updated_at"] = now
            self._audit({
                "kind": "goal.step.failed",
                "goal_id": goal["goal_id"],
                "task_id": tid,
                "task": step.get("task"),
                "reason": reason_raw or status,
            })
            self._audit({
                "kind": "goal.failed",
                "goal_id": goal["goal_id"],
                "reason": goal["reason"],
            })
            promoted = self._promote_next(goal["source"])
            if promoted is not None:
                next_step = self._current_step(promoted)
            self._save()
            return GoalResult(True, False, self._copy(goal), "")
        return GoalResult(True, False, self._copy(goal), "")

    def stop_goal(self, goal_id: str, reason: str = "") -> GoalResult:
        if self._expire_due():
            self._save()
        goal = self._find(str(goal_id or "").strip())
        if goal is None:
            return GoalResult(False, False, None, "目标不存在")
        if goal["status"] in TERMINAL_GOAL_STATUSES:
            return GoalResult(False, False, self._copy(goal), "目标已结束")
        now = self.clock()
        note = _clean_text(reason or "已叫停")
        step = self._current_step(goal)
        if step is not None and str(step.get("status") or "") in ("pending", "running", "blocked"):
            step["status"] = "stopped"
            step["reason"] = note
            step["finished_at"] = now
        goal["status"] = "stopped"
        goal["reason"] = note
        goal["auto_advance"] = False
        goal["updated_at"] = now
        self._audit({
            "kind": "goal.stopped",
            "goal_id": goal["goal_id"],
            "description": goal["description"],
            "reason": note,
        })
        self._promote_next(goal["source"])
        self._save()
        return GoalResult(True, False, self._copy(goal), "")

    def stop_for_task(self, task_id: str, reason: str = "") -> GoalResult | None:
        goal = self.goal_for_task(task_id)
        if goal is None or goal["status"] in TERMINAL_GOAL_STATUSES:
            return None
        return self.stop_goal(goal["goal_id"], reason)

    def append_requirement(self, goal_id: str, text: Any, *, replan: bool = True) -> GoalResult:
        if self._expire_due():
            self._save()
        goal = self._find(str(goal_id or "").strip())
        if goal is None:
            return GoalResult(False, False, None, "目标不存在")
        if goal["status"] in TERMINAL_GOAL_STATUSES:
            return GoalResult(False, False, self._copy(goal), "目标已结束，不能再追加要求")
        note = _clean_text(text)
        if not note:
            return GoalResult(False, False, self._copy(goal), "追加要求不能为空")
        now = self.clock()
        requirements = goal.get("requirements") if isinstance(goal.get("requirements"), list) else []
        requirements.append({"text": note, "at": now})
        goal["requirements"] = requirements[-MAX_REQUIREMENTS:]
        replanned = False
        if replan and goal["status"] == "active":
            current = self._current_step(goal)
            if (
                isinstance(current, dict)
                and str(current.get("status") or "") == "pending"
                and not str(current.get("task_id") or "").strip()
            ):
                goal["auto_advance"] = True
                goal["reason"] = ""
                replanned = True
        goal["updated_at"] = now
        self._save()
        self._audit({
            "kind": "goal.requirement.appended",
            "goal_id": goal["goal_id"],
            "text": note,
            "replan": bool(replan),
            "replanned": replanned,
        })
        if replanned:
            self._audit({
                "kind": "goal.replanned",
                "goal_id": goal["goal_id"],
                "step_index": int(goal.get("current_step") or 0),
            })
        return GoalResult(True, False, self._copy(goal), "", replanned=replanned)

    def resume_goal(self, goal_id: str) -> GoalResult:
        if self._expire_due():
            self._save()
        goal = self._find(str(goal_id or "").strip())
        if goal is None:
            return GoalResult(False, False, None, "目标不存在")
        if goal["status"] != "paused":
            return GoalResult(False, False, self._copy(goal), "只有暂停的目标可以继续")
        other = self._occupying_raw(goal["source"])
        if other is not None and other["goal_id"] != goal["goal_id"]:
            return GoalResult(False, False, self._copy(goal), "同来源已有进行中的目标")
        step = self._current_step(goal)
        if step is not None and str(step.get("status") or "") in ("blocked", "failed"):
            step["status"] = "pending"
            step["reason"] = ""
            step["task_id"] = ""
        goal["status"] = "active"
        goal["reason"] = ""
        goal["auto_advance"] = True
        goal["updated_at"] = self.clock()
        self._save()
        self._audit({
            "kind": "goal.resumed",
            "goal_id": goal["goal_id"],
            "description": goal["description"],
        })
        return GoalResult(True, False, self._copy(goal), "")
