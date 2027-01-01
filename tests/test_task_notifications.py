"""任务完成通知：模板、去重、重启补发与发送路由。"""

import asyncio
import sqlite3
from types import SimpleNamespace

from mcagent.notifications import (
    TaskNotifier,
    blocked_summary,
    format_event_text,
    format_notification,
    translate_reason,
)
from mcagent.player_client import PlayerClientError, PlayerClientTimeout
from mcagent.skills import CharacterSkills
from mcagent.state import StateStore
from mcagent.tasks import TaskManager


def connected_status(**extra):
    data = {
        "state": "connected",
        "connected": True,
        "username": "Mono_official",
        "self": {"x": 0.0, "y": 64.0, "z": 0.0, "health": 20, "food": 20},
        "players": ["Alice"],
        "motion": None,
    }
    data.update(extra)
    return data


class FakeClient:
    def __init__(self, status=None):
        self._status = status if status is not None else connected_status()
        self.task_status_result = {"runs": [], "active": None, "suspended": []}
        self.task_status_exc = None
        self.calls = []

    async def status(self):
        return self._status

    async def task_catalog(self):
        return {"tasks": [{"name": "woodcut.gather", "title": "伐木", "params": {}}]}

    async def task_run(self, *, run_id, task, params=None, scope=None):
        self.calls.append(("task_run", run_id, task))
        return {"ok": True, "accepted": True, "run_id": run_id, "status": "running"}

    async def task_status(self):
        self.calls.append(("task_status",))
        if self.task_status_exc is not None:
            raise self.task_status_exc
        return self.task_status_result

    async def task_cancel(self, run_id, reason="cancelled"):
        return {"ok": True}


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeLink:
    def __init__(self):
        self.session = SimpleNamespace(node_id="node-1", server_name="测试服")


def make_cfg(*, speak_qq=False, owner_name="owner"):
    pc = SimpleNamespace(
        max_move_distance=256.0,
        nav_timeout_seconds=65.0,
        timeout_seconds=5.0,
        follow_interval_seconds=2.0,
        follow_distance=3.0,
        follow_timeout_seconds=120.0,
        interact_targets=(),
        places=(),
        regions=(),
    )
    return SimpleNamespace(
        player_client=pc,
        limits=SimpleNamespace(chat_max_length=256),
        owner_name=owner_name,
        admins=[
            SimpleNamespace(
                name=owner_name,
                identities=[{"adapter_id": "ops-1", "user_id": "owner-uid"}],
            )
        ],
        autonomy=SimpleNamespace(speak_qq=speak_qq),
    )


def make_env(tmp_path, *, status=None, speak_qq=False, send_qq=None, publish=None, wake=None, path=None):
    path = path or tmp_path / "mono-a.sqlite3"
    st = StateStore(path)
    mgr = TaskManager(st, clock=lambda: 1000.0)
    client = FakeClient(status)
    cfg = make_cfg(speak_qq=speak_qq)
    audit = FakeAudit()
    skills = CharacterSkills(client, mgr, config=cfg, audit=audit)
    sent_qq = []
    published = []

    async def default_send_qq(umo, text):
        sent_qq.append((umo, text))
        return True

    def default_publish(**kwargs):
        published.append(kwargs)
        return True

    notifier = TaskNotifier(
        mgr,
        config=cfg,
        skills=skills,
        link=FakeLink(),
        send_qq=send_qq or default_send_qq,
        publish_mc=publish or default_publish,
        wake_mc=wake,
        audit=audit,
    )
    return SimpleNamespace(
        st=st, mgr=mgr, client=client, cfg=cfg, audit=audit,
        skills=skills, notifier=notifier, sent_qq=sent_qq, published=published,
    )


def submit(env, task_id="t1", *, origin_kind="qq", origin_ref="ops-1:FriendMessage:u1", task="woodcut.gather"):
    out = asyncio.run(
        env.skills.submit_task(
            task, {}, task_id=task_id, requester="u1",
            origin_kind=origin_kind, origin_ref=origin_ref,
        )
    )
    assert "开始做" in out and "已提交" not in out


def finish(env, run_id, result_status, *, reason=None, data=None, summary=None, say=None, verified=None):
    run = {
        "run_id": run_id,
        "task": "woodcut.gather",
        "state": "finished",
        "result_status": result_status,
        "result_reason": reason,
        "result_data": data,
    }
    if summary is not None:
        run["summary"] = summary
    if say is not None:
        run["say"] = say
    if verified is not None:
        run["verified"] = verified
    env.client.task_status_result = {
        "runs": [run],
        "active": None,
        "suspended": [],
    }


