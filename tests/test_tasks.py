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
    # paused 不占根任务槽：暂停期间可以提交新任务，暂停的任务仍留在表里
    assert mgr2.active_task() is None
    assert submit(mgr2, "t3", "place torch").ok
    assert mgr2.active_task()["task_id"] == "t3"
    # 旧的 paused 任务仍可查询与叫停
    assert mgr2.get("t2")["status"] == "paused"
    assert mgr2.stop("t2").ok
    assert mgr2.get("t2")["status"] == "stopped"
    assert mgr2.stop("t3").ok
    # 槽位空闲后暂停/继续照常工作
    assert submit(mgr2, "t4", "walk").ok
    assert mgr2.start("t4", skill_version="walk@1").ok
    assert mgr2.pause("t4", "monster nearby").ok
    assert mgr2.resume("t4", allowed=True).ok
    assert mgr2.get("t4")["status"] == "running"
    assert not mgr2.resume("t4", allowed=False).ok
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


def test_stop_signal_calls_hook_once_when_state_transitions(tmp_path):
    calls = []
    st = StateStore(tmp_path / "mono-a.sqlite3")
    mgr = TaskManager(st, clock=lambda: 1000.0, stop_hook=lambda tid: calls.append(tid))
    submit(mgr, "t1", "walk to pine station")
    assert mgr.start("t1", skill_version="walk@1").ok
    first = mgr.stop("t1")
    assert first.ok and calls == ["t1"]
    # 已停止的任务不重复发停止信号
    again = mgr.stop("t1")
    assert not again.ok and calls == ["t1"]
    st.close()


def test_stop_signal_failure_keeps_task_stopped_and_reports(tmp_path):
    def boom(task_id):
        raise RuntimeError("sidecar unreachable")

    st = StateStore(tmp_path / "mono-a.sqlite3")
    mgr = TaskManager(st, clock=lambda: 1000.0, stop_hook=boom)
    submit(mgr, "t1", "walk")
    assert mgr.start("t1", skill_version="walk@1").ok
    result = mgr.stop("t1")
    assert result.ok and mgr.get("t1")["status"] == "stopped"
    assert "停止信号" in result.message
    assert not mgr.start("t1", skill_version="walk@1").ok
    st.close()


def test_stop_signal_fires_once_for_pending_task_and_not_for_final(tmp_path):
    calls = []
    st = StateStore(tmp_path / "mono-a.sqlite3")
    mgr = TaskManager(st, clock=lambda: 1000.0, stop_hook=lambda tid: calls.append(tid))
    submit(mgr, "t1", "walk")
    # 尚未 start 的 pending 任务转为 stopped 时同样只发一次停止信号
    assert mgr.stop("t1").ok and calls == ["t1"]
    # 已停止 / 不存在 / 已拒绝（终态）的任务不再发停止信号
    assert not mgr.stop("t1").ok
    assert not mgr.stop("missing").ok
    submit(mgr, "t2", "walk")
    assert mgr.reject("t2", "玩家取消").ok
    assert not mgr.stop("t2").ok
    assert calls == ["t1"]
    st.close()


def test_attach_run_and_apply_run_result_mapping(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "task:woodcut.gather")
    assert mgr.start("t1", skill_version="task@1").ok
    att = mgr.attach_run("t1", run_id="r1", task_name="woodcut.gather", task_params='{"count":2}')
    assert att.ok
    row = mgr.get("t1")
    assert row["run_id"] == "r1" and row["task_name"] == "woodcut.gather"
    assert row["task_params"] == '{"count":2}' and row["run_status"] == "accepted"
    assert mgr.set_run_status("t1", "running").ok
    done = mgr.apply_run_result("t1", status="succeeded")
    assert done.ok
    row = mgr.get("t1")
    assert row["status"] == "completed" and row["run_status"] == "succeeded"
    assert row["completed_count"] == 1 and row["remaining_count"] == 0
    # 终态不再改状态
    assert not mgr.apply_run_result("t1", status="failed").ok

    submit(mgr, "t2", "task:terrain.flatten")
    assert mgr.start("t2", skill_version="task@1").ok
    assert mgr.apply_run_result("t2", status="blocked", reason="没有授权存储点").ok
    row = mgr.get("t2")
    assert row["status"] == "paused" and row["run_status"] == "blocked"
    assert "没有授权存储点" in row["reason"]
    assert mgr.apply_run_result("t2", status="cancelled", reason="玩家取消").ok
    row = mgr.get("t2")
    assert row["status"] == "stopped" and row["stop_requested"] == 1

    submit(mgr, "t3", "task:mine.collect")
    assert mgr.start("t3", skill_version="task@1").ok
    assert mgr.apply_run_result("t3", status="failed", reason="no_path").ok
    assert mgr.get("t3")["status"] == "failed"
    st.close()


def test_attach_run_rejects_invalid_and_unknown_result_not_completed(tmp_path):
    mgr, st = make(tmp_path)
    submit(mgr, "t1", "task:woodcut.gather")
    assert mgr.start("t1", skill_version="task@1").ok
    assert not mgr.attach_run("t1", run_id="", task_name="x").ok
    assert not mgr.attach_run("t1", run_id="r1", task_name="").ok
    assert mgr.attach_run("t1", run_id="r1", task_name="woodcut.gather").ok
    assert mgr.mark_step("t1", "intent:task_run", intent_emitted=True).ok
    assert mgr.mark_unknown("t1", "受理超时").ok
    assert not mgr.apply_run_result("t1", status="succeeded").ok
    assert mgr.get("t1")["status"] == "unknown_result"
    st.close()


def test_origin_kind_accepts_mc_event_and_rejects_unknown(tmp_path):
    mgr, st = make(tmp_path)
    ok = mgr.submit(
        task_id="e1", source="user", requester="event", goal="task:woodcut.gather",
        action_scope="task", origin_kind="mc_event", origin_ref="",
    )
    assert ok.ok and ok.created
    assert mgr.get("e1")["origin_kind"] == "mc_event"

    bad = mgr.submit(
        task_id="e2", source="user", requester="event", goal="task:woodcut.gather",
        action_scope="task", origin_kind="magic", origin_ref="",
    )
    assert not bad.ok and "mc_event" in bad.message
    st.close()


def test_origin_kind_accepts_mc_event_and_rejects_unknown(tmp_path):
    mgr, st = make(tmp_path)
    ok = mgr.submit(
        task_id="e1", source="user", requester="event", goal="task:woodcut.gather",
        action_scope="task", origin_kind="mc_event", origin_ref="",
    )
    assert ok.ok and ok.created
    assert mgr.get("e1")["origin_kind"] == "mc_event"

    bad = mgr.submit(
        task_id="e2", source="user", requester="event", goal="task:woodcut.gather",
        action_scope="task", origin_kind="magic", origin_ref="",
    )
    assert not bad.ok and "mc_event" in bad.message
    st.close()
