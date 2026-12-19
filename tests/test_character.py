import asyncio
import inspect

from mcagent.character import (
    CharacterService,
    format_character_status,
    format_inventory_for_llm,
    sanitize_chat,
    skill_version,
)
from mcagent.player_client import PlayerClientError, PlayerClientTimeout
from mcagent.state import StateStore
from mcagent.tasks import TaskManager


def pos(x, y, z):
    return {"x": float(x), "y": float(y), "z": float(z)}


def connected(pos3=(0.0, 64.0, 0.0), players=("Mono_official",)):
    return {
        "connected": True,
        "client_status": "Playing",
        "username": "Mono_official",
        "server": {"host": "127.0.0.1", "port": 25575, "version": "26.3"},
        "self": {
            "health": 20.0,
            "food": 20,
            "gamemode": "Survival",
            "position": pos(*pos3),
            "on_ground": True,
            "dimension": "minecraft:overworld",
        },
        "players": [{"name": n} for n in players],
    }


class FakeClient:
    def __init__(self, status=None):
        self.status_state = status or connected()
        self.inventory_state = {
            "connected": True,
            "held_slot": 2,
            "slots": [
                {"slot": 36, "item": "minecraft:cobblestone", "count": 64},
                {"slot": 37, "item": "minecraft:cobblestone", "count": 6},
                {"slot": 0, "item": "minecraft:iron_pickaxe", "count": 1, "name": "Pine Pick"},
            ],
        }
        self.nav_impl = None
        self.nav_calls = []
        self.chat_calls = []
        self.respawn_calls = 0
        self.respawn_state = None
        self.respawn_error = None

    async def status(self):
        return self.status_state

    async def inventory(self):
        return self.inventory_state

    async def chat(self, message):
        self.chat_calls.append(message)
        return {"ok": True}

    async def respawn(self):
        self.respawn_calls += 1
        if self.respawn_error is not None:
            raise self.respawn_error
        if self.respawn_state is not None:
            self.status_state = self.respawn_state
        return {"ok": True}

    async def nav(self, x, y, z, *, range_radius=1, timeout=65.0):
        self.nav_calls.append({"x": x, "y": y, "z": z, "range": range_radius, "timeout": timeout})
        if self.nav_impl is not None:
            result = self.nav_impl(x, y, z, range_radius)
            if inspect.isawaitable(result):
                await result
        return {"ok": True}


class FakeAudit:
    def __init__(self):
        self.lines = []

    def write(self, payload):
        self.lines.append(payload)

    def kinds(self):
        return [line.get("kind") for line in self.lines]


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t


def make(tmp_path, client, *, lookup=None, clock=None, sleep=None, **kw):
    st = StateStore(tmp_path / "mono-a.sqlite3")
    tasks = TaskManager(st, clock=lambda: 1000.0)
    audit = FakeAudit()
    svc = CharacterService(
        client,
        tasks,
        audit=audit,
        lookup_player=lookup,
        notify=None,
        clock=clock or FakeClock(),
        sleep=sleep or asyncio.sleep,
        **kw,
    )
    return svc, tasks, audit, st


def test_skill_versions_are_explicit():
    assert skill_version("go") == "character.go@1"
    assert skill_version("follow") == "character.follow@1"
    assert skill_version("say") == "character.say@1"


def test_status_text_marks_disconnected_and_active_task():
    raw = connected()
    text = format_character_status(raw)
    assert "角色名：Mono_official" in text
    assert "(0.00, 64.00, 0.00)" in text
    assert "当前没有进行中的角色任务" in text
    assert "Mono_official" in text
    task_text = format_character_status(raw, {"task_id": "t1", "status": "running", "goal": "前往坐标 (1, 64, 1)"})
    assert "当前角色任务：t1（running）前往坐标 (1, 64, 1)" in task_text
    off = format_character_status({"connected": False, "client_status": "Disconnected", "disconnect_reason": "ConnectionLost"})
    assert "未连接服务器" in off and "ConnectionLost" in off