# ------------------------------------------------------------------ 模板


def test_notification_templates_and_reason_translation():
    assert format_notification(
        {"task_id": "t1", "task_name": "woodcut.gather", "status": "completed"}
    ) == "砍树做完了"
    assert format_notification(
        {"task_id": "t2", "task_name": "terrain.flatten", "status": "failed", "reason": "no_path"}
    ) == "整平没做成：没有可行路径"
    assert format_notification(
        {"task_id": "t3", "task_name": "terrain.flatten", "status": "failed", "reason": "internal_code"}
    ) == "整平没做成：执行失败"
    assert translate_reason("option_not_applicable") == "当前方案不适用"
    assert translate_reason("已经是中文原因") == "已经是中文原因"

    blocked = format_notification(
        {
            "task_id": "t4", "task_name": "terrain.flatten",
            "status": "paused", "run_status": "blocked", "reason": "missing_materials",
        },
        "缺 dirt 64",
    )
    assert blocked == "整平停下了：缺 dirt 64"
    assert "t4" not in blocked and "terrain.flatten" not in blocked
    assert blocked_summary(
        {"material_request": {"items": [{"item": "dirt", "shortfall": 64}]}}, "missing_materials"
    ) == "缺 dirt 64"
    assert blocked_summary({"required": "pickaxe"}, "no_tool") == "需要镐子"
    assert format_notification(
        {
            "task_id": "t4b", "task_name": "mine.collect",
            "status": "paused", "run_status": "blocked", "reason": "no_tool",
        },
        "需要镐子",
    ) == "采集停下了：需要镐子"
    long = blocked_summary(
        {"material_request": {"summary": "缺料：" + "x" * 100}}, "missing_materials"
    )
    assert len(long) <= 60 and long.endswith("…")
    assert format_notification({"task_id": "t5", "task_name": "x", "status": "stopped"}) is None

    assert format_event_text(
        {"task_id": "e1", "task_name": "woodcut.gather", "status": "completed"}
    ) == "你刚才做的砍树做完了。"
    assert format_event_text(
        {"task_id": "e2", "task_name": "terrain.flatten", "status": "failed", "reason": "no_path"}
    ) == "你刚才做的整平没做成：没有可行路径。"
    assert format_event_text(
        {
            "task_id": "e3", "task_name": "mine.collect",
            "status": "paused", "run_status": "blocked", "reason": "no_tool",
        },
        "需要镐子",
    ) == "你刚才做的采集停下了：需要镐子。"
    assert format_event_text({"task_id": "e4", "task_name": "x", "status": "stopped"}) is None


def test_notification_consumes_kernel_summary_say_and_verified():
    completed = {"task_id": "k1", "task_name": "woodcut.gather", "status": "completed"}
    assert format_notification(completed, run={"summary": "砍到了 3 根原木。", "verified": True}) == "砍到了 3 根原木。"
    unverified = format_notification(
        completed, run={"summary": "砍到了 3 根原木。", "verified": False}
    )
    assert unverified == "砍到了 3 根原木。（还没核实）"
    failed = {"task_id": "k2", "task_name": "terrain.flatten", "status": "failed", "reason": "no_path"}
    assert format_notification(failed, run={"say": "整平这次没做成，暂时先停下。", "verified": False}) == "整平这次没做成，暂时先停下。"
    assert format_notification(failed, run={"say": "", "summary": "整平没有做成。"}) == "整平没做成：没有可行路径"
    assert format_event_text(
        completed, run={"summary": "砍到了 3 根原木。", "verified": True}
    ) == "你刚才做的砍树做完了，内核核对过：砍到了 3 根原木。"
    assert format_event_text(
        completed, run={"summary": "砍到了 3 根原木。", "verified": False}
    ) == "你刚才做的砍树有结果但还没核实，先别说做成了：砍到了 3 根原木。"
    assert format_event_text(
        failed, run={"say": "整平这次没做成，暂时先停下。"}
    ) == "你刚才做的整平没做成：整平这次没做成，暂时先停下。"


