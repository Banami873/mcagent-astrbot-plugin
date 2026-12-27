"""专注模式：配置校验、长期目标持久化、状态机、笔记上限与失败/上限暂停。"""

import json
from pathlib import Path

import pytest

from mcagent.config import AutonomyConfig, ConfigError, load_config
from mcagent.focus import (
    FOCUS_ACTIVE,
    FOCUS_COMPLETED,
    FOCUS_PAUSED,
    FOCUS_STOPPED,
    MAX_NOTES,
    FocusManager,
    failure_reminder,
    limit_reminder,
)
from tests.conftest import make_raw

NOW = 1000.0


class FakeClock:
    def __init__(self, ts=NOW):
        self.now = ts

    def __call__(self):
        return self.now


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


def make(tmp_path, *, config=None, clock=None, audit=None):
    audit = audit or FakeAudit()
    clock = clock or FakeClock()
    mgr = FocusManager(
        tmp_path / "focus.json",
        config=config or AutonomyConfig(focus_enabled=True),
        clock=clock,
        audit=audit,
    )
    return mgr, audit, clock


# ------------------------------------------------------------------ config
def test_focus_config_defaults_parse_and_schema():
    cfg = load_config(make_raw(), env={})
    assert cfg.autonomy.focus_enabled is False
    assert cfg.autonomy.focus_max_turns == 20
    assert cfg.autonomy.focus_max_minutes == 120
    assert cfg.autonomy.focus_failure_limit == 3

    cfg = load_config(
        make_raw(
            autonomy={
                "focus_enabled": True,
                "focus_max_turns": 5,
                "focus_max_minutes": 30,
                "focus_failure_limit": 2,
            }
        ),
        env={},
    )
    assert cfg.autonomy.focus_enabled is True
    assert cfg.autonomy.focus_max_turns == 5
    assert cfg.autonomy.focus_max_minutes == 30
    assert cfg.autonomy.focus_failure_limit == 2

    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    items = schema["autonomy"]["items"]
    assert items["focus_enabled"]["default"] is False
    assert items["focus_max_turns"]["default"] == 20
    assert items["focus_max_minutes"]["default"] == 120
    assert items["focus_failure_limit"]["default"] == 3


@pytest.mark.parametrize(
    "key,value",
    [
        ("focus_max_turns", 0),
        ("focus_max_turns", 101),
        ("focus_max_minutes", 0),
        ("focus_max_minutes", 1441),
        ("focus_failure_limit", 0),
        ("focus_failure_limit", 11),
    ],
)
def test_focus_config_bounds(key, value):
    with pytest.raises(ConfigError, match=key):
        load_config(make_raw(autonomy={key: value}), env={})


# ------------------------------------------------------------------ persistence
def test_focus_goal_persists_across_reload_with_atomic_write(tmp_path):
    mgr, audit, clock = make(tmp_path)
    created = mgr.set_goal("在村子里建一个能住的家", max_turns=7, max_minutes=45)
    assert created.ok and created.focus["status"] == FOCUS_ACTIVE
    assert created.focus["max_turns"] == 7 and created.focus["max_minutes"] == 45
    mgr.add_note("先去砍树", turn=1)
    raw = json.loads((tmp_path / "focus.json").read_text(encoding="utf-8"))
    assert raw["version"] == 2 and raw["focus"]["goal"] == "在村子里建一个能住的家"
    assert raw["focus"]["objective"] == "在村子里建一个能住的家"
    assert not list(tmp_path.glob(".focus-*.tmp"))
    assert any(r["kind"] == "focus.created" for r in audit.records)

    reopened, _, _ = make(tmp_path, clock=clock)
    focus = reopened.current()
    assert focus["goal"] == "在村子里建一个能住的家"
    assert focus["status"] == FOCUS_ACTIVE
    assert focus["notes"][0]["text"] == "先去砍树"
    assert focus["max_turns"] == 7


def test_focus_defaults_and_limits_validation(tmp_path):
    cfg = AutonomyConfig(focus_enabled=True, focus_max_turns=9, focus_max_minutes=33)
    mgr, _, _ = make(tmp_path, config=cfg)
    created = mgr.set_goal("默认上限")
    assert created.ok
    assert created.focus["max_turns"] == 9 and created.focus["max_minutes"] == 33
    assert not mgr.set_goal("").ok
    mgr.stop()
    for key, value in (("max_turns", 0), ("max_turns", 101), ("max_minutes", 0), ("max_minutes", 1441)):
        bad = mgr.set_goal("越界", **{key: value})
        assert not bad.ok and key in bad.message
    assert mgr.current()["goal"] == "默认上限"
    assert mgr.current()["status"] == FOCUS_STOPPED


