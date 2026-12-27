"""持久目标与计划：持久化重读、状态机、步骤校验、排队追加与失败降级。"""

import json

from mcagent.goals import GoalManager, validate_plan


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


CATALOG = [
    {
        "name": "woodcut.gather",
        "title": "伐木",
        "params": {"region": "region_id?", "count": "int>=1?"},
    },
    {
        "name": "craft.item",
        "title": "合成",
        "params": {"item": "string", "count": "int>=1?", "region": "region_id?"},
    },
]


def make(tmp_path, audit=None):
    audit = audit or FakeAudit()
    mgr = GoalManager(tmp_path / "goals.json", clock=lambda: 1000.0, audit=audit)
    return mgr, audit


def test_goal_and_plan_persist_across_reload_with_atomic_write(tmp_path):
    mgr, audit = make(tmp_path)
    steps, err = validate_plan(
        [
            {"task": "woodcut.gather", "params": {"region": "yard", "count": 2}},
            {"task": "craft.item", "params": {"item": "wooden_pickaxe"}},
        ],
        CATALOG,
    )
    assert err == ""
    created = mgr.create_goal(description="做一把木镐", source="user", steps=steps, priority=5)
    assert created.ok and created.created and created.goal["status"] == "active"
    gid = created.goal["goal_id"]
    slot = mgr.check_task_slot("user", "woodcut.gather", {"region": "yard", "count": 2})
    assert slot == {"action": "bind", "goal_id": gid}
    bound = mgr.bind_task(slot, task_id="t1", task_name="woodcut.gather",
                          params={"region": "yard", "count": 2})
    assert bound.ok and bound.goal["steps"][0]["status"] == "running"
    assert bound.goal["steps"][0]["task_id"] == "t1"
    assert mgr.sync_task_result({"task_id": "t1", "status": "completed"}).ok
    assert mgr.get(gid)["current_step"] == 1
    # 文件是合法 JSON 且没有残留临时文件
    raw = json.loads((tmp_path / "goals.json").read_text(encoding="utf-8"))
    assert raw["version"] == 1 and len(raw["goals"]) == 1
    assert not list(tmp_path.glob(".goals-*.tmp"))
    assert any(r["kind"] == "goal.created" for r in audit.records)
    assert any(r["kind"] == "goal.step.started" for r in audit.records)
    assert any(r["kind"] == "goal.step.completed" for r in audit.records)

    reopened, _ = make(tmp_path)
    goal = reopened.get(gid)
    assert goal["description"] == "做一把木镐"
    assert goal["current_step"] == 1
    assert goal["steps"][0]["status"] == "completed"
    assert goal["steps"][1]["status"] == "pending"
    assert goal["steps"][0]["params"] == {"region": "yard", "count": 2}


def test_goal_state_machine_advances_finishes_and_queues_per_source(tmp_path):
    mgr, audit = make(tmp_path)
    first = mgr.create_goal(description="第一件事", source="user")
    second = mgr.create_goal(description="第二件事", source="user")
    auto = mgr.create_goal(description="自主的事", source="autonomous")
    assert first.goal["status"] == "active"
    assert second.goal["status"] == "queued" and second.queued
    assert auto.goal["status"] == "active", "用户与自主目标各占一个槽"
    assert mgr.queued_goals("user")[0]["goal_id"] == second.goal["goal_id"]

    # 单步目标绑定、完成后自动推进队列里的下一条
    slot = mgr.check_task_slot("user", "woodcut.gather", {})
    assert slot["action"] == "bind" and slot["goal_id"] == first.goal["goal_id"]
    mgr.bind_task(slot, task_id="t1", task_name="woodcut.gather", params={})
    done = mgr.sync_task_result({"task_id": "t1", "status": "completed"})
    assert done.ok and done.goal["status"] == "completed"
    assert mgr.active_goal("user")["goal_id"] == second.goal["goal_id"]
    assert any(r["kind"] == "goal.completed" for r in audit.records)
    assert any(r["kind"] == "goal.activated" for r in audit.records)
    # 重复同步不重复推进
    assert mgr.sync_task_result({"task_id": "t1", "status": "completed"}).created is False
    assert len([r for r in audit.records if r["kind"] == "goal.completed"]) == 1