def test_poll_once_and_task_status_use_kernel_fields(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="k1")
    finish(env, "k1", "succeeded", summary="砍到了 3 根原木。", verified=True)
    out = asyncio.run(env.skills.task_status("k1"))
    assert "砍到了 3 根原木。" in out and "（还没核实）" not in out
    assert asyncio.run(env.notifier.poll_once()) == ["k1"]
    assert env.sent_qq == [("ops-1:FriendMessage:u1", "砍到了 3 根原木。")]

    submit(env, task_id="k2", task="terrain.flatten")
    finish(env, "k2", "succeeded", summary="把 4 列地面整平了。", verified=False)
    out2 = asyncio.run(env.skills.task_status("k2"))
    assert "把 4 列地面整平了。（还没核实）" in out2
    env.st.close()


def test_poll_once_uses_failure_say_and_task_status_falls_back_to_say(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="f1")
    finish(env, "f1", "failed", reason="no_path", say="砍树这次没做成，暂时先停下。", verified=False)
    out = asyncio.run(env.skills.task_status("f1"))
    assert "砍树这次没做成，暂时先停下。" in out
    assert asyncio.run(env.notifier.poll_once()) == ["f1"]
    assert env.sent_qq == [("ops-1:FriendMessage:u1", "砍树这次没做成，暂时先停下。")]
    env.st.close()


# ------------------------------------------------------------------ QQ / 去重 / 补发