def test_focus_corrupt_file_is_quarantined_and_degrades(tmp_path):
    path = tmp_path / "focus.json"
    path.write_text("{broken", encoding="utf-8")
    audit = FakeAudit()
    mgr, _, _ = make(tmp_path, audit=audit)
    assert mgr.current() is None
    assert not path.exists()
    assert (tmp_path / "focus.json.corrupt").exists()
    assert any(r["kind"] == "focus.load.degraded" for r in audit.records)
    assert mgr.set_goal("重新开始").ok


def test_focus_save_failure_keeps_memory_and_audits(tmp_path):
    mgr, audit, _ = make(tmp_path)
    assert mgr.set_goal("原目标").ok
    # 让目标路径变成目录，原子替换会失败
    target = tmp_path / "focus.json"
    target.unlink()
    target.mkdir()
    assert mgr.add_note("写盘失败也保留在内存") == "写盘失败也保留在内存"
    assert mgr.current()["notes"][-1]["text"] == "写盘失败也保留在内存"
    assert any(r["kind"] == "focus.save.failed" for r in audit.records)


# ------------------------------------------------------------------ state machine
def test_focus_single_active_state_machine_and_resume_resets(tmp_path):
    clock = FakeClock()
    mgr, audit, _ = make(tmp_path, clock=clock)
    assert mgr.resume().ok is False
    assert mgr.set_goal("目标一").ok
    second = mgr.set_goal("目标二")
    assert not second.ok and "未结束" in second.message

    clock.now += 120
    assert mgr.record_turn() == 1
    mgr.record_failure("缺料")
    assert mgr.current()["failure_count"] == 1
    paused = mgr.pause("玩家暂停")
    assert paused.ok and paused.focus["status"] == FOCUS_PAUSED
    assert mgr.record_turn() == 0, "暂停后不再累计轮数"
    assert not mgr.set_goal("暂停时也不能覆盖").ok

    clock.now += 300
    resumed = mgr.resume()
    assert resumed.ok
    focus = mgr.current()
    assert focus["status"] == FOCUS_ACTIVE
    assert focus["turns"] == 0 and focus["failure_count"] == 0
    assert focus["started_at"] == clock.now and focus["reason"] == ""

    assert mgr.stop("不要了").ok
    focus = mgr.current()
    assert focus["status"] == FOCUS_STOPPED and focus["reason"] == "不要了"
    assert not mgr.resume().ok
    assert not mgr.complete("x").ok
    # 叫停后可以设新目标
    assert mgr.set_goal("目标三").ok
    assert any(r["kind"] == "focus.paused" for r in audit.records)
    assert any(r["kind"] == "focus.resumed" for r in audit.records)
    assert any(r["kind"] == "focus.stopped" for r in audit.records)


def test_focus_complete_records_summary_note_and_new_goal_allowed(tmp_path):
    mgr, audit, _ = make(tmp_path)
    mgr.set_goal("建好家")
    mgr.record_turn()
    done = mgr.complete("房子盖好了")
    assert done.ok
    focus = mgr.current()
    assert focus["status"] == FOCUS_COMPLETED
    assert focus["summary"] == "房子盖好了"
    assert focus["notes"][-1]["text"] == "房子盖好了"
    assert any(r["kind"] == "focus.completed" for r in audit.records)
    assert mgr.set_goal("下一个目标").ok


# ------------------------------------------------------------------ notes
def test_focus_notes_keep_latest_20(tmp_path):
    mgr, _, _ = make(tmp_path)
    mgr.set_goal("整理院子")
    for i in range(1, 26):
        mgr.add_note(f"第 {i} 条进展", turn=i)
    focus = mgr.current()
    assert len(focus["notes"]) == MAX_NOTES
    assert focus["notes"][0]["text"] == "第 6 条进展"
    assert focus["notes"][-1]["text"] == "第 25 条进展"
    reopened, _, _ = make(tmp_path)
    assert len(reopened.current()["notes"]) == MAX_NOTES


# ------------------------------------------------------------------ failures & limits
def test_focus_consecutive_failures_reminder_and_auto_pause(tmp_path):
    cfg = AutonomyConfig(focus_enabled=True, focus_failure_limit=3)
    mgr, audit, _ = make(tmp_path, config=cfg)
    mgr.set_goal("盖房子")
    first = mgr.record_failure("模型不可用")
    second = mgr.record_failure("决定无法解析")
    assert (first.count, first.paused, first.reminder) == (1, False, "")
    assert (second.count, second.paused) == (2, False)
    assert mgr.current()["status"] == FOCUS_ACTIVE

    third = mgr.record_failure("任务失败")
    assert third.count == 3 and third.paused is True
    assert third.reminder == failure_reminder("盖房子", 3)
    assert "盖房子" in third.reminder and "3 次" in third.reminder
    focus = mgr.current()
    assert focus["status"] == FOCUS_PAUSED
    assert "连续失败 3 次" in focus["reason"]
    assert any(r["kind"] == "focus.failure" and r["count"] == 3 for r in audit.records)
    assert any(r["kind"] == "focus.paused" and r.get("trigger") == "failure_limit" for r in audit.records)

    # 恢复后连续失败清零
    mgr.resume()
    assert mgr.current()["failure_count"] == 0