def test_inventory_text_and_empty_backpack():
    inv = {
        "connected": True,
        "held_slot": 2,
        "slots": [
            {"slot": 36, "item": "minecraft:cobblestone", "count": 64},
            {"slot": 0, "item": "minecraft:iron_pickaxe", "count": 1, "name": "Pine Pick"},
            None,
        ],
    }
    text = format_inventory_for_llm(inv)
    assert "当前选中快捷栏槽位：2" in text
    assert "槽 36：minecraft:cobblestone ×64" in text
    assert "槽 0：minecraft:iron_pickaxe ×1（Pine Pick）" in text
    assert "背包为空" in format_inventory_for_llm({"connected": True, "held_slot": 0, "slots": []})
    assert "未连接" in format_inventory_for_llm({"connected": False})


def test_say_sanitizes_control_chars_and_limits_length(tmp_path):
    assert sanitize_chat("  你好\n\t世界  ", 20) == "你好 世界"
    assert len(sanitize_chat("a" * 50, 10)) == 10
    assert sanitize_chat("\x01\x02", 10) == ""

    async def run():
        client = FakeClient()
        svc, _, audit, st = make(tmp_path, client)
        try:
            assert "说话内容为空" in await svc.say("   ")
            assert await svc.say("大家好\n我是 mono") == "已在 MC 公屏说出：大家好 我是 mono"
            assert client.chat_calls == ["大家好 我是 mono"]
            assert "character.say" in audit.kinds()
        finally:
            st.close()

    asyncio.run(run())


def test_go_to_coords_reaches_and_completes(tmp_path):
    client = FakeClient()
    notifier = []

    async def main():
        async def notify(origin, text):
            notifier.append((origin, text))

        st = StateStore(tmp_path / "mono-a.sqlite3")
        tasks = TaskManager(st, clock=lambda: 1000.0)
        audit = FakeAudit()
        svc = CharacterService(client, tasks, audit=audit, notify=notify, clock=FakeClock())

        def arrive(x, y, z, radius):
            client.status_state["self"]["position"] = pos(x, y, z)

        client.nav_impl = arrive
        started = await svc.start_go(actor_name="Alice", coords=(10, 64, -2), task_id="task-go-1", origin="umo-1")
        assert started.ok and started.task_id == "task-go-1"
        await svc.drain()
        task = tasks.get("task-go-1")
        assert task["status"] == "completed"
        assert task["skill_version"] == "character.go@1"
        assert task["requester"] == "Alice"
        assert task["action_scope"] == "character.go"
        assert client.nav_calls == [{"x": 10.0, "y": 64.0, "z": -2.0, "range": 1, "timeout": 65.0}]
        assert notifier and notifier[0][0] == "umo-1" and "到达目标附近" in notifier[0][1]
        assert audit.kinds() == ["character.task.started", "character.task.completed"]
        started_line = audit.lines[0]
        assert started_line["before"] == [0.0, 64.0, 0.0]
        assert started_line["target"] == [10.0, 64.0, -2.0]
        st.close()

    asyncio.run(main())