def test_step_blocked_or_failed_pauses_goal_and_stop_cancels(tmp_path):
    mgr, audit = make(tmp_path)
    steps, _ = validate_plan([{"task": "woodcut.gather", "params": {}}], CATALOG)
    goal = mgr.create_goal(description="砍树", source="user", steps=steps).goal
    gid = goal["goal_id"]
    slot = mgr.check_task_slot("user", "woodcut.gather", {})
    mgr.bind_task(slot, task_id="t1", task_name="woodcut.gather", params={})
    paused = mgr.sync_task_result(
        {"task_id": "t1", "status": "paused", "run_status": "blocked", "reason": "no_tool"}
    )
    assert paused.goal["status"] == "paused"
    assert paused.goal["steps"][0]["status"] == "blocked"
    assert any(r["kind"] == "goal.step.blocked" for r in audit.records)
    assert any(r["kind"] == "goal.paused" for r in audit.records)
    # 暂停的目标占用活动槽，不能直接新建进行中目标
    other = mgr.create_goal(description="另一件事", source="user")
    assert other.goal["status"] == "queued"
    # 追加要求后恢复，重新绑定同一任务
    appended = mgr.append_requirement(gid, "顺便留点树苗")
    assert appended.ok and appended.goal["requirements"][-1]["text"] == "顺便留点树苗"
    assert any(r["kind"] == "goal.requirement.appended" for r in audit.records)
    resumed = mgr.resume_goal(gid)
    assert resumed.ok and resumed.goal["status"] == "active"
    assert resumed.goal["steps"][0]["status"] == "pending"
    # 叫停任务会停下绑定目标并推进队列
    slot = mgr.check_task_slot("user", "woodcut.gather", {})
    mgr.bind_task(slot, task_id="t2", task_name="woodcut.gather", params={})
    stopped = mgr.stop_for_task("t2", "用户叫停")
    assert stopped is not None and stopped.ok
    assert mgr.get(gid)["status"] == "stopped"
    assert any(r["kind"] == "goal.stopped" for r in audit.records)
    assert mgr.active_goal("user")["goal_id"] == other.goal["goal_id"]
    # 已结束目标不能再追加
    assert not mgr.append_requirement(gid, "太晚了").ok


def test_validate_plan_rejects_unknown_task_bad_params_and_block_lists():
    ok, err = validate_plan([{"task": "woodcut.gather", "params": {"count": 3}}], CATALOG)
    assert err == "" and ok[0]["task"] == "woodcut.gather"

    _, err = validate_plan([{"task": "make.coffee", "params": {}}], CATALOG)
    assert "未注册" in err
    _, err = validate_plan([{"task": "woodcut.gather", "params": {"speed": 2}}], CATALOG)
    assert "不支持参数" in err
    _, err = validate_plan([{"task": "woodcut.gather", "params": {"x": 1}}], CATALOG)
    assert "坐标" in err
    _, err = validate_plan([{"task": "woodcut.gather", "params": {"count": 0}}], CATALOG)
    assert ">= 1" in err
    _, err = validate_plan([{"task": "craft.item", "params": {"item": ["x"]}}], CATALOG)
    assert "字符串" in err
    _, err = validate_plan([{"task": "woodcut.gather", "params": {"cells": [[1, 2, 3]]}}], CATALOG)
    assert "坐标" in err or "逐块" in err
    _, err = validate_plan([], CATALOG)
    assert "至少" in err
    _, err = validate_plan([{"task": "woodcut.gather"}], [])
    assert "目录为空" in err


def test_set_plan_rejects_running_step_and_bad_structure(tmp_path):
    mgr, _ = make(tmp_path)
    steps, _ = validate_plan([{"task": "woodcut.gather", "params": {}}], CATALOG)
    goal = mgr.create_goal(description="砍树", source="user", steps=steps).goal
    slot = mgr.check_task_slot("user", "woodcut.gather", {})
    mgr.bind_task(slot, task_id="t1", task_name="woodcut.gather", params={})
    blocked = mgr.set_plan(goal["goal_id"], steps)
    assert not blocked.ok and "正在执行" in blocked.message
    assert not mgr.set_plan(goal["goal_id"], []).ok
    assert not mgr.set_plan("missing", steps).ok


