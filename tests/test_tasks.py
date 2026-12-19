from mcagent.state import StateStore
from mcagent.tasks import TaskManager


def make(tmp_path):
    st = StateStore(tmp_path / "mono-a.sqlite3")
    return TaskManager(st, clock=lambda: 1000.0), st


def submit(mgr, task_id="t1", goal="walk to pine station", **kw):
    return mgr.submit(task_id=task_id, source=kw.pop("source", "user"), requester="ops-1:alex",
                      goal=goal, world="world", dimension="minecraft:overworld",
                      action_scope="move", quantity=1, **kw)


def test_duplicate_submit_three_times_created_once_and_started_once(tmp_path):
    mgr, st = make(tmp_path)
    r1 = submit(mgr)
    r2 = submit(mgr)
    r3 = submit(mgr)
    assert r1.created and not r2.created and not r3.created
    assert r1.task["task_id"] == r3.task["task_id"]
    assert len(mgr.list_tasks()) == 1
    assert mgr.start("t1", skill_version="walk@1").ok
    # starting again never re-executes
    again = mgr.start("t1", skill_version="walk@1")
    assert not again.ok
    # same id different goal rejected
    diff = submit(mgr, task_id="t1", goal="break chest")
    assert not diff.ok and "同号" in diff.message
    st.close()


def test_only_one_world_changing_task_no_hidden_queue(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "walk")
    assert mgr.start("t1", skill_version="walk@1").ok
    second = submit(mgr, "t2", "place torch")
    assert not second.ok and "正在执行其他任务" in second.message
    assert len(mgr.list_tasks()) == 1
    # progress and stop are not queued as tasks
    assert mgr.get("t1")["status"] == "running"
    assert mgr.stop("t1").ok
    assert mgr.get("t1")["status"] == "stopped"
    # stopped task never auto-resumes; a new commission is needed
    assert not mgr.start("t1", skill_version="walk@1").ok
    assert submit(mgr, "t3", "walk").ok
    st.close()


def test_task_states_pause_unknown_and_persistence(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "open lever")
    assert mgr.start("t1", skill_version="interact@1").ok
    assert mgr.mark_step("t1", "approached", intent_emitted=True).ok
    # disconnect/timeout after write intent -> result unknown, only verify
    assert mgr.mark_unknown("t1", "回执丢失").ok
    assert mgr.get("t1")["status"] == "unknown_result"
    assert not mgr.start("t1", skill_version="interact@1").ok
    # cannot complete as success without verification
    assert not mgr.complete("t1", completed=1, remaining=0).ok
    assert mgr.resolve_unknown("t1", verified="already_done").ok
    assert mgr.get("t1")["status"] == "completed"
    assert mgr.get("t1")["completed_count"] == 1
    # restart keeps record and idempotency
    st.close()
    st2 = StateStore(tmp_path / "mono-a.sqlite3")
    mgr2 = TaskManager(st2, clock=lambda: 1000.0)
    assert mgr2.get("t1")["status"] == "completed"
    assert not submit(mgr2, "t1", "open lever").created
    # pause/resume on danger
    assert submit(mgr2, "t2", "walk").ok
    assert mgr2.start("t2", skill_version="walk@1").ok
    assert mgr2.pause("t2", "monster nearby").ok
    assert mgr2.get("t2")["status"] == "paused"
    # second world-changing task still rejected while paused
    assert not submit(mgr2, "t3", "walk").ok
    assert mgr2.resume("t2", allowed=True).ok
    assert mgr2.get("t2")["status"] == "running"
    assert not mgr2.resume("t2", allowed=False).ok
    st2.close()


def test_reject_missing_skill_and_stop_from_pending(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "mine diamonds")
    assert mgr.missing_skill("t1", "mine@1").ok
    assert mgr.get("t1")["status"] == "missing_skill"
    assert not mgr.reject("t1", "缺技能").ok  # already final, no state change
    submit(mgr, "t2", "walk")
    assert mgr.reject("t2", "玩家取消").ok
    assert mgr.get("t2")["status"] == "rejected"
    submit(mgr, "t3", "walk")
    assert mgr.stop("t3").ok
    st.close()


def test_fail_from_pending_running_or_paused_only(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "walk")
    assert mgr.fail("t1", "拒绝原因").ok
    assert mgr.get("t1")["status"] == "failed" and mgr.get("t1")["reason"] == "拒绝原因"
    # 已结束的任务不能再改
    assert not mgr.fail("t1", "再次").ok
    assert not mgr.stop("t1").ok
    # 运行中可标失败；unknown_result 不能直接标失败（必须先核对）
    submit(mgr, "t2", "walk")
    assert mgr.start("t2", skill_version="walk@1").ok
    assert mgr.fail("t2", "寻路失败").ok
    assert mgr.get("t2")["status"] == "failed"
    submit(mgr, "t3", "walk")
    assert mgr.start("t3", skill_version="walk@1").ok
    assert mgr.mark_step("t3", "intent", intent_emitted=True).ok
    assert mgr.mark_unknown("t3", "超时").ok
    assert not mgr.fail("t3", "x").ok
    st.close()