def test_go_to_player_uses_lookup_and_rejects_bad_targets(tmp_path):
    client = FakeClient()
    lookup_calls = []

    async def lookup(name):
        lookup_calls.append(name)
        if name == "Alice":
            return {"position": pos(5, 64, 0)}
        return None

    async def main():
        svc, tasks, _, st = make(tmp_path, client, lookup=lookup)
        client.nav_impl = lambda x, y, z, r: client.status_state["self"]["position"].update(pos(x, y, z))

        bad = await svc.start_go(actor_name="Alice", coords=(1, 2, float("nan")))
        assert not bad.ok and "有限数字" in bad.message
        both = await svc.start_go(actor_name="Alice", target_player="Alice", coords=(1, 2, 3))
        assert not both.ok and "只能选一种" in both.message
        offline = await svc.start_go(actor_name="Alice", target_player="Bob")
        assert not offline.ok and "无法定位玩家 Bob" in offline.message
        far = await svc.start_go(actor_name="Alice", target_player="Alice", coords=(999, 64, 0))
        assert not far.ok and "只能选一种" in far.message

        ok = await svc.start_go(actor_name="Alice", target_player="Alice", task_id="go-alice")
        assert ok.ok
        await svc.drain()
        assert tasks.get("go-alice")["status"] == "completed"
        assert tasks.get("go-alice")["goal"] == "前往玩家 Alice 附近"
        assert client.nav_calls[-1]["x"] == 5.0 and client.nav_calls[-1]["range"] == 2
        assert lookup_calls == ["Bob", "Alice"]
        # 过远坐标被拒绝且不产生任务记录
        too_far = await svc.start_go(actor_name="Alice", coords=(999, 64, 0))
        assert not too_far.ok and "目标距离过远" in too_far.message
        assert len(tasks.list_tasks()) == 1
        st.close()

    asyncio.run(main())


def test_go_nav_error_marks_failed_and_notifies(tmp_path):
    client = FakeClient()

    async def main():
        notifier = []

        async def notify(origin, text):
            notifier.append(text)

        svc, tasks, audit, st = make(tmp_path, client)
        svc.notify = notify

        def fail_nav(x, y, z, r):
            raise PlayerClientError("No path to the goal was found.")

        client.nav_impl = fail_nav
        res = await svc.start_go(actor_name="Alice", coords=(10, 64, 0), task_id="go-fail", origin="umo")
        await svc.drain()
        task = tasks.get("go-fail")
        assert task["status"] == "failed" and "No path" in task["reason"]
        assert any("未完成" in t and "No path" in t for t in notifier)
        assert "character.task.failed" in audit.kinds()
        st.close()

    asyncio.run(main())


def test_go_nav_timeout_is_unknown_result_and_not_resent(tmp_path):
    client = FakeClient()

    async def main():
        notifier = []

        async def notify(origin, text):
            notifier.append(text)

        svc, tasks, _, st = make(tmp_path, client)
        svc.notify = notify

        def timeout_nav(x, y, z, r):
            raise PlayerClientTimeout("bridge timeout")

        client.nav_impl = timeout_nav
        await svc.start_go(actor_name="Alice", coords=(10, 64, 0), task_id="go-timeout", origin="umo")
        await svc.drain()
        task = tasks.get("go-timeout")
        assert task["status"] == "unknown_result"
        assert "超时" in task["reason"]
        assert len(client.nav_calls) == 1  # 不自动重发
        assert any("结果未知" in t for t in notifier)
        st.close()

    asyncio.run(main())


def test_only_one_active_task_and_stop_does_not_override(tmp_path):
    client = FakeClient()

    async def main():
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def hanging_nav(x, y, z, r):
            entered.set()
            await gate.wait()

        client.nav_impl = hanging_nav
        svc, tasks, audit, st = make(tmp_path, client)
        first = await svc.start_go(actor_name="Alice", coords=(10, 64, 0), task_id="go-1")
        assert first.ok
        await entered.wait()
        second = await svc.start_go(actor_name="Alice", coords=(1, 64, 1))
        assert not second.ok and "正在执行其他任务" in second.message

        stopped = await svc.stop(actor_name="Alice")
        assert "已叫停任务 go-1" in stopped and "不支持取消已经开始的寻路" in stopped
        gate.set()
        await svc.drain()
        task = tasks.get("go-1")
        assert task["status"] == "stopped"
        assert "character.task.stop_requested" in audit.kinds()
        assert "character.task.completed" not in audit.kinds()

        assert "当前没有进行中的角色任务" in await svc.stop(actor_name="Alice")
        assert "不存在" in await svc.stop(actor_name="Alice", task_id="nope")
        assert "无需叫停" in await svc.stop(actor_name="Alice", task_id="go-1")
        st.close()

    asyncio.run(main())