def test_qq_notification_sent_once_and_task_marked_notified(tmp_path):
    env = make_env(tmp_path)
    submit(env)
    finish(env, "t1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["t1"]
    assert env.sent_qq == [("ops-1:FriendMessage:u1", "砍树做完了")]
    row = env.mgr.get("t1")
    assert row["status"] == "completed" and row["notified"] == 1
    assert asyncio.run(env.notifier.poll_once()) == []
    assert len(env.sent_qq) == 1
    env.st.close()


def test_blocked_notification_uses_short_quote_and_is_sent_once(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="b1", task="terrain.flatten")
    finish(
        env, "b1", "blocked", reason="missing_materials",
        data={"material_request": {
            "items": [
                {"item": "dirt", "shortfall": 64},
                {"item": "cobblestone", "shortfall": 16},
            ],
            "summary": "缺料（terrain.flatten，方案 auto）：dirt 需 64 有 0 缺 64",
        }},
    )
    assert asyncio.run(env.notifier.poll_once()) == ["b1"]
    assert env.sent_qq == [
        ("ops-1:FriendMessage:u1", "整平停下了：缺 dirt 64、cobblestone 16")
    ]
    row = env.mgr.get("b1")
    assert row["status"] == "paused" and row["run_status"] == "blocked"
    assert row["notified"] == 1 and row["notify_detail"] == "缺 dirt 64、cobblestone 16"
    assert asyncio.run(env.notifier.poll_once()) == []
    assert len(env.sent_qq) == 1
    env.st.close()


def test_restart_sends_previously_unnotified_final_task(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    env = make_env(tmp_path, path=path)
    submit(env, task_id="r1")
    finish(env, "r1", "succeeded")
    asyncio.run(env.skills.poll_task_runs())
    assert env.mgr.get("r1")["status"] == "completed"
    assert env.mgr.get("r1")["notified"] == 0
    env.st.close()

    env2 = make_env(tmp_path, path=path)
    assert asyncio.run(env2.notifier.poll_once()) == ["r1"]
    assert env2.sent_qq == [("ops-1:FriendMessage:u1", "砍树做完了")]
    env2.st.close()


def test_legacy_task_without_origin_is_not_notified(tmp_path):
    env = make_env(tmp_path)
    env.mgr.submit(
        task_id="old1", source="user", requester="u1",
        goal="task:woodcut.gather", action_scope="task",
    )
    env.mgr.start("old1", skill_version="task@1")
    env.mgr.attach_run("old1", run_id="old1", task_name="woodcut.gather")
    env.mgr.apply_run_result("old1", status="succeeded")
    assert env.mgr.get("old1")["origin_kind"] == ""
    assert asyncio.run(env.notifier.poll_once()) == []
    assert env.sent_qq == []
    assert env.mgr.get("old1")["notified"] == 0
    env.st.close()


def test_user_stopped_task_is_not_notified(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="s1")
    assert env.mgr.stop("s1").ok
    assert asyncio.run(env.notifier.poll_once()) == []
    assert env.sent_qq == []
    assert env.published == []
    env.st.close()


def test_stopped_task_run_status_syncs_to_cancelled_via_poll(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="s2")
    assert env.mgr.get("s2")["run_status"] == "running"
    assert "已叫停" in env.skills.stop("s2")
    assert env.mgr.get("s2")["status"] == "stopped"
    finish(env, "s2", "cancelled", reason="cancelled")
    asyncio.run(env.skills.poll_task_runs())
    row = env.mgr.get("s2")
    assert row["status"] == "stopped" and row["run_status"] == "cancelled"
    out = asyncio.run(env.skills.task_status("s2"))
    assert "正在做的事：砍树（已叫停）" in out
    assert "cancelled" not in out and "running" not in out and "s2" not in out
    assert asyncio.run(env.notifier.poll_once()) == []
    env.st.close()


def test_stopped_task_task_status_syncs_backend_status(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="s3")
    assert "已叫停" in env.skills.stop("s3")
    finish(env, "s3", "cancelled", reason="cancelled")
    out = asyncio.run(env.skills.task_status("s3"))
    assert "正在做的事：砍树（已叫停）" in out
    assert "cancelled" not in out and "running" not in out and "s3" not in out
    assert env.mgr.get("s3")["run_status"] == "cancelled"
    env.st.close()


def test_qq_send_failure_is_audited_and_not_retried(tmp_path):
    calls = []

    async def failing(umo, text):
        calls.append((umo, text))
        return False

    env = make_env(tmp_path, send_qq=failing)
    submit(env, task_id="f1")
    finish(env, "f1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == []
    assert len(calls) == 1
    assert env.mgr.get("f1")["notified"] == 1
    assert any(
        r["kind"] == "task.notify.failed" and r["task_id"] == "f1" and r["channel"] == "qq"
        for r in env.audit.records
    )
    assert asyncio.run(env.notifier.poll_once()) == []
    assert len(calls) == 1
    env.st.close()


# ------------------------------------------------------------------ MC / 自主


def test_mc_notification_publishes_with_character_name_and_server(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="m1", origin_kind="mc", origin_ref="")
    finish(env, "m1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["m1"]
    assert env.published == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "player": "Mono_official",
        "text": "砍树做完了",
    }]
    assert env.sent_qq == []
    env.st.close()


def test_mc_notification_skipped_when_character_offline(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="m2", origin_kind="mc", origin_ref="")
    env.client._status = {
        "state": "disconnected", "connected": False, "username": "Mono_official", "self": None,
    }
    finish(env, "m2", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == []
    assert env.published == []
    assert env.sent_qq == []
    assert env.mgr.get("m2")["notified"] == 1
    assert any(r["kind"] == "task.notify.skipped" for r in env.audit.records)
    assert asyncio.run(env.notifier.poll_once()) == []
    env.st.close()


def test_autonomous_notification_routes_mc_and_owner_qq_when_speak_qq(tmp_path):
    env = make_env(tmp_path, speak_qq=True)
    submit(env, task_id="a1", origin_kind="autonomous", origin_ref="")
    finish(env, "a1", "failed", reason="died")
    assert asyncio.run(env.notifier.poll_once()) == ["a1"]
    assert env.published == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "player": "Mono_official",
        "text": "砍树没做成：角色死亡",
    }]
    assert env.sent_qq == [("ops-1:FriendMessage:owner-uid", "砍树没做成：角色死亡")]
    env.st.close()


def test_autonomous_notification_only_mc_when_speak_qq_off(tmp_path):
    env = make_env(tmp_path, speak_qq=False)
    submit(env, task_id="a2", origin_kind="autonomous", origin_ref="")
    finish(env, "a2", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["a2"]
    assert len(env.published) == 1
    assert env.sent_qq == []
    env.st.close()


def test_mc_notification_uses_event_wake_when_available(tmp_path):
    woke = []
    published = []

    def wake(task, text):
        woke.append((task["task_id"], text))
        return True

    def publish(**kwargs):
        published.append(kwargs)
        return True

    env = make_env(tmp_path, wake=wake, publish=publish)
    submit(env, task_id="w1", origin_kind="mc", origin_ref="")
    finish(env, "w1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["w1"]
    assert woke == [("w1", "你刚才做的砍树做完了。")]
    assert published == []
    assert env.mgr.get("w1")["notified"] == 1
    assert env.sent_qq == []
    env.st.close()


def test_mc_notification_falls_back_when_wake_fails_or_raises(tmp_path):
    published = []

    def publish(**kwargs):
        published.append(kwargs)
        return True

    env = make_env(tmp_path, wake=lambda task, text: False, publish=publish)
    submit(env, task_id="w2", origin_kind="mc", origin_ref="")
    finish(env, "w2", "failed", reason="died")
    assert asyncio.run(env.notifier.poll_once()) == ["w2"]
    assert published == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "player": "Mono_official",
        "text": "砍树没做成：角色死亡",
    }]
    env.st.close()

    published2 = []

    def publish2(**kwargs):
        published2.append(kwargs)
        return True

    def broken_wake(task, text):
        raise RuntimeError("boom")

    env2 = make_env(tmp_path, path=tmp_path / "mono-b.sqlite3", wake=broken_wake, publish=publish2)
    submit(env2, task_id="w3", origin_kind="mc", origin_ref="")
    finish(env2, "w3", "succeeded")
    assert asyncio.run(env2.notifier.poll_once()) == ["w3"]
    assert published2 and published2[0]["text"] == "砍树做完了"
    env2.st.close()


def test_mc_event_origin_notifies_fixed_text_without_waking(tmp_path):
    woke = []
    published = []

    def wake(task, text):
        woke.append(text)
        return True

    def publish(**kwargs):
        published.append(kwargs)
        return True

    env = make_env(tmp_path, wake=wake, publish=publish)
    submit(env, task_id="e1", origin_kind="mc_event", origin_ref="")
    finish(env, "e1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["e1"]
    assert woke == []
    assert published == [{
        "server_id": "node-1",
        "server_name": "测试服",
        "player": "Mono_official",
        "text": "砍树做完了",
    }]
    env.st.close()


# ------------------------------------------------------------------ 查询失败 / 迁移 / 发起处透传


def test_backend_query_failure_skips_round_without_misjudging(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="q1")
    env.client.task_status_exc = PlayerClientTimeout("slow")
    assert asyncio.run(env.notifier.poll_once()) == []
    row = env.mgr.get("q1")
    assert row["status"] == "running" and row["notified"] == 0
    assert env.sent_qq == []

    env.client.task_status_exc = None
    finish(env, "q1", "succeeded")
    assert asyncio.run(env.notifier.poll_once()) == ["q1"]
    assert env.mgr.get("q1")["status"] == "completed"
    env.st.close()


def test_submit_task_and_run_do_pass_origin_through(tmp_path):
    env = make_env(tmp_path)
    submit(env, task_id="o1", origin_kind="qq", origin_ref="ops-1:FriendMessage:u1")
    row = env.mgr.get("o1")
    assert row["origin_kind"] == "qq" and row["origin_ref"] == "ops-1:FriendMessage:u1"
    env.mgr.stop("o1")

    asyncio.run(env.skills.run_do("woodcut.gather", {}, origin_kind="mc", origin_ref=""))
    latest = next(r for r in env.mgr.list_tasks() if r["task_id"] != "o1")
    assert latest["origin_kind"] == "mc" and latest["origin_ref"] == ""
    env.st.close()


def test_v7_database_upgrade_adds_notification_columns_with_empty_defaults(tmp_path):
    path = tmp_path / "mono-a.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE task (
            task_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            requester TEXT NOT NULL DEFAULT '',
            world TEXT NOT NULL DEFAULT '',
            dimension TEXT NOT NULL DEFAULT '',
            goal TEXT NOT NULL,
            action_scope TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1,
            skill_version TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            completed_count INTEGER NOT NULL DEFAULT 0,
            remaining_count INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            evidence_ref TEXT NOT NULL DEFAULT '',
            last_verified_step TEXT NOT NULL DEFAULT '',
            intent_emitted INTEGER NOT NULL DEFAULT 0,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            task_name TEXT NOT NULL DEFAULT '',
            task_params TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            run_status TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO task (task_id, source, goal, status, created_at, updated_at)
        VALUES ('legacy', 'user', 'walk', 'completed', 1.0, 1.0);
        PRAGMA user_version = 7;
        """
    )
    conn.commit()
    conn.close()
    store = StateStore(path)
    try:
        cols = {row["name"] for row in store.query("PRAGMA table_info(task)")}
        assert {"origin_kind", "origin_ref", "notified", "notify_detail"} <= cols
        row = store.query("SELECT * FROM task WHERE task_id='legacy'")[0]
        assert row["origin_kind"] == "" and row["origin_ref"] == ""
        assert row["notified"] == 0 and row["notify_detail"] == ""
    finally:
        store.close()


REQUIRED_REASON_LABELS = [
    "block_not_allowed", "capability_unavailable", "food_full", "no_held_item",
    "no_open_window", "not_connected", "not_food", "not_found", "not_interactable",
    "target_occupied", "unsupported_target",
]


def test_core_reasons_have_chinese_labels():
    for reason in REQUIRED_REASON_LABELS:
        out = translate_reason(reason)
        assert out and out != "执行失败" and out != reason, reason
