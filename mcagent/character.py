"""L1 character service: mono acts in Minecraft through her MCC-controlled character.

Closes the loop between QQ ("过来 / 跟着我 / 报告你的状态 / 在游戏里说… / 停下")
and real actions via the local MCC remote bridge.  Every movement task goes
through :class:`TaskManager` (one active task, idempotent task ids, before/after
positions, audit); read-only status/inventory and chat need no task.  There is
no generic command/host/console route: only whitelisted L1 skills exist.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .player_client import (
    MccBridgeClient,
    PlayerClientError,
    PlayerClientTimeout,
    distance,
    self_position,
)
from .tasks import ACTIVE_STATUSES, TaskManager

MC_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


@dataclass(frozen=True)
class SkillSpec:
    name: str
    version: str
    description: str


# L1 首轮技能（SPEC L1/G01/G06/G08）。版本号写入任务记录的 skill_version，
# 便于验收时确认是哪个版本的技能执行的。
SKILLS: dict[str, SkillSpec] = {
    "look": SkillSpec("character.look", "1", "读取角色状态与背包（只读）"),
    "say": SkillSpec("character.say", "1", "在 MC 公屏说话"),
    "go": SkillSpec("character.go", "1", "寻路走到坐标或在线玩家附近"),
    "follow": SkillSpec("character.follow", "1", "跟随在线玩家，直到叫停或超时"),
    "stop": SkillSpec("character.stop", "1", "叫停当前角色任务"),
    "respawn": SkillSpec("character.respawn", "1", "角色死亡后在重生点复活"),
}


def skill_version(name: str) -> str:
    spec = SKILLS[name]
    return f"{spec.name}@{spec.version}"


@dataclass(frozen=True)
class TaskStart:
    ok: bool
    message: str
    task_id: str = ""


def sanitize_chat(text: str, max_length: int) -> str:
    raw = "".join(ch if 32 <= ord(ch) != 127 else " " for ch in str(text or ""))
    raw = re.sub(r"\s+", " ", raw).strip()
    if len(raw) > max_length:
        raw = raw[: max_length - 1] + "…"
    return raw


def is_dead(status: Any) -> bool:
    """MCC reports ``self.health == 0`` while the character is dead (awaiting respawn)."""

    if not isinstance(status, dict) or not status.get("connected"):
        return False
    me = status.get("self")
    if not isinstance(me, dict):
        return False
    health = me.get("health")
    if isinstance(health, bool):
        return False
    try:
        return float(health) <= 0.0
    except (TypeError, ValueError):
        return False


def format_character_status(status: Any, active_task: dict[str, Any] | None = None) -> str:
    if not isinstance(status, dict):
        return "无法识别角色状态"
    if not status.get("connected"):
        reason = status.get("disconnect_reason") or status.get("client_status") or "未连接"
        return f"你自己在游戏中的角色当前未连接服务器（状态：{reason}）。"
    me = status.get("self") or {}
    pos = self_position(status)
    pos_text = f"({pos[0]:.2f}, {pos[1]:.2f}, {pos[2]:.2f})" if pos else "未知"
    lines = [
        "你自己在游戏中的角色（MCC 操控）当前状态：",
        f"- 角色名：{status.get('username') or '未知'}",
        f"- 位置：{pos_text}｜维度：{me.get('dimension') or '未知'}",
        f"- 血量：{me.get('health')}｜饥饿：{me.get('food')}｜模式：{me.get('gamemode')}｜在地面：{me.get('on_ground')}",
    ]
    if is_dead(status):
        lines.append(
            "- 状态：角色已死亡，正等待复活；MCC 不会自动复活。请调用 mc_character_respawn 在重生点复活，"
            "复活前无法移动或跟随。"
        )
    server = status.get("server")
    if isinstance(server, dict) and server.get("host"):
        lines.append(f"- 服务器：{server.get('host')}:{server.get('port')}（{server.get('version') or ''}）")
    players = status.get("players") or []
    names = [str(p.get("name")) for p in players if isinstance(p, dict) and p.get("name")]
    if names:
        lines.append(f"- 服务器在线列表（Tab）：{', '.join(names[:30])}")
    if active_task:
        lines.append(
            f"- 当前角色任务：{active_task.get('task_id')}（{active_task.get('status')}）{active_task.get('goal')}"
        )
    else:
        lines.append("- 当前没有进行中的角色任务")
    return "\n".join(lines)


def format_inventory_for_llm(inv: Any) -> str:
    if not isinstance(inv, dict):
        return "无法识别背包数据"
    if not inv.get("connected"):
        return "角色当前未连接服务器，无法读取背包。"
    lines: list[str] = []
    if isinstance(inv.get("held_slot"), int):
        lines.append(f"当前选中快捷栏槽位：{inv['held_slot']}")
    items: list[str] = []
    for slot in inv.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        item = str(slot.get("item") or "")
        if not item:
            continue
        label = f"{item} ×{slot.get('count')}"
        if slot.get("name"):
            label += f"（{slot['name']}）"
        items.append(f"槽 {slot.get('slot')}：{label}")
    if items:
        shown = "；".join(items[:36])
        if len(items) > 36:
            shown += f"；…等共 {len(items)} 组"
        lines.append(f"非空槽位：{shown}")
    else:
        lines.append("背包为空")
    return "\n".join(lines)


def parse_target_coords(x: Any, y: Any, z: Any) -> tuple[float, float, float] | None:
    try:
        vals = (float(x), float(y), float(z))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    return vals


class CharacterService:
    def __init__(
        self,
        client: MccBridgeClient,
        tasks: TaskManager,
        *,
        audit: Any = None,
        max_message_length: int = 256,
        max_move_distance: float = 256.0,
        nav_timeout_seconds: float = 65.0,
        follow_interval_seconds: float = 2.0,
        follow_distance: float = 3.0,
        follow_timeout_seconds: float = 120.0,
        lookup_player: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None,
        notify: Callable[[str, str], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.client = client
        self.tasks = tasks
        self.audit = audit
        self.max_message_length = int(max_message_length)
        self.max_move_distance = float(max_move_distance)
        self.nav_timeout_seconds = float(nav_timeout_seconds)
        self.follow_interval_seconds = float(follow_interval_seconds)
        self.follow_distance = float(follow_distance)
        self.follow_timeout_seconds = float(follow_timeout_seconds)
        self.lookup_player = lookup_player
        self.notify = notify
        self.clock = clock
        self._sleep = sleep
        self._runners: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ helpers
    def _audit(self, payload: dict[str, Any]) -> None:
        if self.audit is not None:
            try:
                self.audit.write(payload)
            except Exception:  # noqa: BLE001
                pass

    async def _notify(self, origin: str, text: str) -> None:
        if not origin or self.notify is None:
            return
        try:
            await self.notify(origin, text)
        except Exception:  # noqa: BLE001
            pass

    def _task_status(self, task_id: str) -> str:
        task = self.tasks.get(task_id)
        return str(task["status"]) if task else ""

    def _drop_runner(self, task_id: str) -> None:
        self._runners.pop(task_id, None)

    def cancel_runners(self) -> None:
        for runner in list(self._runners.values()):
            if not runner.done():
                runner.cancel()
        self._runners.clear()

    async def drain(self, timeout: float = 5.0) -> None:
        """Wait for running task coroutines (tests / shutdown helper)."""

        runners = list(self._runners.values())
        if not runners:
            return
        await asyncio.wait(runners, timeout=timeout)

    async def _locate_player(self, name: str) -> tuple[float, float, float] | None:
        if self.lookup_player is None:
            return None
        try:
            info = await self.lookup_player(name)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(info, dict):
            return None
        pos = info.get("position")
        if not isinstance(pos, dict):
            return None
        try:
            vals = (float(pos["x"]), float(pos["y"]), float(pos["z"]))
        except (KeyError, TypeError, ValueError):
            return None
        return vals if all(math.isfinite(v) for v in vals) else None

    def _new_task_id(self, prefix: str) -> str:
        return f"char-{prefix}-{uuid.uuid4().hex[:8]}"

    async def _prepare_task(
        self,
        *,
        prefix: str,
        skill: str,
        task_id: str,
        actor_name: str,
        goal: str,
        scope: str,
        status: dict[str, Any],
    ) -> tuple[TaskStart | None, str, tuple[float, float, float] | None]:
        """Submit + start a task; returns ``(early_result, task_id, position)``.

        ``early_result`` is non-None when the caller should stop immediately
        (rejected, duplicate idempotent hit, or unable to start).
        """

        tid = (task_id or "").strip()
        if tid:
            if not TASK_ID_RE.match(tid):
                return TaskStart(False, "任务号只能是 1–40 位字母、数字、下划线或连字符"), tid, None
        else:
            tid = self._new_task_id(prefix)
        me = status.get("self") or {}
        submitted = self.tasks.submit(
            task_id=tid,
            source="user",
            requester=actor_name,
            goal=goal,
            world=str((status.get("server") or {}).get("host") or ""),
            dimension=str(me.get("dimension") or ""),
            action_scope=scope,
            quantity=1,
        )
        if not submitted.ok:
            return TaskStart(False, f"无法创建任务：{submitted.message}", tid), tid, None
        if not submitted.created:
            existing = submitted.task or {}
            if existing.get("status") == "completed":
                return TaskStart(True, f"任务 {tid} 之前已完成，不会重复执行", tid), tid, None
            return (
                TaskStart(True, f"任务 {tid} 已存在（状态：{existing.get('status')}），不会重复创建", tid),
                tid,
                None,
            )
        started = self.tasks.start(tid, skill_version=skill_version(skill))
        if not started.ok:
            self.tasks.fail(tid, started.message or "无法开始任务")
            return TaskStart(False, f"无法开始任务 {tid}：{started.message}", tid), tid, None
        self.tasks.mark_step(tid, "intent", intent_emitted=True)
        return None, tid, self_position(status)

    # ------------------------------------------------------------------ read-only
    async def status_text(self) -> str:
        try:
            status = await self.client.status()
        except PlayerClientError as exc:
            return f"无法读取角色状态：{exc}"
        return format_character_status(status, self.tasks.active_task())

    async def inventory_text(self) -> str:
        try:
            inv = await self.client.inventory()
        except PlayerClientError as exc:
            return f"无法读取角色背包：{exc}"
        return format_inventory_for_llm(inv)

    async def say(self, text: str, *, actor_name: str = "") -> str:
        message = sanitize_chat(text, self.max_message_length)
        if not message:
            return "拒绝：说话内容为空"
        try:
            await self.client.chat(message)
        except PlayerClientError as exc:
            return f"在 MC 说话失败：{exc}"
        self._audit({"kind": "character.say", "actor": actor_name, "text": message[:120]})
        return f"已在 MC 公屏说出：{message}"

    async def respawn(self, *, actor_name: str = "") -> str:
        try:
            before = await self.client.status()
        except PlayerClientError as exc:
            return f"无法读取角色状态：{exc}"
        if not before.get("connected"):
            return "角色当前未连接服务器，无法复活"
        if not is_dead(before):
            return "角色没有死亡，无需复活。"
        try:
            await self.client.respawn()
        except PlayerClientError as exc:
            return f"角色复活失败：{exc}"
        self._audit({"kind": "character.respawn", "actor": actor_name})
        try:
            after = await self.client.status()
        except PlayerClientError:
            return "已发送复活请求，但暂时无法确认复活后的状态。"
        here = self_position(after)
        pos_text = f"({here[0]:.1f}, {here[1]:.1f}, {here[2]:.1f})" if here else "未知"
        me = after.get("self") or {}
        return f"角色已在重生点复活：血量 {me.get('health')}，位置 {pos_text}。"

    # ------------------------------------------------------------------ go
    async def start_go(
        self,
        *,
        actor_name: str,
        target_player: str = "",
        coords: tuple[Any, Any, Any] | None = None,
        task_id: str = "",
        origin: str = "",
    ) -> TaskStart:
        player = (target_player or "").strip()
        if player and coords is not None:
            return TaskStart(False, "目标只能选一种：玩家名或坐标")
        if not player and coords is None:
            return TaskStart(False, "请提供目标玩家名，或 x/y/z 坐标")
        if player and not MC_NAME_RE.match(player):
            return TaskStart(False, "玩家名只能是 1–16 位字母、数字或下划线")
        parsed = parse_target_coords(*coords) if coords is not None else None
        if coords is not None and parsed is None:
            return TaskStart(False, "坐标必须是三个有限数字")

        try:
            status = await self.client.status()
        except PlayerClientError as exc:
            return TaskStart(False, f"无法读取角色状态：{exc}")
        if not status.get("connected"):
            return TaskStart(False, "你自己在游戏中的角色当前未连接服务器，无法移动")
        if is_dead(status):
            return TaskStart(False, "角色已死亡，请先调用 mc_character_respawn 复活再移动")
        before = self_position(status)
        if before is None:
            return TaskStart(False, "无法读取角色当前位置")

        radius = 1
        if player:
            target = await self._locate_player(player)
            if target is None:
                return TaskStart(False, f"无法定位玩家 {player}（目标不在线，或服务器模组链路不可用）")
            radius = 2
            goal = f"前往玩家 {player} 附近"
        else:
            assert parsed is not None
            target = parsed
            goal = f"前往坐标 ({parsed[0]:g}, {parsed[1]:g}, {parsed[2]:g})"
        dist = distance(before, target)
        if dist > self.max_move_distance:
            return TaskStart(
                False, f"目标距离过远（{dist:.1f} 格，单次上限 {self.max_move_distance:g} 格）"
            )

        early, tid, pos = await self._prepare_task(
            prefix="go",
            skill="go",
            task_id=task_id,
            actor_name=actor_name,
            goal=goal,
            scope="character.go",
            status=status,
        )
        if early is not None:
            return early
        if tid in self._runners:
            return TaskStart(True, f"任务 {tid} 已经在执行中", tid)
        self._audit(
            {
                "kind": "character.task.started",
                "task_id": tid,
                "skill": skill_version("go"),
                "actor": actor_name,
                "goal": goal,
                "before": list(pos or before),
                "target": list(target),
            }
        )
        runner = asyncio.create_task(self._run_go(tid, target, radius, origin))
        self._runners[tid] = runner
        return TaskStart(True, f"任务 {tid} 已开始：{goal}", tid)

    async def _run_go(
        self, task_id: str, target: tuple[float, float, float], radius: int, origin: str
    ) -> None:
        nav_error = ""
        timed_out = False
        try:
            try:
                await self.client.nav(
                    target[0],
                    target[1],
                    target[2],
                    range_radius=radius,
                    timeout=self.nav_timeout_seconds,
                )
            except PlayerClientTimeout as exc:
                timed_out = True
                nav_error = str(exc)
            except PlayerClientError as exc:
                nav_error = str(exc)
            if self._task_status(task_id) != "running":
                return

            here: tuple[float, float, float] | None = None
            try:
                here = self_position(await self.client.status())
            except PlayerClientError:
                here = None
            if here is not None and distance(here, target) <= radius + 1.0:
                self.tasks.complete(task_id, completed=1, remaining=0)
                self._audit(
                    {
                        "kind": "character.task.completed",
                        "task_id": task_id,
                        "skill": skill_version("go"),
                        "after": list(here),
                        "target": list(target),
                    }
                )
                await self._notify(
                    origin,
                    f"[MC Agent] 角色任务 {task_id} 完成：已到达目标附近（当前位置 {here[0]:.1f}, {here[1]:.1f}, {here[2]:.1f}）。",
                )
                return
            if timed_out:
                result = self.tasks.mark_unknown(task_id, "寻路请求超时，角色可能仍在行走")
                if result.ok:
                    self._audit(
                        {
                            "kind": "character.task.unknown",
                            "task_id": task_id,
                            "skill": skill_version("go"),
                            "reason": "寻路请求超时",
                        }
                    )
                    await self._notify(
                        origin,
                        f"[MC Agent] 角色任务 {task_id} 结果未知：寻路请求超时，未确认到达，不会自动重发。",
                    )
                return
            reason = nav_error or "寻路结束但未到达目标"
            if self.tasks.fail(task_id, reason).ok:
                self._audit(
                    {
                        "kind": "character.task.failed",
                        "task_id": task_id,
                        "skill": skill_version("go"),
                        "reason": reason[:200],
                    }
                )
                await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._task_status(task_id) == "running":
                self.tasks.fail(task_id, f"执行出错：{exc}")
            self._audit({"kind": "character.task.error", "task_id": task_id, "error": str(exc)[:200]})
        finally:
            self._drop_runner(task_id)

    # ------------------------------------------------------------------ follow
    async def start_follow(
        self, *, actor_name: str, player: str, task_id: str = "", origin: str = ""
    ) -> TaskStart:
        name = (player or "").strip()
        if not name or not MC_NAME_RE.match(name):
            return TaskStart(False, "请提供要跟随的玩家名（1–16 位字母、数字或下划线）")
        try:
            status = await self.client.status()
        except PlayerClientError as exc:
            return TaskStart(False, f"无法读取角色状态：{exc}")
        if not status.get("connected"):
            return TaskStart(False, "你自己在游戏中的角色当前未连接服务器，无法跟随")
        if is_dead(status):
            return TaskStart(False, "角色已死亡，请先调用 mc_character_respawn 复活再跟随")
        before = self_position(status)
        if before is None:
            return TaskStart(False, "无法读取角色当前位置")
        target = await self._locate_player(name)
        if target is None:
            return TaskStart(False, f"无法定位玩家 {name}（目标不在线，或服务器模组链路不可用）")
        if distance(before, target) > self.max_move_distance:
            return TaskStart(False, f"目标玩家 {name} 距离过远（超过 {self.max_move_distance:g} 格）")

        goal = f"跟随玩家 {name}"
        early, tid, _ = await self._prepare_task(
            prefix="follow",
            skill="follow",
            task_id=task_id,
            actor_name=actor_name,
            goal=goal,
            scope="character.follow",
            status=status,
        )
        if early is not None:
            return early
        self._audit(
            {
                "kind": "character.task.started",
                "task_id": tid,
                "skill": skill_version("follow"),
                "actor": actor_name,
                "goal": goal,
                "before": list(before),
                "target_player": name,
            }
        )
        runner = asyncio.create_task(self._run_follow(tid, name, origin))
        self._runners[tid] = runner
        return TaskStart(True, f"任务 {tid} 已开始：{goal}（最长 {int(self.follow_timeout_seconds)} 秒，可随时叫停）", tid)

    def _follow_failed(self, task_id: str, reason: str) -> None:
        if self.tasks.fail(task_id, reason).ok:
            self._audit(
                {
                    "kind": "character.task.failed",
                    "task_id": task_id,
                    "skill": skill_version("follow"),
                    "reason": reason[:200],
                }
            )

    async def _run_follow(self, task_id: str, player: str, origin: str) -> None:
        deadline = self.clock() + self.follow_timeout_seconds
        try:
            while True:
                if self._task_status(task_id) != "running":
                    return
                try:
                    status = await self.client.status()
                except PlayerClientError as exc:
                    reason = f"无法读取角色状态：{exc}"
                    self._follow_failed(task_id, reason)
                    await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                    return
                if not status.get("connected"):
                    reason = "角色已与服务器断开连接"
                    self._follow_failed(task_id, reason)
                    await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                    return
                if is_dead(status):
                    reason = "角色已死亡，跟随中止"
                    self._follow_failed(task_id, reason)
                    await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                    return
                here = self_position(status)
                if here is None:
                    reason = "无法读取角色当前位置"
                    self._follow_failed(task_id, reason)
                    await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                    return
                target = await self._locate_player(player)
                if target is None:
                    reason = f"目标玩家 {player} 已不在线或无法定位"
                    self._follow_failed(task_id, reason)
                    await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                    return
                if distance(here, target) > self.follow_distance:
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        break
                    try:
                        await self.client.nav(
                            target[0],
                            target[1],
                            target[2],
                            range_radius=2,
                            timeout=min(self.nav_timeout_seconds, max(1.0, remaining)),
                        )
                    except PlayerClientTimeout:
                        pass  # 仍在走或可能中断，下一轮重新核对位置与目标
                    except PlayerClientError as exc:
                        if self._task_status(task_id) != "running":
                            return
                        reason = f"跟随寻路失败：{exc}"
                        self._follow_failed(task_id, reason)
                        await self._notify(origin, f"[MC Agent] 角色任务 {task_id} 未完成：{reason}")
                        return
                    if self._task_status(task_id) != "running":
                        return
                if self.clock() >= deadline:
                    break
                await self._sleep(self.follow_interval_seconds)
            if self._task_status(task_id) == "running":
                self.tasks.complete(task_id, completed=1, remaining=0)
                self._audit(
                    {
                        "kind": "character.task.completed",
                        "task_id": task_id,
                        "skill": skill_version("follow"),
                        "reason": "达到最长时长",
                    }
                )
                await self._notify(
                    origin,
                    f"[MC Agent] 角色任务 {task_id} 已结束：跟随 {player} 达到最长时长 {int(self.follow_timeout_seconds)} 秒。",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._task_status(task_id) == "running":
                self.tasks.fail(task_id, f"执行出错：{exc}")
            self._audit({"kind": "character.task.error", "task_id": task_id, "error": str(exc)[:200]})
        finally:
            self._drop_runner(task_id)

    # ------------------------------------------------------------------ stop
    async def stop(self, *, actor_name: str = "", task_id: str = "") -> str:
        active = self.tasks.active_task()
        tid = (task_id or "").strip() or (str(active["task_id"]) if active else "")
        if not tid:
            return "当前没有进行中的角色任务"
        task = self.tasks.get(tid)
        if task is None:
            return f"任务 {tid} 不存在"
        if task["status"] not in ACTIVE_STATUSES:
            return f"任务 {tid} 当前状态为 {task['status']}，无需叫停"
        result = self.tasks.stop(tid)
        if not result.ok:
            return f"叫停失败：{result.message}"
        self._audit({"kind": "character.task.stop_requested", "task_id": tid, "actor": actor_name})
        runner = self._runners.pop(tid, None)
        if runner is not None and not runner.done():
            runner.cancel()
        return (
            f"已叫停任务 {tid}（{task['goal']}）：不会再发起新的动作。"
            "说明：MCC 桥接目前不支持取消已经开始的寻路，角色可能还会把当前这一段路走完（已知限制）。"
        )