def test_duplicate_task_id_is_idempotent(tmp_path):
    client = FakeClient()
    client.nav_impl = lambda x, y, z, r: client.status_state["self"]["position"].update(pos(x, y, z))

    async def main():
        svc, tasks, _, st = make(tmp_path, client)
        first = await svc.start_go(actor_name="Alice", coords=(3, 64, 0), task_id="go-dup")
        await svc.drain()
        nav_count = len(client.nav_calls)
        again = await svc.start_go(actor_name="Alice", coords=(3, 64, 0), task_id="go-dup")
        assert again.ok and "不会重复执行" in again.message
        assert len(client.nav_calls) == nav_count
        assert len(tasks.list_tasks()) == 1
        st.close()

    asyncio.run(main())


def test_follow_tracks_target_until_timeout(tmp_path):
    client = FakeClient()
    clock = FakeClock(1000.0)

    async def fake_sleep(seconds):
        clock.t += seconds
        await asyncio.sleep(0)

    target_pos = {}

    async def lookup(name):
        return {"position": target_pos.get(name)}

    async def main():
        notifier = []

        async def notify(origin, text):
            notifier.append((origin, text))

        svc, tasks, audit, st = make(
            tmp_path,
            client,
            lookup=lookup,
            clock=clock,
            sleep=fake_sleep,
            follow_interval_seconds=10.0,
            follow_timeout_seconds=30.0,
        )
        svc.notify = notify
        target_pos["Alice"] = pos(20, 64, 0)
        client.nav_impl = lambda x, y, z, r: client.status_state["self"]["position"].update(pos(x, y, z))

        started = await svc.start_follow(actor_name="Bob", player="Alice", task_id="follow-1", origin="umo-2")
        assert started.ok and "最长 30 秒" in started.message
        await svc.drain()
        task = tasks.get("follow-1")
        assert task["status"] == "completed"
        assert task["skill_version"] == "character.follow@1"
        assert task["goal"] == "跟随玩家 Alice"
        # 第一次跟到目标附近后不再发寻路，直到达到最长时长
        assert len(client.nav_calls) == 1
        assert notifier and notifier[-1][0] == "umo-2" and "达到最长时长" in notifier[-1][1]
        assert audit.kinds() == ["character.task.started", "character.task.completed"]
        st.close()

    asyncio.run(main())


def test_follow_target_offline_fails_and_stop_ends_loop(tmp_path):
    client = FakeClient()
    clock = FakeClock(1000.0)

    async def fake_sleep(seconds):
        clock.t += seconds
        await asyncio.sleep(0)

    online = {"Alice": pos(1, 64, 0)}

    async def lookup(name):
        return {"position": online.get(name)} if name in online else None

    async def main():
        svc, tasks, _, st = make(
            tmp_path, client, lookup=lookup, clock=clock, sleep=fake_sleep, follow_interval_seconds=10.0
        )
        offline = await svc.start_follow(actor_name="Bob", player="Ghost", task_id="follow-off")
        assert not offline.ok and "无法定位玩家 Ghost" in offline.message

        gate = asyncio.Event()

        async def slow_nav(x, y, z, r):
            await gate.wait()

        client.nav_impl = slow_nav
        started = await svc.start_follow(actor_name="Bob", player="Alice", task_id="follow-stop")
        assert started.ok
        await asyncio.sleep(0)
        text = await svc.stop(actor_name="Bob", task_id="follow-stop")
        assert "已叫停任务 follow-stop" in text
        gate.set()
        await svc.drain()
        assert tasks.get("follow-stop")["status"] == "stopped"
        st.close()

        # 目标中途下线 → 跟随失败并通知
        online["Alice"] = pos(50, 64, 0)
        client2 = FakeClient()
        svc2, tasks2, _, st2 = make(
            tmp_path / "second",
            client2,
            lookup=lookup,
            clock=FakeClock(1000.0),
            sleep=fake_sleep,
            follow_interval_seconds=10.0,
            follow_timeout_seconds=60.0,
        )
        notes = []

        async def notify(origin, text):
            notes.append(text)

        svc2.notify = notify

        def vanish(x, y, z, r):
            online.pop("Alice", None)

        client2.nav_impl = vanish
        started = await svc2.start_follow(actor_name="Bob", player="Alice", task_id="follow-gone", origin="umo")
        assert started.ok
        await svc2.drain()
        task = tasks2.get("follow-gone")
        assert task["status"] == "failed" and "已不在线" in task["reason"]
        assert any("未完成" in n and "已不在线" in n for n in notes)
        st2.close()

    asyncio.run(main())


