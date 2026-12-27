"""自主长期目标（专注模式）：持久化、状态机、笔记、连续失败与上限暂停。

来源：astrbot_plugin_cogito
https://github.com/Kitsunegami-HI/astrbot_plugin_cogito
提交 12c227c24270b98f2918f9151843e3ac57bf75d0，Copyright (c) 2026 MagicFoxDemon，MIT 许可。
本项目改动摘要：沿用我方 ``data_dir/focus.json`` 落盘、原子替换、损坏移 ``.corrupt`` 与旧字段迁移；
采用 Cogito 的专注语义（总目标 objective、暂停原因 paused、连续失败 fails、上一轮笔记 note、
空转提醒 nudged、恢复后重新计时的轮数与时长），不引入 Cogito 的 SQLite 唤醒表、
游戏实例绑定与美元花费上限；保留我方状态标签、笔记历史与固定中文提醒文案。

长期目标落盘在 ``data_dir/focus.json``（临时文件 + 原子替换），损坏时移为
``.corrupt`` 备份并从空状态开始，不阻塞主流程。同一时刻只有一个长期目标处于
进行中或已暂停；每轮笔记最多保留最近 20 条；连续失败达到上限、或轮数/时长
达到上限时自动暂停并给出固定提醒文案。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import AutonomyConfig

FOCUS_ACTIVE = "active"
FOCUS_PAUSED = "paused"
FOCUS_COMPLETED = "completed"
FOCUS_STOPPED = "stopped"
FOCUS_STATUSES = (FOCUS_ACTIVE, FOCUS_PAUSED, FOCUS_COMPLETED, FOCUS_STOPPED)
FOCUS_OCCUPYING_STATUSES = (FOCUS_ACTIVE, FOCUS_PAUSED)
FOCUS_STATUS_LABELS = {
    FOCUS_ACTIVE: "进行中",
    FOCUS_PAUSED: "已暂停",
    FOCUS_COMPLETED: "已完成",
    FOCUS_STOPPED: "已叫停",
}

MIN_TURNS = 1
MAX_TURNS = 100
MIN_MINUTES = 1
MAX_MINUTES = 1440
MAX_NOTES = 20
MAX_TEXT = 240
NOTE_MAX = 800  # 上一轮笔记注入模型时的最大长度（同 Cogito NOTE_MAX）
FAIL_WARN = 3  # 连续失败达到该次数后提醒模型换做法（同 Cogito FAIL_WARN）
DESCRIBE_RECENT_NOTES = 5
SCHEMA_VERSION = 2
_BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class FocusResult:
    ok: bool
    focus: dict[str, Any] | None
    message: str = ""


@dataclass(frozen=True)
class FocusFailureResult:
    count: int = 0
    paused: bool = False
    reminder: str = ""


def _clean_text(value: Any, limit: int = MAX_TEXT) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: max(1, limit - 1)] + "…"
    return text


def failure_reminder(goal: str, count: int) -> str:
    reason = f"连续失败 {count} 次"
    return (
        f"【专注暂停】长期目标「{goal}」已经连续失败 {count} 次，"
        f"已自动暂停（暂停原因：{reason}）。需要时可以恢复或叫停。"
    )


def limit_reminder(goal: str, reason: str) -> str:
    return f"【专注暂停】长期目标「{goal}」{reason}，已自动暂停。需要时可以恢复或叫停。"


def idle_reminder(goal: str, reason: str) -> str:
    return f"【专注暂停】长期目标「{goal}」{reason}，已自动暂停。需要时可以恢复或叫停。"


def build_focus_block(
    focus: dict[str, Any],
    *,
    wake_turn: bool,
    failure_limit: int = 0,
    allowed_tasks: Iterable[str] = (),
    autonomy_turn: bool = False,
) -> str:
    """本轮临时注入的专注块（不写入会话历史，语义对齐 Cogito ``_focus_block``）。"""

    goal = str(focus.get("objective") or focus.get("goal") or "").strip()
    lines = [f"你正在专注模式里，自己持续地玩 Minecraft。总目标：{goal}"]
    if wake_turn:
        lines.append(
            "这一轮是游戏事件触发的。你这一轮的文字回复不会发给用户，只作为你自己的笔记留在记录里："
            "简短写下现在的情况、下一步打算和理由，然后下一行写决定：TASK 任务名 {参数}、GO 地点名、SAY 内容或 SILENT。"
            "有重要进展、遇到危险、或者需要用户决定的事，用 mc_tell_user 告诉用户；不用每一步都说。"
        )
        if autonomy_turn:
            lines.append(
                "这一轮只开放只读观察工具 mc_status、mc_observe 与 mc_tell_user、mc_focus_end，其余动作写成决定行。"
            )
        else:
            lines.append("这一轮也可以直接调用角色工具（如 mc_status、mc_observe 观察周围）。")
        allowed = [str(name).strip() for name in allowed_tasks if str(name).strip()]
        if allowed:
            lines.append(
                "TASK 只能选自主白名单里的任务：" + "、".join(allowed) + "；白名单外的会被拒绝并计入失败。"
            )
        else:
            lines.append("当前自主白名单为空：这一轮不要写 TASK，只能 GO、SAY 或 SILENT。")
    else:
        lines.append("这一轮是用户发来的消息：照常回复用户。专注模式不受影响，回复完接着玩。")
    try:
        fails = int(focus.get("fails", focus.get("failure_count")) or 0)
    except (TypeError, ValueError):
        fails = 0
    if fails > 0:
        if fails >= FAIL_WARN:
            extra = f"连续 {failure_limit} 个没做成时专注模式会自动暂停。" if failure_limit > 0 else ""
            lines.append(
                f"注意：你已经连续失败 {fails} 次。不要再下同样的目标：先看清原因，"
                f"换个做法或者先准备好缺的东西；实在做不下去，用 mc_tell_user 问用户，或者退出专注。" + extra
            )
        else:
            lines.append(f"提醒：已经连续失败 {fails} 次，先换个做法或缩小目标")
    note = str(focus.get("note") or "").strip()
    if note:
        lines.append(f"你上一轮写的笔记：{note}")
    lines.append(
        "总目标完成了、做不下去了、或者用户要你停下时，调用 mc_focus_end 或 mc_character(focus_stop) 退出专注模式。"
    )
    return "<minecraft_focus>\n" + "\n".join(lines) + "\n</minecraft_focus>"


def _status_label(status: Any) -> str:
    return FOCUS_STATUS_LABELS.get(str(status or ""), str(status or "未知"))


def _format_time(stamp: Any) -> str:
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return ""
    return datetime.fromtimestamp(value, tz=_BEIJING).strftime("%Y-%m-%d %H:%M")


def _format_note(note: dict[str, Any]) -> str:
    text = str(note.get("text") or "").strip()
    if not text:
        return ""
    at = _format_time(note.get("at"))
    turn = note.get("turn")
    prefix = ""
    if at:
        prefix += at
    if turn:
        prefix += (" " if prefix else "") + f"第{turn}轮"
    return f"{prefix}：{text}" if prefix else text


class FocusManager:
    """长期目标的持久化状态机（文件落盘，原子替换，读坏安全降级）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        config: AutonomyConfig | None = None,
        clock: Callable[[], float] = time.time,
        audit: Any | None = None,
    ):
        self.path = Path(path)
        self.config = config or AutonomyConfig()
        self.clock = clock
        self.audit = audit
        self.last_error = ""
        self._focus: dict[str, Any] | None = None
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
            if not isinstance(data, dict) or "focus" not in data:
                raise ValueError("focus.json 结构不合法")
            item = data.get("focus")
            if item is None:
                self._focus = None
                return
            focus = self._sanitize(item)
            if focus is None:
                raise ValueError("focus.json 记录不合法")
            self._focus = focus
            legacy = not isinstance(item, dict) or "objective" not in item or int(data.get("version") or 1) < SCHEMA_VERSION
            if legacy:
                self._audit({"kind": "focus.migrated", "from_version": int(data.get("version") or 1)})
                self._save()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._focus = None
            self._audit({"kind": "focus.load.degraded", "error": self.last_error[:160]})
            self._quarantine()

    def _quarantine(self) -> None:
        try:
            if not self.path.exists():
                return
            backup = self.path.with_name(f"{self.path.name}.corrupt")
            os.replace(self.path, backup)
        except OSError:
            pass

    def _sanitize(self, item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        objective = _clean_text(
            item.get("objective") if item.get("objective") is not None else item.get("goal")
        )
        status = str(item.get("status") or "").strip().lower()
        paused_raw = item.get("paused")
        if status not in FOCUS_STATUSES:
            if isinstance(paused_raw, str):
                status = FOCUS_PAUSED if paused_raw.strip() else FOCUS_ACTIVE
            else:
                status = FOCUS_ACTIVE
        if not objective or status not in FOCUS_STATUSES:
            return None
        paused = _clean_text(paused_raw) if isinstance(paused_raw, str) else ""
        if status == FOCUS_PAUSED and not paused:
            paused = _clean_text(item.get("reason")) or "已暂停"
        if status != FOCUS_PAUSED:
            paused = ""
        try:
            turns = max(0, int(item.get("turns") if item.get("turns") is not None else item.get("run_turns") or 0))
            run_turns = max(0, int(item.get("run_turns") if item.get("run_turns") is not None else turns or 0))
            fails = max(0, int(item.get("fails") if item.get("fails") is not None else item.get("failure_count") or 0))
            nudged = 1 if int(item.get("nudged") or 0) else 0
        except (TypeError, ValueError):
            turns = run_turns = fails = nudged = 0
        if run_turns == 0 and turns > 0:
            run_turns = turns
        try:
            created_at = float(item.get("created_at") or 0.0)
            updated_at = float(item.get("updated_at") or created_at)
            run_since = float(item.get("run_since") or item.get("started_at") or updated_at or created_at)
        except (TypeError, ValueError):
            created_at = updated_at = run_since = 0.0
        if run_since <= 0:
            run_since = updated_at or created_at
        max_turns = self._sanitize_limit(
            item.get("max_turns"), self.config.focus_max_turns, MIN_TURNS, MAX_TURNS
        )
        max_minutes = self._sanitize_limit(
            item.get("max_minutes"), self.config.focus_max_minutes, MIN_MINUTES, MAX_MINUTES
        )
        notes: list[dict[str, Any]] = []
        raw_notes = item.get("notes")
        if isinstance(raw_notes, list):
            for raw in raw_notes[-MAX_NOTES:]:
                if not isinstance(raw, dict):
                    continue
                text = _clean_text(raw.get("text"))
                if not text:
                    continue
                try:
                    turn = int(raw.get("turn") or 0)
                except (TypeError, ValueError):
                    turn = 0
                try:
                    at = float(raw.get("at") or 0.0)
                except (TypeError, ValueError):
                    at = 0.0
                notes.append({"at": at, "turn": max(0, turn), "text": text})
        note = _clean_text(item.get("note"), NOTE_MAX)
        if not note and notes:
            note = notes[-1]["text"]
        reason = _clean_text(item.get("reason")) if item.get("reason") is not None else paused
        if status == FOCUS_PAUSED:
            reason = paused or reason
        return {
            "focus_id": str(item.get("focus_id") or "").strip() or f"f-{uuid.uuid4().hex[:8]}",
            "objective": objective,
            "goal": objective,
            "status": status,
            "paused": paused,
            "reason": reason,
            "summary": _clean_text(item.get("summary")),
            "max_turns": max_turns,
            "max_minutes": max_minutes,
            "turns": turns,
            "run_turns": run_turns,
            "fails": fails,
            "failure_count": fails,
            "nudged": nudged,
            "note": note,
            "notes": notes,
            "run_since": run_since,
            "started_at": run_since,
            "created_at": created_at,
            "updated_at": updated_at,
        }

    @staticmethod
    def _sanitize_limit(value: Any, default: int, low: int, high: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return number if low <= number <= high else default

    def _save(self) -> bool:
        payload = {"version": SCHEMA_VERSION, "focus": self._focus}
        tmp_path = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".focus-", suffix=".tmp", dir=str(self.path.parent))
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
            self._audit({"kind": "focus.save.failed", "error": self.last_error[:160]})
            return False

    # ------------------------------------------------------------------ helpers
    def _copy(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._focus) if self._focus is not None else None

    def _result(self, ok: bool, message: str = "") -> FocusResult:
        return FocusResult(ok, self._copy(), message)

    @staticmethod
    def _sync_aliases(focus: dict[str, Any]) -> None:
        focus["goal"] = focus.get("objective", "")
        focus["failure_count"] = int(focus.get("fails") or 0)
        if "run_turns" not in focus:
            focus["run_turns"] = int(focus.get("turns") or 0)
        focus["started_at"] = focus.get("run_since", focus.get("started_at", 0.0))

    def _append_note_raw(self, text: str, *, turn: int | None = None, replace_same_turn: bool = False) -> str:
        cleaned = _clean_text(text, NOTE_MAX)
        if not cleaned or self._focus is None:
            return ""
        history_text = _clean_text(cleaned)
        notes = self._focus.get("notes") if isinstance(self._focus.get("notes"), list) else []
        note_turn = int(turn if turn is not None else self._focus.get("turns") or 0)
        entry = {"at": self.clock(), "turn": note_turn, "text": history_text}
        if replace_same_turn and notes and isinstance(notes[-1], dict) and int(notes[-1].get("turn") or 0) == note_turn:
            notes[-1] = entry
        else:
            notes.append(entry)
        self._focus["notes"] = notes[-MAX_NOTES:]
        self._focus["note"] = cleaned
        self._focus["updated_at"] = self.clock()
        return cleaned

    # ------------------------------------------------------------------ queries
    def current(self) -> dict[str, Any] | None:
        return self._copy()

    def active(self) -> dict[str, Any] | None:
        if self._focus is not None and self._focus.get("status") == FOCUS_ACTIVE:
            return self._copy()
        return None

    def last_note(self) -> str:
        return str(self._focus.get("note") or "") if self._focus is not None else ""

    def describe(self) -> str:
        focus = self._focus
        if focus is None:
            return "当前没有长期目标。"
        lines = [
            f"长期目标：{focus['objective']}",
            f"状态：{_status_label(focus['status'])}",
            f"轮数：{int(focus.get('turns') or 0)}",
        ]
        if focus.get("reason"):
            lines.append(f"暂停原因：{focus['reason']}")
        if focus.get("summary"):
            lines.append(f"总结：{focus['summary']}")
        if focus.get("note"):
            lines.append(f"上一轮笔记：{focus['note']}")
        notes = focus.get("notes") if isinstance(focus.get("notes"), list) else []
        if notes:
            recent = notes[-DESCRIBE_RECENT_NOTES:]
            lines.append("最近笔记：")
            for note in recent:
                rendered = _format_note(note)
                if rendered:
                    lines.append(f"- {rendered}")
        else:
            lines.append("最近笔记：暂无")
        return "\n".join(lines)

    # ------------------------------------------------------------------ mutations
    def set_goal(
        self,
        goal: Any,
        *,
        max_turns: Any = None,
        max_minutes: Any = None,
    ) -> FocusResult:
        text = _clean_text(goal)
        if not text:
            return self._result(False, "长期目标不能为空")
        if self._focus is not None and self._focus["status"] in FOCUS_OCCUPYING_STATUSES:
            return self._result(False, "已有未结束的长期目标，先完成或叫停")
        turns_limit, err = self._check_limit(max_turns, self.config.focus_max_turns, MIN_TURNS, MAX_TURNS, "max_turns")
        if err:
            return self._result(False, err)
        minutes_limit, err = self._check_limit(
            max_minutes, self.config.focus_max_minutes, MIN_MINUTES, MAX_MINUTES, "max_minutes"
        )
        if err:
            return self._result(False, err)
        now = self.clock()
        focus = {
            "focus_id": f"f-{uuid.uuid4().hex[:8]}",
            "objective": text,
            "goal": text,
            "status": FOCUS_ACTIVE,
            "paused": "",
            "reason": "",
            "summary": "",
            "max_turns": turns_limit,
            "max_minutes": minutes_limit,
            "turns": 0,
            "run_turns": 0,
            "fails": 0,
            "failure_count": 0,
            "nudged": 0,
            "note": "",
            "notes": [],
            "run_since": now,
            "started_at": now,
            "created_at": now,
            "updated_at": now,
        }
        self._focus = focus
        self._save()
        self._audit({
            "kind": "focus.created",
            "focus_id": focus["focus_id"],
            "goal": text,
            "max_turns": turns_limit,
            "max_minutes": minutes_limit,
        })
        return self._result(True, "已设置长期目标")

    @staticmethod
    def _check_limit(
        value: Any, default: int, low: int, high: int, name: str
    ) -> tuple[int, str]:
        if value is None or value == "":
            return default, ""
        if isinstance(value, bool):
            return 0, f"{name} 必须是整数"
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 0, f"{name} 必须是整数"
        if number != value and not isinstance(value, str):
            return 0, f"{name} 必须是整数"
        if not (low <= number <= high):
            return 0, f"{name} 必须在 {low}–{high} 之间"
        return number, ""

    def pause(self, reason: Any = "", *, trigger: str = "manual") -> FocusResult:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            if self._focus is not None and self._focus["status"] == FOCUS_PAUSED:
                return self._result(False, "长期目标已经暂停")
            return self._result(False, "当前没有进行中的长期目标")
        note = _clean_text(reason) or "已暂停"
        now = self.clock()
        self._focus["status"] = FOCUS_PAUSED
        self._focus["paused"] = note
        self._focus["reason"] = note
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.paused",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
            "reason": note,
            "trigger": trigger,
        })
        return self._result(True, "已暂停长期目标")

    def resume(self) -> FocusResult:
        if self._focus is None:
            return self._result(False, "当前没有长期目标")
        if self._focus["status"] != FOCUS_PAUSED:
            return self._result(False, "只有已暂停的长期目标可以恢复")
        now = self.clock()
        self._focus["status"] = FOCUS_ACTIVE
        self._focus["paused"] = ""
        self._focus["reason"] = ""
        self._focus["turns"] = 0
        self._focus["run_turns"] = 0
        self._focus["fails"] = 0
        self._focus["failure_count"] = 0
        self._focus["nudged"] = 0
        self._focus["run_since"] = now
        self._focus["started_at"] = now
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.resumed",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
        })
        return self._result(True, "已恢复长期目标，轮数、时长与连续失败次数重新计算")

    def stop(self, reason: Any = "") -> FocusResult:
        if self._focus is None:
            return self._result(False, "当前没有长期目标")
        if self._focus["status"] not in FOCUS_OCCUPYING_STATUSES:
            return self._result(False, "长期目标已经结束")
        note = _clean_text(reason) or "已叫停"
        now = self.clock()
        self._focus["status"] = FOCUS_STOPPED
        self._focus["paused"] = ""
        self._focus["reason"] = note
        self._focus["nudged"] = 0
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.stopped",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
            "reason": note,
        })
        return self._result(True, "已叫停长期目标")

    def pause_if_limit_reached(self) -> dict[str, Any] | None:
        """在下一轮开始前检查轮数与时长上限；达到则暂停并返回固定提醒。

        不做美元花费上限：我方预算按 token 计，没有等价的美元数据源。
        """

        focus = self._focus
        if focus is None or focus["status"] != FOCUS_ACTIVE:
            return None
        reason = ""
        run_turns = int(focus.get("run_turns", focus.get("turns")) or 0)
        if run_turns >= int(focus.get("max_turns") or MAX_TURNS):
            reason = f"达到最多 {int(focus.get('max_turns'))} 轮上限"
        else:
            run_since = float(focus.get("run_since", focus.get("started_at")) or self.clock())
            elapsed = self.clock() - run_since
            if elapsed >= int(focus.get("max_minutes") or MAX_MINUTES) * 60:
                reason = f"达到最长 {int(focus.get('max_minutes'))} 分钟上限"
        if not reason:
            return None
        result = self.pause(reason, trigger="limit")
        return {
            "reason": reason,
            "reminder": limit_reminder(str(focus["objective"]), reason),
            "focus": result.focus,
        }

    def record_turn(self) -> int:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return 0
        self._focus["turns"] = int(self._focus.get("turns") or 0) + 1
        self._focus["run_turns"] = int(self._focus.get("run_turns") or 0) + 1
        self._focus["updated_at"] = self.clock()
        self._save()
        return int(self._focus["turns"])

    def add_note(self, text: Any, *, turn: int | None = None) -> str:
        note = self._append_note_raw(str(text or ""), turn=turn, replace_same_turn=True)
        if not note:
            return ""
        self._save()
        self._audit({
            "kind": "focus.note",
            "focus_id": self._focus["focus_id"],
            "turn": int(turn if turn is not None else self._focus.get("turns") or 0),
            "text": _clean_text(note),
        })
        return note

    def record_reply_note(self, text: Any, *, turn: int | None = None) -> str:
        """事件触发的专注回合：模型整段回复只作为本轮笔记保存。"""

        cleaned = _clean_text(text, NOTE_MAX)
        if not cleaned or self._focus is None:
            return ""
        return self.add_note(cleaned, turn=turn)

    def mark_nudged(self) -> None:
        if self._focus is None:
            return
        self._focus["nudged"] = 1
        self._focus["updated_at"] = self.clock()
        self._save()

    def clear_nudged(self) -> None:
        if self._focus is None or not self._focus.get("nudged"):
            return
        self._focus["nudged"] = 0
        self._focus["updated_at"] = self.clock()
        self._save()

    def complete(self, summary: Any = "") -> FocusResult:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return self._result(False, "当前没有进行中的长期目标")
        text = _clean_text(summary) or "长期目标已完成"
        self._append_note_raw(text, replace_same_turn=True)
        self._focus["status"] = FOCUS_COMPLETED
        self._focus["paused"] = ""
        self._focus["summary"] = text
        self._focus["reason"] = ""
        self._focus["nudged"] = 0
        self._save()
        self._audit({
            "kind": "focus.completed",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
            "summary": text,
        })
        return self._result(True, "长期目标已完成")

    def record_failure(self, detail: Any = "") -> FocusFailureResult:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return FocusFailureResult()
        now = self.clock()
        count = int(self._focus.get("fails") or 0) + 1
        self._focus["fails"] = count
        self._focus["failure_count"] = count
        self._focus["updated_at"] = now
        self._audit({
            "kind": "focus.failure",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
            "count": count,
            "detail": _clean_text(detail, 120),
        })
        limit = int(self.config.focus_failure_limit)
        if count < limit:
            self._save()
            return FocusFailureResult(count=count, paused=False)
        reason = f"连续失败 {count} 次"
        self._focus["status"] = FOCUS_PAUSED
        self._focus["paused"] = reason
        self._focus["reason"] = reason
        self._save()
        self._audit({
            "kind": "focus.paused",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
            "reason": reason,
            "trigger": "failure_limit",
        })
        return FocusFailureResult(
            count=count,
            paused=True,
            reminder=failure_reminder(str(self._focus["objective"]), count),
        )

    def record_success(self) -> None:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return
        if int(self._focus.get("fails") or 0) == 0:
            return
        self._focus["fails"] = 0
        self._focus["failure_count"] = 0
        self._focus["updated_at"] = self.clock()
        self._save()
        self._audit({
            "kind": "focus.recovered",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["objective"],
        })
