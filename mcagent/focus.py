"""自主长期目标（专注模式）：持久化、状态机、笔记、连续失败与上限暂停。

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
from typing import Any, Callable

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
DESCRIBE_RECENT_NOTES = 5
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
        goal = _clean_text(item.get("goal"))
        status = str(item.get("status") or "").strip().lower()
        if not goal or status not in FOCUS_STATUSES:
            return None
        try:
            turns = max(0, int(item.get("turns") or 0))
            failure_count = max(0, int(item.get("failure_count") or 0))
        except (TypeError, ValueError):
            turns = 0
            failure_count = 0
        try:
            created_at = float(item.get("created_at") or 0.0)
            updated_at = float(item.get("updated_at") or created_at)
            started_at = float(item.get("started_at") or updated_at or created_at)
        except (TypeError, ValueError):
            created_at = updated_at = started_at = 0.0
        if started_at <= 0:
            started_at = updated_at or created_at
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
        return {
            "focus_id": str(item.get("focus_id") or "").strip() or f"f-{uuid.uuid4().hex[:8]}",
            "goal": goal,
            "status": status,
            "reason": _clean_text(item.get("reason")),
            "summary": _clean_text(item.get("summary")),
            "max_turns": max_turns,
            "max_minutes": max_minutes,
            "turns": turns,
            "failure_count": failure_count,
            "notes": notes,
            "started_at": started_at,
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
        payload = {"version": 1, "focus": self._focus}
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

    def _append_note_raw(self, text: str, *, turn: int | None = None) -> str:
        note = _clean_text(text)
        if not note or self._focus is None:
            return ""
        notes = self._focus.get("notes") if isinstance(self._focus.get("notes"), list) else []
        notes.append({
            "at": self.clock(),
            "turn": int(turn if turn is not None else self._focus.get("turns") or 0),
            "text": note,
        })
        self._focus["notes"] = notes[-MAX_NOTES:]
        self._focus["updated_at"] = self.clock()
        return note

    # ------------------------------------------------------------------ queries
    def current(self) -> dict[str, Any] | None:
        return self._copy()

    def active(self) -> dict[str, Any] | None:
        if self._focus is not None and self._focus.get("status") == FOCUS_ACTIVE:
            return self._copy()
        return None

    def describe(self) -> str:
        focus = self._focus
        if focus is None:
            return "当前没有长期目标。"
        lines = [
            f"长期目标：{focus['goal']}",
            f"状态：{_status_label(focus['status'])}",
            f"轮数：{int(focus.get('turns') or 0)}",
        ]
        if focus.get("reason"):
            lines.append(f"暂停原因：{focus['reason']}")
        if focus.get("summary"):
            lines.append(f"总结：{focus['summary']}")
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
            "goal": text,
            "status": FOCUS_ACTIVE,
            "reason": "",
            "summary": "",
            "max_turns": turns_limit,
            "max_minutes": minutes_limit,
            "turns": 0,
            "failure_count": 0,
            "notes": [],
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
        self._focus["reason"] = note
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.paused",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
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
        self._focus["reason"] = ""
        self._focus["turns"] = 0
        self._focus["failure_count"] = 0
        self._focus["started_at"] = now
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.resumed",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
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
        self._focus["reason"] = note
        self._focus["updated_at"] = now
        self._save()
        self._audit({
            "kind": "focus.stopped",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
            "reason": note,
        })
        return self._result(True, "已叫停长期目标")

    def pause_if_limit_reached(self) -> dict[str, Any] | None:
        """在下一轮开始前检查轮数与时长上限；达到则暂停并返回固定提醒。"""

        focus = self._focus
        if focus is None or focus["status"] != FOCUS_ACTIVE:
            return None
        reason = ""
        if int(focus.get("turns") or 0) >= int(focus.get("max_turns") or MAX_TURNS):
            reason = f"达到最多 {int(focus.get('max_turns'))} 轮上限"
        else:
            elapsed = self.clock() - float(focus.get("started_at") or self.clock())
            if elapsed >= int(focus.get("max_minutes") or MAX_MINUTES) * 60:
                reason = f"达到最长 {int(focus.get('max_minutes'))} 分钟上限"
        if not reason:
            return None
        result = self.pause(reason, trigger="limit")
        return {
            "reason": reason,
            "reminder": limit_reminder(str(focus["goal"]), reason),
            "focus": result.focus,
        }

    def record_turn(self) -> int:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return 0
        self._focus["turns"] = int(self._focus.get("turns") or 0) + 1
        self._focus["updated_at"] = self.clock()
        self._save()
        return int(self._focus["turns"])

    def add_note(self, text: Any, *, turn: int | None = None) -> str:
        note = self._append_note_raw(str(text or ""), turn=turn)
        if not note:
            return ""
        self._save()
        self._audit({
            "kind": "focus.note",
            "focus_id": self._focus["focus_id"],
            "turn": int(turn if turn is not None else self._focus.get("turns") or 0),
            "text": note,
        })
        return note

    def complete(self, summary: Any = "") -> FocusResult:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return self._result(False, "当前没有进行中的长期目标")
        text = _clean_text(summary) or "长期目标已完成"
        self._append_note_raw(text)
        self._focus["status"] = FOCUS_COMPLETED
        self._focus["summary"] = text
        self._focus["reason"] = ""
        self._save()
        self._audit({
            "kind": "focus.completed",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
            "summary": text,
        })
        return self._result(True, "长期目标已完成")

    def record_failure(self, detail: Any = "") -> FocusFailureResult:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return FocusFailureResult()
        now = self.clock()
        count = int(self._focus.get("failure_count") or 0) + 1
        self._focus["failure_count"] = count
        self._focus["updated_at"] = now
        self._audit({
            "kind": "focus.failure",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
            "count": count,
            "detail": _clean_text(detail, 120),
        })
        limit = int(self.config.focus_failure_limit)
        if count < limit:
            self._save()
            return FocusFailureResult(count=count, paused=False)
        reason = f"连续失败 {count} 次"
        self._focus["status"] = FOCUS_PAUSED
        self._focus["reason"] = reason
        self._save()
        self._audit({
            "kind": "focus.paused",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
            "reason": reason,
            "trigger": "failure_limit",
        })
        return FocusFailureResult(
            count=count,
            paused=True,
            reminder=failure_reminder(str(self._focus["goal"]), count),
        )

    def record_success(self) -> None:
        if self._focus is None or self._focus["status"] != FOCUS_ACTIVE:
            return
        if int(self._focus.get("failure_count") or 0) == 0:
            return
        self._focus["failure_count"] = 0
        self._focus["updated_at"] = self.clock()
        self._save()
        self._audit({
            "kind": "focus.recovered",
            "focus_id": self._focus["focus_id"],
            "goal": self._focus["goal"],
        })