def dead_status():
    raw = connected(pos3=(-38.7, 84.0, 3.3))
    raw["self"]["health"] = 0
    return raw


def test_dead_character_status_tells_mono_to_respawn():
    text = format_character_status(dead_status())
    assert "血量：0" in text
    assert "已死亡" in text and "mc_character_respawn" in text and "不会自动复活" in text
    assert "已死亡" not in format_character_status(connected())


def test_respawn_only_when_dead_and_reports_new_position(tmp_path):
    async def run():
        client = FakeClient(status=dead_status())
        client.respawn_state = connected(pos3=(-52.5, 78.0, 0.5))
        svc, _, audit, st = make(tmp_path, client)
        try:
            msg = await svc.respawn(actor_name="Bob")
            assert "重生点复活" in msg and "血量 20.0" in msg and "(-52.5, 78.0, 0.5)" in msg
            assert client.respawn_calls == 1
            assert "character.respawn" in audit.kinds()
            # 活着时不会重复复活
            again = await svc.respawn(actor_name="Bob")
            assert "无需复活" in again and client.respawn_calls == 1
        finally:
            st.close()

    asyncio.run(run())


def test_go_and_follow_rejected_while_dead(tmp_path):
    async def run():
        client = FakeClient(status=dead_status())
        svc, tasks, _, st = make(tmp_path, client)
        try:
            res = await svc.start_go(actor_name="Bob", coords=(1, 2, 3), origin="umo")
            assert not res.ok and "已死亡" in res.message and "mc_character_respawn" in res.message
            res = await svc.start_follow(actor_name="Bob", player="Alice", origin="umo")
            assert not res.ok and "已死亡" in res.message
            assert tasks.active_task() is None
            assert client.nav_calls == []
        finally:
            st.close()

    asyncio.run(run())


def test_follow_aborts_and_notifies_when_character_dies(tmp_path):
    async def run():
        lookup_calls = []
        online = {"Alice": (10.0, 64.0, 0.0)}

        async def lookup(name):
            lookup_calls.append(name)
            target = online.get(name)
            return {"position": pos(*target)} if target else None

        client = FakeClient(status=connected())
        svc, tasks, _, st = make(
            tmp_path,
            client,
            lookup=lookup,
            clock=FakeClock(1000.0),
            sleep=lambda s: asyncio.sleep(0),
            follow_interval_seconds=10.0,
            follow_timeout_seconds=60.0,
        )
        notes = []

        async def notify(origin, text):
            notes.append(text)

        svc.notify = notify

        def die(x, y, z, r):
            client.status_state = dead_status()

        client.nav_impl = die
        started = await svc.start_follow(actor_name="Bob", player="Alice", task_id="follow-die", origin="umo")
        assert started.ok
        await svc.drain()
        task = tasks.get("follow-die")
        assert task["status"] == "failed" and "死亡" in task["reason"]
        assert any("未完成" in n and "死亡" in n for n in notes)
        st.close()

    asyncio.run(run())