def test_focus_success_clears_failure_count(tmp_path):
    cfg = AutonomyConfig(focus_enabled=True, focus_failure_limit=3)
    mgr, _, _ = make(tmp_path, config=cfg)
    mgr.set_goal("盖房子")
    mgr.record_failure("x")
    mgr.record_failure("y")
    mgr.record_success()
    assert mgr.current()["failure_count"] == 0
    assert mgr.record_failure("z").count == 1


def test_focus_turn_and_time_limits_pause_before_next_round(tmp_path):
    clock = FakeClock()
    cfg = AutonomyConfig(focus_enabled=True, focus_max_turns=2, focus_max_minutes=10)
    mgr, audit, _ = make(tmp_path, config=cfg, clock=clock)
    mgr.set_goal("盖房子")
    assert mgr.pause_if_limit_reached() is None
    assert mgr.record_turn() == 1
    assert mgr.pause_if_limit_reached() is None
    assert mgr.record_turn() == 2
    hit = mgr.pause_if_limit_reached()
    assert hit is not None
    assert "2 轮" in hit["reason"] and hit["reminder"] == limit_reminder("盖房子", hit["reason"])
    assert mgr.current()["status"] == FOCUS_PAUSED
    assert any(r["kind"] == "focus.paused" and r.get("trigger") == "limit" for r in audit.records)

    # 恢复后轮数与时长重新计算
    mgr.resume()
    assert mgr.current()["turns"] == 0
    assert mgr.pause_if_limit_reached() is None
    clock.now += 10 * 60
    hit = mgr.pause_if_limit_reached()
    assert hit is not None and "10 分钟" in hit["reason"]
    assert mgr.current()["status"] == FOCUS_PAUSED


def test_focus_describe_shows_status_turns_notes_and_reason(tmp_path):
    mgr, _, _ = make(tmp_path)
    assert "当前没有长期目标" in mgr.describe()
    mgr.set_goal("盖房子")
    mgr.record_turn()
    mgr.add_note("砍了 3 棵树", turn=1)
    text = mgr.describe()
    assert "长期目标：盖房子" in text and "状态：进行中" in text and "轮数：1" in text
    assert "砍了 3 棵树" in text
    mgr.pause("玩家暂停")
    assert "状态：已暂停" in mgr.describe() and "暂停原因：玩家暂停" in mgr.describe()


def test_focus_old_file_migrates_to_cogito_fields(tmp_path):
    old = {
        "version": 1,
        "focus": {
            "focus_id": "f-old",
            "goal": "旧目标",
            "status": "paused",
            "reason": "玩家暂停",
            "summary": "",
            "max_turns": 5,
            "max_minutes": 30,
            "turns": 2,
            "failure_count": 1,
            "notes": [{"at": NOW, "turn": 1, "text": "旧笔记"}],
            "started_at": NOW - 60,
            "created_at": NOW - 120,
            "updated_at": NOW - 60,
        },
    }
    path = tmp_path / "focus.json"
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    audit = FakeAudit()
    mgr = FocusManager(path, config=AutonomyConfig(focus_enabled=True), clock=FakeClock(), audit=audit)
    focus = mgr.current()
    assert focus["objective"] == "旧目标" and focus["goal"] == "旧目标"
    assert focus["status"] == FOCUS_PAUSED and focus["paused"] == "玩家暂停"
    assert focus["fails"] == 1 and focus["failure_count"] == 1
    assert focus["turns"] == 2 and focus["run_turns"] == 2
    assert focus["run_since"] == NOW - 60 and focus["note"] == "旧笔记"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["version"] == 2 and saved["focus"]["objective"] == "旧目标"
    assert any(r["kind"] == "focus.migrated" for r in audit.records)


def test_focus_note_and_nudged_fields_roundtrip(tmp_path):
    mgr, _, _ = make(tmp_path)
    mgr.set_goal("盖房子")
    mgr.record_turn()
    assert mgr.add_note("上一轮笔记内容") == "上一轮笔记内容"
    assert mgr.last_note() == "上一轮笔记内容"
    mgr.mark_nudged()
    assert mgr.current()["nudged"] == 1
    reopened, _, _ = make(tmp_path)
    assert reopened.current()["note"] == "上一轮笔记内容"
    assert reopened.current()["nudged"] == 1
    reopened.clear_nudged()
    assert reopened.current()["nudged"] == 0
