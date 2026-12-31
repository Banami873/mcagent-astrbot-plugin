"""目标与任务链路接线：提交绑定步骤、完成推进、停下暂停、叫停与排队。"""

import asyncio
from types import SimpleNamespace

from mcagent.goals import GoalManager
from mcagent.skills import CharacterSkills
from mcagent.snapshot import collect_snapshot
from mcagent.state import StateStore
from mcagent.tasks import TaskManager


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeClient:
    def __init__(self):
        self.status_data = {
            "state": "connected",
            "connected": True,
            "username": "mono",
            "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20},
        }
        self.calls = []
        self.task_status_result = {"runs": [], "active": None, "suspended": [], "lease": None}
        self.catalog = {
            "tasks": [
                {"name": "woodcut.gather", "title": "伐木", "params": {"region": "region_id?", "count": "int>=1?"}},
                {"name": "craft.item", "title": "合成", "params": {"item": "string"}},
            ]
        }

    async def status(self):
        return self.status_data

    async def task_catalog(self):
        return self.catalog

    async def task_run(self, *, run_id, task, params=None, scope=None, priority=None):
        self.calls.append(("task_run", run_id, task, params))
        return {"ok": True, "accepted": True, "run_id": run_id, "status": "running"}

    async def task_status(self):
        self.calls.append(("task_status",))
        return self.task_status_result

    async def task_cancel(self, run_id, reason="cancelled"):
        self.calls.append(("task_cancel", run_id, reason))
        return {"ok": True, "cancelled": True}

    async def l2_actions(self):
        return {"actions": [{"name": "go_to", "summary": "走", "params": {"x": "number", "y": "number", "z": "number"}}]}

    async def l2_run(self, action, params=None, *, scope=None, timeout_ms=None, timeout=None):
        self.calls.append(("l2_run", action, params))
        return {"ok": True, "action": action, "status": "succeeded", "summary": "已到达", "data": {}}


def make_cfg():
    pc = SimpleNamespace(
        max_move_distance=256.0,
        nav_timeout_seconds=65.0,
        timeout_seconds=5.0,
        follow_interval_seconds=2.0,
        follow_distance=3.0,
        follow_timeout_seconds=120.0,
        interact_targets=(),
        places=(),
        regions=[
            {"name": "yard", "min": {"x": -2.0, "y": 63.0, "z": -2.0}, "max": {"x": 2.0, "y": 67.0, "z": 2.0}},
        ],
        regions_whitelist=True,
    )
    return SimpleNamespace(player_client=pc, limits=SimpleNamespace(chat_max_length=256))


def make_env(tmp_path):
    state = StateStore(tmp_path / "mono-a.sqlite3")
    stop_calls = []
    tasks = TaskManager(state, clock=lambda: 1000.0, stop_hook=stop_calls.append)
    audit = FakeAudit()
    goals = GoalManager(tmp_path / "goals.json", clock=lambda: 1000.0, audit=audit)
    client = FakeClient()
    skills = CharacterSkills(client, tasks, config=make_cfg(), audit=audit, goals=goals)
    return SimpleNamespace(
        state=state, tasks=tasks, goals=goals, client=client, skills=skills,
        audit=audit, stop_calls=stop_calls,
    )


def run(coro):
    return asyncio.run(coro)


def test_submit_task_binds_goal_step_and_completion_advances_goal(tmp_path):
    env = make_env(tmp_path)
    out = run(env.skills.submit_task("woodcut.gather", {"region": "yard", "count": 2}, task_id="t1", requester="Alex"))
    assert "开始做砍树" in out
    goal = env.goals.active_goal("user")
    assert goal is not None and goal["description"] == "砍树"
    assert goal["steps"][0]["task_id"] == "t1"
    assert goal["steps"][0]["status"] == "running"
    status_text = run(env.skills.task_status("t1"))
    assert "目标：砍树" in status_text and "计划：第 1/1 步" in status_text
    assert any(r["kind"] == "goal.step.started" for r in env.audit.records)

    env.client.task_status_result = {
        "runs": [{"run_id": "t1", "task": "woodcut.gather", "state": "finished", "result_status": "succeeded"}],
        "active": None, "suspended": [], "lease": None,
    }
    run(env.skills.poll_task_runs())
    assert env.tasks.get("t1")["status"] == "completed"
    assert env.goals.get(goal["goal_id"])["status"] == "completed"
    assert any(r["kind"] == "goal.completed" for r in env.audit.records)
    env.state.close()