def test_corrupt_file_degrades_safely_and_save_failure_does_not_raise(tmp_path, monkeypatch):
    path = tmp_path / "goals.json"
    path.write_text("{not json", encoding="utf-8")
    audit = FakeAudit()
    mgr = GoalManager(path, clock=lambda: 1000.0, audit=audit)
    assert mgr.last_error
    assert mgr.list_goals() == []
    assert any(r["kind"] == "goal.load.degraded" for r in audit.records)
    assert (tmp_path / "goals.json.corrupt").exists(), "损坏文件保留为备份，不直接丢数据"
    # 降级后仍能正常创建并落盘
    assert mgr.create_goal(description="恢复后的事", source="user").ok
    assert path.exists()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("mcagent.goals.os.replace", boom)
    result = mgr.create_goal(description="写盘失败的事", source="autonomous")
    assert result.ok, "写盘失败不阻塞主流程，内存状态照常推进"
    assert "disk full" in mgr.last_error
    assert any(r["kind"] == "goal.save.failed" for r in audit.records)
    assert not list(tmp_path.glob(".goals-*.tmp"))


def test_deadline_expires_goal_and_promotes_next(tmp_path):
    now = [1000.0]
    audit = FakeAudit()
    mgr = GoalManager(tmp_path / "goals.json", clock=lambda: now[0], audit=audit)
    first = mgr.create_goal(description="限时任务", source="user", limit_seconds=10)
    second = mgr.create_goal(description="下一件事", source="user")
    assert first.goal["status"] == "active" and second.goal["status"] == "queued"
    now[0] = 1011.0
    assert mgr.get(first.goal["goal_id"])["status"] == "failed"
    assert mgr.get(first.goal["goal_id"])["reason"] == "超出时限"
    assert mgr.active_goal("user")["goal_id"] == second.goal["goal_id"]
    assert any(r["kind"] == "goal.expired" for r in audit.records)

def test_append_requirement_replans_pending_step_and_can_be_disabled(tmp_path):
    mgr, audit = make(tmp_path)
    steps, _ = validate_plan([{"task": "woodcut.gather", "params": {}}], CATALOG)
    goal = mgr.create_goal(description="砍树", source="user", steps=steps).goal
    gid = goal["goal_id"]
    assert goal["auto_advance"] is False

    appended = mgr.append_requirement(gid, "顺便留点树苗")
    assert appended.ok and appended.replanned is True
    updated = mgr.get(gid)
    assert updated["auto_advance"] is True
    assert updated["requirements"][-1]["text"] == "顺便留点树苗"
    assert any(r["kind"] == "goal.replanned" for r in audit.records)

    other = mgr.create_goal(description="再砍一次", source="autonomous", steps=steps).goal
    disabled = mgr.append_requirement(other["goal_id"], "只记录", replan=False)
    assert disabled.ok and disabled.replanned is False
    assert mgr.get(other["goal_id"])["auto_advance"] is False
    assert mgr.get(other["goal_id"])["requirements"][-1]["text"] == "只记录"

def test_append_requirement_replans_pending_step_and_can_be_disabled(tmp_path):
    mgr, audit = make(tmp_path)
    steps, _ = validate_plan([{"task": "woodcut.gather", "params": {}}], CATALOG)
    goal = mgr.create_goal(description="砍树", source="user", steps=steps).goal
    gid = goal["goal_id"]
    assert goal["auto_advance"] is False

    appended = mgr.append_requirement(gid, "顺便留点树苗")
    assert appended.ok and appended.replanned is True
    updated = mgr.get(gid)
    assert updated["auto_advance"] is True
    assert updated["requirements"][-1]["text"] == "顺便留点树苗"
    assert any(r["kind"] == "goal.replanned" for r in audit.records)

    other = mgr.create_goal(description="再砍一次", source="autonomous", steps=steps).goal
    disabled = mgr.append_requirement(other["goal_id"], "只记录", replan=False)
    assert disabled.ok and disabled.replanned is False
    assert mgr.get(other["goal_id"])["auto_advance"] is False
    assert mgr.get(other["goal_id"])["requirements"][-1]["text"] == "只记录"
