"""Single player-task state machine (G01 / G08 / G12).

Only one world-changing task may be active at a time (no hidden queue).
Repeated submissions with the same task id are idempotent; the same id with a
different goal is rejected. Stopped tasks never auto-resume. A write action
whose receipt is lost becomes ``unknown_result`` and can only be resolved by
verification, never by re-sending blindly.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

ACTIVE_STATUSES = ("pending", "running", "paused", "unknown_result")
# 占根任务槽的状态：paused 不占槽（暂停的任务留在表里，仍可查询和叫停，但不阻止提交新任务）。
SLOT_STATUSES = ("pending", "running", "unknown_result")
FINAL_STATUSES = ("completed", "stopped", "rejected", "missing_skill", "failed")
ORIGIN_KINDS = ("", "qq", "mc", "mc_event", "autonomous")


@dataclass(frozen=True)
class TaskResult:
    ok: bool
    created: bool
    task: dict[str, Any] | None
    message: str = ""


class TaskManager:
    def __init__(self, state, clock: Callable[[], float] = time.time, stop_hook: Callable[[str], Any] | None = None):
        self.state = state
        self.clock = clock
        # 停止信号唯一出口：任务转为 stopped 时立即直连执行后端（mcagent-body 的 /stop），
        # 不排在模型请求或任务轮询之后（ADR 0001 §2.3）。由阶段 6 接线注入。
        self.stop_hook = stop_hook

    # ------------------------------------------------------------------ queries
    def get(self, task_id: str) -> dict[str, Any] | None:
        rows = self.state.query("SELECT * FROM task WHERE task_id=?", (task_id,))
        return dict(rows[0]) if rows else None

    def list_tasks(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.state.query("SELECT * FROM task ORDER BY created_at, task_id")]

    def active_task(self, source: str | None = None) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in SLOT_STATUSES)
        sql = f"SELECT * FROM task WHERE status IN ({placeholders})"
        params: list[Any] = list(SLOT_STATUSES)
        if source is not None:
            sql += " AND source=?"
            params.append(str(source))
        rows = self.state.query(sql + " ORDER BY created_at, task_id LIMIT 1", tuple(params))
        return dict(rows[0]) if rows else None

    def unnotified_final_tasks(self) -> list[dict[str, Any]]:
        """自然结束（成功/失败/缺料停下）且尚未通知、有发起处的根任务。"""

        rows = self.state.query(
            """
            SELECT * FROM task
            WHERE notified=0 AND origin_kind!=''
              AND (status IN ('completed', 'failed') OR (status='paused' AND run_status='blocked'))
            ORDER BY updated_at, task_id
            """
        )
        return [dict(r) for r in rows]

    def mark_notified(self, task_id: str) -> bool:
        with self.state.transaction() as conn:
            cur = conn.execute(
                "UPDATE task SET notified=1 WHERE task_id=? AND notified=0",
                (str(task_id),),
            )
            return cur.rowcount == 1

    def set_notify_detail(self, task_id: str, detail: str) -> TaskResult:
        text = str(detail or "").strip()
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if not text:
            return TaskResult(False, False, task, "通知摘要为空")
        with self.state.transaction() as conn:
            conn.execute("UPDATE task SET notify_detail=? WHERE task_id=?", (text, task_id))
        return TaskResult(True, False, self.get(task_id), "")

    # ------------------------------------------------------------------ mutations
    def submit(
        self,
        *,
        task_id: str,
        source: str,
        requester: str,
        goal: str,
        world: str = "",
        dimension: str = "",
        action_scope: str = "",
        quantity: int = 1,
        evidence_ref: str = "",
        origin_kind: str = "",
        origin_ref: str = "",
    ) -> TaskResult:
        tid = str(task_id or "").strip()
        text_goal = str(goal or "").strip()
        if not tid or not text_goal:
            return TaskResult(False, False, None, "缺少任务号或目标")
        if source not in {"user", "autonomous"}:
            return TaskResult(False, False, None, "来源必须是 user 或 autonomous")
        kind = str(origin_kind or "").strip().lower()
        if kind not in ORIGIN_KINDS:
            return TaskResult(False, False, None, "发起处必须是 qq、mc、mc_event 或 autonomous")
        existing = self.get(tid)
        if existing is not None:
            if existing["goal"] != text_goal:
                return TaskResult(False, False, existing, "同号不同目标，拒绝")
            return TaskResult(True, False, existing, "已存在相同任务")
        # 一条用户根任务和一条自主根任务可以并存（用户任务由执行层按优先级抢占自主任务）；
        # 同来源之间仍只允许一条，自主任务不得抢占用户任务。
        if source == "user":
            if self.active_task("user") is not None:
                return TaskResult(False, False, None, "正在执行其他任务")
        elif self.active_task() is not None:
            return TaskResult(False, False, None, "正在执行其他任务")
        now = self.clock()
        with self.state.transaction() as conn:
            conn.execute(
                """
                INSERT INTO task(task_id, source, requester, world, dimension, goal, action_scope,
                                 quantity, status, remaining_count, evidence_ref,
                                 origin_kind, origin_ref, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (tid, source, requester, world, dimension, text_goal, action_scope,
                 int(quantity), int(quantity), evidence_ref,
                 kind, str(origin_ref or "").strip(), now, now),
            )
        return TaskResult(True, True, self.get(tid), "已创建")

    def _update(self, task_id: str, only_from: tuple[str, ...], **fields) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] not in only_from:
            return TaskResult(False, False, task, f"当前状态 {task['status']} 不允许该操作")
        if "status" in fields and fields["status"] in ACTIVE_STATUSES and fields["status"] != "running":
            pass
        fields["updated_at"] = self.clock()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.state.transaction() as conn:
            cur = conn.execute(
                f"UPDATE task SET {cols} WHERE task_id=? AND status=?",
                (*fields.values(), task_id, task["status"]),
            )
            if cur.rowcount != 1:
                return TaskResult(False, False, self.get(task_id), "状态已变化")
        return TaskResult(True, False, self.get(task_id), "")

    def start(self, task_id: str, *, skill_version: str) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] != "pending":
            return TaskResult(False, False, task, f"任务状态 {task['status']} 不能开始")
        if task["source"] == "user":
            other = self.active_task("user")
        else:
            other = self.active_task()
        if other is not None and other["task_id"] != task_id:
            return TaskResult(False, False, task, "正在执行其他任务")
        return self._update(task_id, ("pending",), status="running", skill_version=skill_version)

    def reject(self, task_id: str, reason: str) -> TaskResult:
        return self._update(task_id, ("pending",), status="rejected", reason=reason)

    def missing_skill(self, task_id: str, needed: str) -> TaskResult:
        return self._update(task_id, ("pending",), status="missing_skill", reason=f"缺少技能：{needed}")

    def fail(self, task_id: str, reason: str) -> TaskResult:
        """Mark a non-final task failed (e.g. backend rejected before any write).

        ``unknown_result`` tasks must be resolved by verification first.
        """

        return self._update(task_id, ("pending", "running", "paused"), status="failed", reason=reason)

    def pause(self, task_id: str, reason: str) -> TaskResult:
        return self._update(task_id, ("running",), status="paused", reason=reason)

    def resume(self, task_id: str, *, allowed: bool) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] != "paused":
            return TaskResult(False, False, task, "只有暂停的任务可以继续")
        if not allowed:
            return TaskResult(False, False, task, "复核未通过，保持暂停")
        return self._update(task_id, ("paused",), status="running", reason="")

    def stop(self, task_id: str) -> TaskResult:
        result = self._update(task_id, ACTIVE_STATUSES, status="stopped", stop_requested=1)
        if result.ok and self.stop_hook is not None:
            # 状态先落库再发停止信号：即使信号发送失败，任务也不得自动恢复，
            # 由调用方通过 /status 回查角色是否已停（不重发写动作）。
            try:
                self.stop_hook(task_id)
            except Exception as exc:  # noqa: BLE001
                return TaskResult(
                    True, result.created, result.task,
                    f"已标记停止，但停止信号发送失败：{type(exc).__name__}（需用 /status 回查）",
                )
        return result

    def mark_step(self, task_id: str, step: str, *, intent_emitted: bool = False) -> TaskResult:
        fields: dict[str, Any] = {"last_verified_step": step}
        if intent_emitted:
            fields["intent_emitted"] = 1
        return self._update(task_id, ("running",), **fields)

    def mark_unknown(self, task_id: str, reason: str) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] != "running" or not int(task.get("intent_emitted") or 0):
            return TaskResult(False, False, task, "只有已发出写动作意图的任务才能标记结果未知")
        return self._update(task_id, ("running",), status="unknown_result", reason=reason)

    def resolve_unknown(self, task_id: str, *, verified: str) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] != "unknown_result":
            return TaskResult(False, False, task, "任务不处于结果未知状态")
        if verified == "already_done":
            return self._update(
                task_id, ("unknown_result",), status="completed",
                completed_count=task["quantity"], remaining_count=0, reason="核对确认已完成",
            )
        if verified == "not_done":
            return self._update(
                task_id, ("unknown_result",), status="paused", reason="核对确认未完成，需重新复核"
            )
        return TaskResult(False, False, task, "核对结果只能是 already_done 或 not_done")

    def attach_run(
        self,
        task_id: str,
        *,
        run_id: str,
        task_name: str,
        task_params: str = "",
        run_status: str = "accepted",
    ) -> TaskResult:
        """Bind the local root task to its sidecar run (single run, no hidden queue)."""
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] not in ("pending", "running"):
            return TaskResult(False, False, task, f"任务状态 {task['status']} 不能绑定运行")
        if not str(run_id or "").strip() or not str(task_name or "").strip():
            return TaskResult(False, False, task, "缺少运行号或任务名")
        return self._update(
            task_id, ("pending", "running"),
            run_id=str(run_id), task_name=str(task_name),
            task_params=str(task_params or ""), run_status=str(run_status),
        )

    def set_run_status(self, task_id: str, run_status: str) -> TaskResult:
        return self._update(task_id, ACTIVE_STATUSES + ("stopped",), run_status=str(run_status))

    def apply_run_result(self, task_id: str, *, status: str, reason: str = "") -> TaskResult:
        """Map a sidecar run result onto the single root task state machine."""
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] in FINAL_STATUSES:
            return TaskResult(False, False, task, "任务已结束，不再改状态")
        result = str(status or "").strip().lower()
        note = str(reason or "")
        if result == "succeeded":
            if task["status"] == "unknown_result":
                return TaskResult(False, False, task, "结果未知的任务必须先核对")
            return self._update(
                task_id, ("pending", "running", "paused"), status="completed",
                completed_count=task["quantity"], remaining_count=0,
                run_status="succeeded", reason=note,
            )
        if result == "failed":
            return self._update(
                task_id, ("pending", "running", "paused"), status="failed",
                run_status="failed", reason=note or "failed",
            )
        if result == "cancelled":
            return self._update(
                task_id, ACTIVE_STATUSES, status="stopped",
                run_status="cancelled", reason=note or "cancelled", stop_requested=1,
            )
        if result in ("blocked", "preempted"):
            if task["status"] == "running":
                return self._update(
                    task_id, ("running",), status="paused",
                    run_status=result, reason=note or result,
                )
            return self._update(
                task_id, ("pending", "paused"), status="failed",
                run_status=result, reason=note or result,
            )
        return TaskResult(False, False, task, f"未知运行状态：{result or '空'}")

    def complete(self, task_id: str, *, completed: int, remaining: int) -> TaskResult:
        task = self.get(task_id)
        if task is None:
            return TaskResult(False, False, None, "任务不存在")
        if task["status"] == "unknown_result":
            return TaskResult(False, False, task, "结果未知的任务必须先核对")
        if completed < 0 or remaining < 0:
            return TaskResult(False, False, task, "数量不能为负")
        return self._update(
            task_id, ("running",), status="completed",
            completed_count=int(completed), remaining_count=int(remaining),
        )