def test_blocked_step_pauses_goal_and_snapshot_shows_gap(tmp_path):
    env = make_env(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t1", requester="Alex"))
    env.client.task_status_result = {
        "runs": [{
            "run_id": "t1", "task": "woodcut.gather", "state": "finished",
            "result_status": "blocked", "result_reason": "region_not_authorized",
            "result_data": {},
        }],
        "active": None, "suspended": [], "lease": None,
    }
    run(env.skills.poll_task_runs())
    goal = env.goals.active_goal("user")
    assert goal["status"] == "paused"
    assert goal["steps"][0]["status"] == "blocked"
    snapshot = run(collect_snapshot(skills=None, tasks=env.tasks, goals=env.goals, activity="", now=1000.0))
    assert "当前目标：砍树（用户目标，已暂停）" in snapshot
    assert "卡在：区域未授权" in snapshot
    assert "t1" not in snapshot and "woodcut.gather" not in snapshot
    env.state.close()


def test_stop_task_stops_linked_goal_and_audits(tmp_path):
    env = make_env(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t1", requester="Alex"))
    assert env.skills.stop() == "已叫停。"
    assert env.tasks.get("t1")["status"] == "stopped"
    assert env.goals.list_goals()[0]["status"] == "stopped"
    assert any(r["kind"] == "goal.stopped" for r in env.audit.records)
    assert env.stop_calls == ["t1"]
    env.state.close()


def test_mismatched_task_is_queued_then_promoted_and_bound(tmp_path):
    env = make_env(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t1", requester="Alex"))
    queued_out = run(env.skills.submit_task("craft.item", {"item": "stick"}, task_id="t2", requester="Alex"))
    assert "已排入目标队列" in queued_out
    assert env.tasks.get("t2") is None
    assert len([c for c in env.client.calls if c[0] == "task_run"]) == 1
    queued = env.goals.queued_goals("user")
    assert len(queued) == 1 and queued[0]["steps"][0]["task"] == "craft.item"

    env.client.task_status_result = {
        "runs": [{"run_id": "t1", "task": "woodcut.gather", "state": "finished", "result_status": "succeeded"}],
        "active": None, "suspended": [], "lease": None,
    }
    run(env.skills.poll_task_runs())
    promoted = env.goals.active_goal("user")
    assert promoted is not None and promoted["description"] == "合成"
    assert promoted["steps"][0]["status"] == "pending"
    snapshot = run(collect_snapshot(skills=None, tasks=env.tasks, goals=env.goals, activity="", now=1000.0))
    assert "当前目标：合成（用户目标，进行中）" in snapshot
    assert "当前步骤：第 1/1 步：合成（等待中）" in snapshot

    out = run(env.skills.submit_task("craft.item", {"item": "stick"}, task_id="t3", requester="Alex"))
    assert "开始做合成" in out
    goal = env.goals.active_goal("user")
    assert goal["goal_id"] == promoted["goal_id"]
    assert goal["steps"][0]["task_id"] == "t3"
    env.state.close()


def test_autonomous_goal_uses_separate_slot_and_stop_for_action(tmp_path):
    env = make_env(tmp_path)
    run(env.skills.submit_task("woodcut.gather", {}, task_id="auto-1", source="autonomous", priority=100,
                               origin_kind="autonomous"))
    assert env.goals.active_goal("autonomous")["steps"][0]["task_id"] == "auto-1"
    assert env.goals.active_goal("user") is None
    # 用户单步动作取消自主任务时，绑定的自主目标也一并停下
    run(env.skills.run_do("go_to", {"x": 1, "y": 64, "z": 1}, requester="Alex"))
    assert env.goals.active_goal("autonomous") is None
    assert any(r["kind"] == "goal.stopped" for r in env.audit.records)
    env.state.close()


def test_task_plan_validates_against_catalog_and_records_audit(tmp_path):
    env = make_env(tmp_path)
    assert "没有进行中的目标" in run(env.skills.task_plan([{"task": "woodcut.gather"}], task_id="t9"))
    bad = run(env.skills.task_plan([{"task": "make.coffee", "params": {}}]))
    assert "拒绝：计划不合法" in bad and "未注册" in bad
    bad = run(env.skills.task_plan([{"task": "woodcut.gather", "params": {"x": 1}}]))
    assert "拒绝：计划不合法" in bad
    bad = run(env.skills.task_plan([{"task": "woodcut.gather", "params": {"region": "nowhere"}}]))
    assert "拒绝：第 1 步" in bad and "未登记区域" in bad
    assert env.goals.active_goal("user") is None, "被拒绝的计划不创建目标"

    out = run(env.skills.task_plan(
        [
            {"task": "woodcut.gather", "params": {"region": "yard"}},
            {"task": "craft.item", "params": {"item": "stick"}},
        ],
        description="先把木头备好再做木棍",
        requester="Alex",
    ))
    assert "已按计划开始，共 2 步：砍树 → 合成" in out
    goal = env.goals.active_goal("user")
    assert goal["description"] == "先把木头备好再做木棍"
    assert [s["task"] for s in goal["steps"]] == ["woodcut.gather", "craft.item"]
    assert goal["auto_advance"] is True
    assert goal["steps"][0]["status"] == "running" and goal["steps"][0]["task_id"]
    assert any(call[0] == "task_run" and call[2] == "woodcut.gather" for call in env.client.calls)
    env.skills.stop()
    env.state.close()

    env = make_env(tmp_path)
    env.goals.create_goal(description="备料", source="user")
    out = run(env.skills.task_plan([
        {"task": "woodcut.gather", "params": {"region": "yard"}},
        {"task": "craft.item", "params": {"item": "stick"}},
    ]))
    assert "计划已更新，共 2 步：砍树 → 合成" in out
    goal = env.goals.active_goal("user")
    assert [s["task"] for s in goal["steps"]] == ["woodcut.gather", "craft.item"]
    assert any(r["kind"] == "goal.plan.updated" for r in env.audit.records)
    bad = run(env.skills.task_plan([{"task": "make.coffee", "params": {}}]))
    assert "拒绝：计划不合法" in bad
    assert len(env.goals.active_goal("user")["steps"]) == 2, "非法计划不覆盖原计划"
    env.state.close()


def test_task_append_records_requirement_and_running_step_blocks_replan(tmp_path):
    env = make_env(tmp_path)
    assert "没有进行中的目标" in run(env.skills.task_append("顺便留点树苗"))
    run(env.skills.submit_task("woodcut.gather", {"region": "yard"}, task_id="t1", requester="Alex"))
    out = run(env.skills.task_append("顺便留点树苗"))
    assert "已把要求记到当前目标" in out
    goal = env.goals.active_goal("user")
    assert goal["requirements"][-1]["text"] == "顺便留点树苗"
    assert any(r["kind"] == "goal.requirement.appended" for r in env.audit.records)
    blocked = run(env.skills.task_plan([{"task": "woodcut.gather", "params": {"region": "yard"}}]))
    assert "没改成计划" in blocked and "正在执行" in blocked
    env.skills.stop()
    terminal = run(env.skills.task_append("叫停后追加", "t1"))
    assert "没追加成功" in terminal and "目标已结束" in terminal
    env.state.close()

def test_task_append_replans_and_submits_pending_step(tmp_path):
    from mcagent.goals import validate_plan

    env = make_env(tmp_path)
    steps, err = validate_plan(
        [{"task": "woodcut.gather", "params": {"region": "yard"}}],
        env.client.catalog["tasks"],
    )
    assert err == ""
    goal = env.goals.create_goal(description="砍树", source="user", steps=steps).goal
    gid = goal["goal_id"]
    assert env.goals.get(gid)["auto_advance"] is False

    out = run(env.skills.task_append("顺便留点树苗"))
    assert "已把要求记到当前目标上" in out
    updated = env.goals.get(gid)
    assert updated["auto_advance"] is True
    assert updated["steps"][0]["status"] == "running"
    assert updated["steps"][0]["task_id"]
    assert any(call[0] == "task_run" for call in env.client.calls)
    assert any(r["kind"] == "goal.replanned" for r in env.audit.records)
    env.state.close()

def test_task_append_replans_and_submits_pending_step(tmp_path):
    from mcagent.goals import validate_plan

    env = make_env(tmp_path)
    steps, err = validate_plan(
        [{"task": "woodcut.gather", "params": {"region": "yard"}}],
        env.client.catalog["tasks"],
    )
    assert err == ""
    goal = env.goals.create_goal(description="砍树", source="user", steps=steps).goal
    gid = goal["goal_id"]
    assert env.goals.get(gid)["auto_advance"] is False

    out = run(env.skills.task_append("顺便留点树苗"))
    assert "已把要求记到当前目标上" in out
    updated = env.goals.get(gid)
    assert updated["auto_advance"] is True
    assert updated["steps"][0]["status"] == "running"
    assert updated["steps"][0]["task_id"]
    assert any(call[0] == "task_run" for call in env.client.calls)
    assert any(r["kind"] == "goal.replanned" for r in env.audit.records)
    env.state.close()
