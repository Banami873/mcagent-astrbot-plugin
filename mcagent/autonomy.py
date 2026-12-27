"""Autonomous activity logic: trigger check, context, decision parsing, budget.

Framework-independent on purpose: the plugin's main module wires model calls
and action execution around these pure helpers.

专注模式上下文（上一轮笔记与连续失败提醒）的字段语义参考 astrbot_plugin_cogito
（提交 12c227c24270b98f2918f9151843e3ac57bf75d0，Copyright (c) 2026 MagicFoxDemon，MIT）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable

from .budget import BudgetExhausted, BudgetManager, Reservation
from .config import AutonomyConfig
from .player_client import connection_state
from .queries import format_players_for_llm
from .snapshot import SNAPSHOT_HEADER

SILENT_TOKEN = "[SILENT]"
TRIGGER_IDLE = "idle"
TRIGGER_TASK_FINISHED = "task_finished"
AUTONOMOUS_PRIORITY = 100
DEFAULT_MAX_OUTPUT_TOKENS = 512

ACTION_TASK = "task"
ACTION_GO_PLACE = "go_place"
ACTION_SAY = "say"
ACTION_SILENT = "silent"
ACTION_DONE = "done"
ACTION_ABANDON = "abandon"

_BEIJING = timezone(timedelta(hours=8))
_COORD_KEYS = frozenset({"x", "y", "z", "coords", "coord", "position", "target_position"})
_COMMAND_RE = re.compile(r"^(TASK|GO|SAY)\b\s*(.*)$", re.IGNORECASE)
_FOCUS_COMMAND_RE = re.compile(r"^(TASK|GO|SAY|TELL|SILENT|DONE)\b\s*(.*)$", re.IGNORECASE)
_NOTE_RE = re.compile(r"^NOTE\b\s*[:：]?\s*(.*)$", re.IGNORECASE)


@dataclass(frozen=True)
class TriggerCheck:
    ok: bool
    code: str
    message: str = ""


@dataclass(frozen=True)
class AutonomyDecision:
    action: str
    task: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    place: str = ""
    text: str = ""
    reason: str = ""
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.action != ACTION_ABANDON


@dataclass(frozen=True)
class ModelReply:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass
class TurnInputs:
    character_status: Any = None
    current_task: dict[str, Any] | None = None
    players: list[dict[str, Any]] | None = None
    allowed_tasks: list[str] | None = None
    registered_tasks: list[str] | None = None
    task_catalog_text: str = ""
    places: list[dict[str, Any]] | None = None
    recent_task: dict[str, Any] | None = None
    snapshot: str = ""
    self_names: tuple[str, ...] = ()
    trigger: str = TRIGGER_IDLE
    focus: dict[str, Any] | None = None


@dataclass
class TurnOutcome:
    ran: bool
    trigger: str
    reason: str = ""
    decision: AutonomyDecision | None = None
    call_id: str = ""
    reserved_tokens: int = 0
    settled: bool = False
    context: str = ""
    trigger_check: TriggerCheck | None = None


@dataclass
class AutonomyState:
    last_turn_at: float | None = None
    last_trigger: str = ""
    last_result: str = ""
    last_detail: str = ""
    last_task_result: dict[str, Any] | None = None
    turns: int = 0


def _character_connected(character: Any) -> bool:
    if isinstance(character, str):
        return character.strip().lower() == "connected"
    if isinstance(character, dict):
        return connection_state(character) == "connected"
    return False


def _is_user_task(current_task: Any) -> bool:
    if not current_task:
        return False
    if isinstance(current_task, dict):
        source = current_task.get("source")
    else:
        source = getattr(current_task, "source", None)
    # 来源缺失时按用户任务处理，避免抢占用户任务。
    return str(source or "").strip().lower() != "autonomous"


def real_players_online(players: Iterable[Any] | None, self_names: Iterable[str] = ()) -> list[str]:
    excluded = {str(name).strip().lower() for name in self_names if str(name).strip()}
    result: list[str] = []
    for item in players or []:
        if isinstance(item, dict):
            if item.get("is_bot"):
                continue
            if item.get("online") is False:
                continue
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if not name or name.lower() in excluded:
            continue
        result.append(name)
    return result


def check_trigger(
    config: AutonomyConfig,
    *,
    character: Any,
    budget: BudgetManager,
    now: float,
    current_task: Any = None,
    players: Iterable[Any] | None = None,
    last_turn_at: float | None = None,
    self_names: Iterable[str] = (),
) -> TriggerCheck:
    if not config.enabled:
        return TriggerCheck(False, "disabled", "自主活动未启用")
    if not _character_connected(character):
        return TriggerCheck(False, "character_offline", "角色不在线或未连接")
    if _is_user_task(current_task):
        return TriggerCheck(False, "user_task_active", "当前有用户任务在执行")
    if config.require_players and not real_players_online(players, self_names):
        return TriggerCheck(False, "no_players", "当前没有真人玩家在线")
    if last_turn_at is not None and now - float(last_turn_at) < config.idle_minutes * 60:
        return TriggerCheck(False, "idle_not_reached", f"距离上次自主回合不足 {config.idle_minutes} 分钟")
    remaining = budget.remaining("autonomous", now=now)
    if remaining is None or remaining <= 0:
        return TriggerCheck(False, "budget_exhausted", "当日自主额度已耗尽")
    return TriggerCheck(True, "ok")


def _format_recent_task(task: Any) -> str:
    if not isinstance(task, dict) or not task:
        return "暂无最近任务记录"
    labels = (
        ("task_id", "任务号"),
        ("task_name", "任务名"),
        ("source", "来源"),
        ("status", "状态"),
        ("run_status", "运行状态"),
        ("goal", "目标"),
        ("reason", "原因"),
    )
    lines = [f"{label}：{task.get(key)}" for key, label in labels if task.get(key) not in (None, "")]
    return "\n".join(lines) if lines else json.dumps(task, ensure_ascii=False)


def _format_focus_section(focus: dict[str, Any]) -> str:
    goal = str(focus.get("objective") or focus.get("goal") or "").strip()
    lines = ["【专注目标】", f"目标：{goal}"]
    notes = focus.get("notes") if isinstance(focus.get("notes"), list) else []
    if notes:
        lines.append("最近笔记：")
        for note in notes[-5:]:
            if not isinstance(note, dict):
                continue
            text = str(note.get("text") or "").strip()
            if not text:
                continue
            prefix = ""
            try:
                at = float(note.get("at") or 0)
            except (TypeError, ValueError):
                at = 0.0
            if at > 0:
                prefix = datetime.fromtimestamp(at, tz=_BEIJING).strftime("%Y-%m-%d %H:%M")
            try:
                turn = int(note.get("turn") or 0)
            except (TypeError, ValueError):
                turn = 0
            if turn > 0:
                prefix = (prefix + " " if prefix else "") + f"第{turn}轮"
            lines.append(f"- {prefix + '：' if prefix else ''}{text}")
    else:
        lines.append("最近笔记：暂无")
    note = str(focus.get("note") or "").strip()
    if note:
        lines.append(f"上一轮笔记：{note}")
    try:
        failures = int(focus.get("fails", focus.get("failure_count")) or 0)
    except (TypeError, ValueError):
        failures = 0
    if failures > 0:
        lines.append(f"提醒：已经连续失败 {failures} 次，先换个做法或缩小目标")
    return "\n".join(lines)


def build_turn_context(
    *,
    snapshot: str = "",
    players: Iterable[Any] | None = None,
    allowed_tasks: Iterable[str] = (),
    task_catalog_text: str = "",
    recent_task: dict[str, Any] | None = None,
    trigger: str = TRIGGER_IDLE,
    now: float | None = None,
    focus: dict[str, Any] | None = None,
) -> str:
    stamp = time.time() if now is None else float(now)
    time_text = datetime.fromtimestamp(stamp, tz=_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    trigger_text = "一个任务刚刚结束" if trigger == TRIGGER_TASK_FINISHED else "角色空闲达到阈值"
    tasks = [str(t).strip() for t in allowed_tasks if str(t).strip()]

    if players is None:
        players_text = "在线玩家：未知"
    else:
        players_text = format_players_for_llm({"players": list(players)})

    if tasks:
        tasks_block = "\n".join(f"- {name}" for name in tasks)
        if task_catalog_text.strip():
            tasks_block += "\n" + task_catalog_text.strip()
    else:
        tasks_block = "无（当前不允许自主提交任务，只能去已登记地点、说一句话或什么都不做）"

    snapshot_block = str(snapshot or "").strip()
    if not snapshot_block:
        snapshot_block = SNAPSHOT_HEADER + "\n暂无快照"
    sections = [
        "【自主活动回合】",
        f"触发来源：{trigger_text}",
        f"当前时间：{time_text}（北京时间）",
        snapshot_block,
        "【在线玩家】\n" + players_text,
        "【最近任务结果】\n" + _format_recent_task(recent_task),
        "【允许自主执行的任务】\n" + tasks_block,
    ]
    if focus is not None:
        sections.append(_format_focus_section(focus))
        sections.append(
            "你正在围绕长期目标推进。每轮先写一行笔记，再写一行决定（不要输出解释、思考或其他内容）：\n"
            "第一行：NOTE <这一轮的进展或教训>（只当笔记，不会发给玩家；可以省略，插件会按决定补一条）\n"
            "第二行从下面选择一件事：\n"
            "1. 提交一个任务：TASK <任务名> <参数JSON>（任务名必须在允许自主执行的任务列表内且已注册；"
            "参数只填 region/place/count 这类语义参数，不能填坐标；没有参数写 {}）\n"
            "2. 去一个已登记地点：GO <地点名>（地点必须在已登记地点列表内，基础移动不受任务白名单限制）\n"
            "3. 主动对玩家说一句话：SAY <一句话>（或 TELL <一句话>）\n"
            "4. 什么都不做：只输出 SILENT\n"
            "5. 长期目标已经完成：DONE <一句话总结>\n"
            "普通文字和 NOTE 只会记成笔记，不会发到公屏或 QQ；只有 SAY/TELL 才会主动告诉玩家。"
            "一次只能做一件事。"
        )
    else:
        sections.append(
            "你只能选择下面四件事之一，并且只输出对应的一行（不要输出解释、思考或其他内容）：\n"
            "1. 提交一个任务：TASK <任务名> <参数JSON>（任务名必须在允许自主执行的任务列表内且已注册；"
            "参数只填 region/place/count 这类语义参数，不能填坐标；没有参数写 {}）\n"
            "2. 去一个已登记地点：GO <地点名>（地点必须在已登记地点列表内，基础移动不受任务白名单限制）\n"
            "3. 说一句话：SAY <一句话>\n"
            f"4. 什么都不做：只输出 {SILENT_TOKEN}\n"
            "一次只能做一件事。"
        )
    return "\n\n".join(sections)


def _meaningful_lines(raw: Any) -> list[str]:
    lines: list[str] = []
    for line in str(raw or "").splitlines():
        text = line.strip()
        if not text or text.startswith("```"):
            continue
        lines.append(text)
    return lines


def _strip_wrapping(text: str) -> str:
    return text.strip().strip("`").strip().strip("'\"").strip()


def _abandon(reason: str, note: str = "") -> AutonomyDecision:
    return AutonomyDecision(action=ACTION_ABANDON, reason=reason, note=note)


def default_note_for(decision: AutonomyDecision) -> str:
    """模型没写 NOTE 时按决定生成一条简短笔记。"""

    action = decision.action
    if action == ACTION_TASK:
        return f"提交任务 {decision.task}"
    if action == ACTION_GO_PLACE:
        return f"前往 {decision.place}"
    if action == ACTION_SAY:
        return f"对玩家说：{decision.text}"
    if action == ACTION_DONE:
        return f"目标完成：{decision.text}"
    if action == ACTION_SILENT:
        return "这轮没有动作"
    if decision.reason:
        return f"这轮没做成：{decision.reason}"
    return "这轮没有动作"


def _parse_focus_decision(
    lines: list[str],
    *,
    allowed_tasks: Iterable[str],
    registered_tasks: Iterable[str],
    places: Iterable[str],
) -> AutonomyDecision:
    notes: list[str] = []
    plain: list[str] = []
    decision_line = ""
    for line in lines:
        if _strip_wrapping(line).upper() == SILENT_TOKEN:
            decision_line = line
            break
        match_note = _NOTE_RE.match(line)
        if match_note:
            note_text = match_note.group(1).strip()
            if note_text:
                notes.append(note_text)
            continue
        match = _FOCUS_COMMAND_RE.match(line)
        if match:
            decision_line = line
            break
        plain.append(line)
    note_text = " ".join(part for part in (notes + plain) if part).strip()
    if not decision_line:
        return _abandon("模型没有输出决定", note_text)
    if _strip_wrapping(decision_line).upper() == SILENT_TOKEN:
        return AutonomyDecision(action=ACTION_SILENT, note=note_text)
    match = _FOCUS_COMMAND_RE.match(decision_line)
    if not match:
        return _abandon("无法解析模型决定", note_text)
    command = match.group(1).upper()
    rest = match.group(2).strip()
    if command == "SILENT":
        if rest:
            return _abandon("无法解析模型决定", note_text)
        return AutonomyDecision(action=ACTION_SILENT, note=note_text)
    if command in ("SAY", "TELL"):
        text = rest.strip()
        if not text:
            return _abandon(f"{command} 缺少内容", note_text)
        return AutonomyDecision(action=ACTION_SAY, text=text, note=note_text)
    if command == "DONE":
        summary = rest.strip()
        if not summary:
            return _abandon("DONE 缺少总结", note_text)
        return AutonomyDecision(action=ACTION_DONE, text=summary, note=note_text)
    if command == "GO":
        place = rest.strip()
        if not place:
            return _abandon("GO 缺少地点名", note_text)
        known_places = {str(name).strip() for name in places if str(name).strip()}
        if place not in known_places:
            return _abandon(f"地点 {place} 未登记", note_text)
        return AutonomyDecision(action=ACTION_GO_PLACE, place=place, note=note_text)
    if not rest:
        return _abandon("TASK 缺少任务名", note_text)
    parts = rest.split(None, 1)
    task_name = parts[0].strip()
    params_raw = parts[1].strip() if len(parts) > 1 else "{}"
    try:
        params = json.loads(params_raw or "{}")
    except json.JSONDecodeError:
        return _abandon("任务参数不是合法 JSON", note_text)
    if not isinstance(params, dict):
        return _abandon("任务参数必须是 JSON 对象", note_text)
    if any(str(key).strip().lower() in _COORD_KEYS for key in params):
        return _abandon("任务参数不能包含坐标", note_text)
    allowed = {str(name).strip() for name in allowed_tasks if str(name).strip()}
    if task_name not in allowed:
        return _abandon(f"任务 {task_name} 不在自主白名单", note_text)
    registered = {str(name).strip() for name in registered_tasks if str(name).strip()}
    if task_name not in registered:
        return _abandon(f"任务 {task_name} 不是已注册任务", note_text)
    return AutonomyDecision(action=ACTION_TASK, task=task_name, params=params, note=note_text)


def parse_decision(
    raw: Any,
    *,
    allowed_tasks: Iterable[str] = (),
    registered_tasks: Iterable[str] = (),
    places: Iterable[str] = (),
    focus: bool = False,
) -> AutonomyDecision:
    lines = _meaningful_lines(raw)
    if focus:
        return _parse_focus_decision(
            lines,
            allowed_tasks=allowed_tasks,
            registered_tasks=registered_tasks,
            places=places,
        )
    if not lines:
        return _abandon("模型没有输出决定")
    line = lines[0]
    if _strip_wrapping(line).upper() == SILENT_TOKEN:
        return AutonomyDecision(action=ACTION_SILENT)

    match = _COMMAND_RE.match(line)
    if not match:
        return _abandon("无法解析模型决定")
    command = match.group(1).upper()
    rest = match.group(2).strip()

    if command == "SAY":
        text = rest.strip()
        if not text:
            return _abandon("SAY 缺少内容")
        return AutonomyDecision(action=ACTION_SAY, text=text)

    if command == "GO":
        place = rest.strip()
        if not place:
            return _abandon("GO 缺少地点名")
        known_places = {str(name).strip() for name in places if str(name).strip()}
        if place not in known_places:
            return _abandon(f"地点 {place} 未登记")
        return AutonomyDecision(action=ACTION_GO_PLACE, place=place)

    if not rest:
        return _abandon("TASK 缺少任务名")
    parts = rest.split(None, 1)
    task_name = parts[0].strip()
    params_raw = parts[1].strip() if len(parts) > 1 else "{}"
    try:
        params = json.loads(params_raw or "{}")
    except json.JSONDecodeError:
        return _abandon("任务参数不是合法 JSON")
    if not isinstance(params, dict):
        return _abandon("任务参数必须是 JSON 对象")
    if any(str(key).strip().lower() in _COORD_KEYS for key in params):
        return _abandon("任务参数不能包含坐标")
    allowed = {str(name).strip() for name in allowed_tasks if str(name).strip()}
    if task_name not in allowed:
        return _abandon(f"任务 {task_name} 不在自主白名单")
    registered = {str(name).strip() for name in registered_tasks if str(name).strip()}
    if task_name not in registered:
        return _abandon(f"任务 {task_name} 不是已注册任务")
    return AutonomyDecision(action=ACTION_TASK, task=task_name, params=params)


def estimate_input_tokens(text: str) -> int:
    return max(1, (len(str(text or "")) + 1) // 2)


def reserve_turn_budget(
    budget: BudgetManager,
    call_id: str,
    *,
    max_input_tokens: int,
    max_output_tokens: int,
    now: float | None = None,
) -> Reservation:
    return budget.reserve(
        call_id,
        category="autonomous",
        other_input_tokens=max(0, int(max_input_tokens)),
        max_output_tokens=max(0, int(max_output_tokens)),
        now=now,
    )


def settle_turn_budget(
    budget: BudgetManager,
    call_id: str,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> bool:
    """按实际用量结算；拿不到完整用量时保留预留上限（等价于按上限扣减）。"""

    if input_tokens is None or output_tokens is None:
        budget.settle_unknown(call_id)
        return False
    budget.settle(call_id, max(0, int(input_tokens)), max(0, int(output_tokens)))
    return True


def _normalize_reply(raw: Any) -> ModelReply:
    if isinstance(raw, ModelReply):
        return raw
    if isinstance(raw, str):
        return ModelReply(raw)
    if isinstance(raw, dict):
        text = raw.get("text")
        if text is None:
            text = raw.get("content")
        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        return ModelReply(
            str(text or ""),
            raw.get("input_tokens", usage.get("input_tokens")),
            raw.get("output_tokens", usage.get("output_tokens")),
        )
    return ModelReply(str(raw or ""))


class AutonomyRunner:
    def __init__(
        self,
        config: AutonomyConfig,
        budget: BudgetManager,
        *,
        clock: Callable[[], float] = time.time,
        state: AutonomyState | None = None,
    ):
        self.config = config
        self.budget = budget
        self.clock = clock
        self.state = state if state is not None else AutonomyState()

    def check_trigger(
        self,
        *,
        character: Any,
        current_task: Any = None,
        players: Iterable[Any] | None = None,
        self_names: Iterable[str] = (),
    ) -> TriggerCheck:
        return check_trigger(
            self.config,
            character=character,
            budget=self.budget,
            now=self.clock(),
            current_task=current_task,
            players=players,
            last_turn_at=self.state.last_turn_at,
            self_names=self_names,
        )

    def note_task_result(self, task: dict[str, Any] | None) -> None:
        if isinstance(task, dict):
            self.state.last_task_result = dict(task)

    def _record(self, now: float, trigger: str, result: str, detail: str = "") -> None:
        self.state.last_turn_at = now
        self.state.last_trigger = trigger
        self.state.last_result = result
        self.state.last_detail = detail
        self.state.turns += 1

    async def run_turn(
        self,
        inputs: TurnInputs,
        decide: Callable[[str], Awaitable[Any]],
        *,
        max_input_tokens: int | None = None,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        call_id: str | None = None,
    ) -> TurnOutcome:
        now = self.clock()
        trigger = inputs.trigger or TRIGGER_IDLE
        check = check_trigger(
            self.config,
            character=inputs.character_status,
            budget=self.budget,
            now=now,
            current_task=inputs.current_task,
            players=inputs.players,
            last_turn_at=self.state.last_turn_at,
            self_names=inputs.self_names,
        )
        if not check.ok:
            return TurnOutcome(ran=False, trigger=trigger, reason=check.code, trigger_check=check)

        if inputs.recent_task is not None:
            self.note_task_result(inputs.recent_task)
        allowed = list(self.config.allowed_tasks if inputs.allowed_tasks is None else inputs.allowed_tasks)
        registered = list(inputs.registered_tasks or [])
        places = list(inputs.places or [])
        context = build_turn_context(
            snapshot=inputs.snapshot,
            players=inputs.players,
            allowed_tasks=allowed,
            task_catalog_text=inputs.task_catalog_text,
            recent_task=inputs.recent_task if inputs.recent_task is not None else self.state.last_task_result,
            trigger=trigger,
            now=now,
            focus=inputs.focus,
        )

        cid = str(call_id or f"autonomy-{uuid.uuid4().hex[:12]}").strip()
        input_cap = int(max_input_tokens) if max_input_tokens is not None else estimate_input_tokens(context)
        try:
            reservation = reserve_turn_budget(
                self.budget,
                cid,
                max_input_tokens=input_cap,
                max_output_tokens=max_output_tokens,
                now=now,
            )
        except BudgetExhausted:
            return TurnOutcome(
                ran=False,
                trigger=trigger,
                reason="budget_exhausted",
                call_id=cid,
                context=context,
                trigger_check=check,
            )

        try:
            raw = await decide(context)
            reply = _normalize_reply(raw)
        except Exception as exc:  # noqa: BLE001
            settle_turn_budget(self.budget, cid)
            self._record(now, trigger, "model_unavailable", f"{type(exc).__name__}: {exc}")
            return TurnOutcome(
                ran=True,
                trigger=trigger,
                reason="model_unavailable",
                call_id=cid,
                reserved_tokens=reservation.reserved,
                settled=False,
                context=context,
                trigger_check=check,
            )

        decision = parse_decision(
            reply.text,
            allowed_tasks=allowed,
            registered_tasks=registered,
            places=[str(p.get("name")) for p in places if isinstance(p, dict) and p.get("name")],
            focus=inputs.focus is not None,
        )
        settled = settle_turn_budget(
            self.budget,
            cid,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
        )
        self._record(now, trigger, decision.action, decision.reason)
        return TurnOutcome(
            ran=True,
            trigger=trigger,
            reason=decision.reason,
            decision=decision,
            call_id=cid,
            reserved_tokens=reservation.reserved,
            settled=settled,
            context=context,
            trigger_check=check,
        )
