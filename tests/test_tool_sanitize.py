"""工具返回清洗：对外失败文案、L2 回执字段过滤与配置驱动词表。"""

import asyncio
from types import SimpleNamespace

import pytest

from mcagent.config import ConfigError, load_config
from mcagent.player_client import PlayerClientError
from mcagent.sanitize import translate_reason
from mcagent.skills import CharacterSkills
from mcagent.state import StateStore
from mcagent.tasks import TaskManager
from tests.conftest import make_raw
from test_skills import (
    FakeAudit,
    FakeClient,
    TASK_PLACES,
    TASK_REGIONS,
    run,
)
from test_tools import FakeSkills, _plugin
from test_wake_flow import FakeEvent


def _config(**sanitize):
    raw = make_raw(
        sanitize=sanitize,
        player_client={"regions": TASK_REGIONS, "places": TASK_PLACES},
    )
    return load_config(raw, env={})


def _skills(tmp_path, **sanitize):
    st = StateStore(tmp_path / "mono.sqlite3")
    mgr = TaskManager(st, clock=lambda: 1000.0)
    client = FakeClient()
    audit = FakeAudit()
    cfg = _config(**sanitize)
    skills = CharacterSkills(client, mgr, config=cfg, audit=audit)
    return SimpleNamespace(st=st, mgr=mgr, client=client, audit=audit, cfg=cfg, skills=skills)


def test_exception_text_replaced_by_configured_category_text(tmp_path):
    env = _skills(
        tmp_path,
        reason_labels='{"no_path":"前面过不去"}',
        failure_categories=(
            '{"rejected":{"label":"被拒绝","text":"这一步没被接受。"},'
            '"unavailable":{"label":"联系不上身体","text":"现在连不上角色。"},'
            '"unknown":{"label":"出了点问题","text":"这次没做成。"}}'
        ),
        generic_reason_text="这次没做成",
    )

    env.client.chat_exc = PlayerClientError("SECRET_ERR_CHAT")
    out = run(env.skills.say("hi"))
    assert "SECRET_ERR_CHAT" not in out
    assert "被拒绝" in out and "这一步没被接受" in out

    env.client.l2_run_exc = PlayerClientError("SECRET_ERR_OBSERVE")
    out = run(env.skills.observe())
    assert "SECRET_ERR_OBSERVE" not in out
    assert "被拒绝" in out

    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "SECRET_ERR_OBSERVE" not in out
    assert "被拒绝" in out

    # 配置词表命中的失败原因走配置文案
    env.client.l2_run_exc = None
    env.client.l2_run_result = {
        "ok": False, "action": "dig_block", "status": "failed", "summary": "dig_block 失败",
        "reason": "no_path", "at": 1, "data": {},
    }
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "没做成：前面过不去" in out

    # 未命中的原因不回退原值，走通用对外句；内部 detail/extra 只进审计
    env.client.l2_run_result = {
        "ok": False, "action": "dig_block", "status": "failed", "summary": "dig_block 失败",
        "reason": "totally_internal_code_42", "at": 1,
        "data": {
            "detail": "raw detail secret",
            "required": "pickaxe",
            "extra": {"request_id": "req-1"},
        },
    }
    out = run(env.skills.run_do("dig_block", {"x": 0, "y": 64, "z": 0}))
    assert "totally_internal_code_42" not in out
    assert "raw detail secret" not in out
    assert "内部提示" not in out
    assert "这次没做成" in out and "需要镐子" in out
    failed = [r for r in env.audit.records if r.get("kind") == "character.l2.failed"][-1]
    assert failed["detail"] == "raw detail secret"
    assert failed["reason"] == "totally_internal_code_42"

    # 内部提示语不再拼进模型可见返回
    out = run(env.skills.run_do("dig_block", ["bad"]))
    assert "参数格式不对" in out and "内部提示" not in out


def test_l2_open_keeps_window_id_and_drops_engineering_fields(tmp_path):
    env = _skills(tmp_path)
    env.client.l2_run_result = {
        "ok": True, "action": "open", "status": "succeeded",
        "summary": "已打开 chest（窗口编号 3），窗口 0 种物品",
        "reason": None, "at": 1,
        "data": {
            "target": {"x": 1, "y": 64, "z": 2, "block": "chest"},
            "window_id": "3",
            "request_id": "req-secret",
            "run_id": "run-secret",
            "window": {"items": [], "slots": 27},
            "nested": {"task_id": "task-secret", "note": "keep-me"},
        },
    }
    out = run(env.skills.run_do("open", {"x": 1, "y": 64, "z": 2}))
    assert "已打开 chest" in out
    assert '"window_id":"3"' in out
    assert "req-secret" not in out and "run-secret" not in out
    assert "task_id" not in out and "task-secret" not in out
    assert "keep-me" in out


def test_task_status_unknown_reason_uses_generic_text_not_raw(tmp_path):
    env = _skills(tmp_path, generic_reason_text="这次没做成")
    assert env.mgr.submit(task_id="t-x", source="user", requester="u", goal="g").ok
    assert env.mgr.start("t-x", skill_version="character.task@1").ok
    env.mgr.fail("t-x", "内部中文原因：隐藏细节")
    out = run(env.skills.task_status("t-x"))
    assert "隐藏细节" not in out and "内部中文原因" not in out
    assert "原因：这次没做成" in out


def test_sanitize_config_validation_and_driven_texts():
    cfg = load_config(
        make_raw(
            sanitize={
                "reason_labels": '{"no_path":"前面过不去"}',
                "failure_categories": '{"rejected":{"label":"没接住","text":"回头再试。"}}',
                "generic_reason_text": "这次没做成",
                "drop_data_fields": '["request_id","trace_id"]',
            }
        ),
        env={},
    )
    assert translate_reason("no_path", cfg) == "前面过不去"
    assert translate_reason("still_missing", cfg, strict=True) == "这次没做成"
    assert translate_reason("内部中文", cfg, strict=True) == "这次没做成"
    # 未覆盖的内置词表仍然可用
    assert translate_reason("protected_block", cfg) == "目标方块受保护"
    assert cfg.sanitize.failure_categories["rejected"] == {"label": "没接住", "text": "回头再试。"}
    assert cfg.sanitize.drop_data_fields == ["request_id", "trace_id"]

    with pytest.raises(ConfigError, match="window_id"):
        load_config(make_raw(sanitize={"drop_data_fields": '["request_id","window_id"]'}), env={})
    with pytest.raises(ConfigError, match="failure_categories"):
        load_config(make_raw(sanitize={"failure_categories": '{"rejected":{"label":""}}'}), env={})


def test_main_tool_failure_hides_exception_and_uses_configured_text():
    class BoomSkills(FakeSkills):
        async def observe(self, radius=6, block=None):
            raise RuntimeError("SECRET_INTERNAL_STACK")

    plugin = _plugin(skills=BoomSkills())
    plugin.cfg.sanitize = _config(
        failure_categories='{"unknown":{"label":"卡壳了","text":"待会儿再试。"}}'
    ).sanitize
    out = asyncio.run(plugin.mc_observe(FakeEvent()))
    assert "SECRET_INTERNAL_STACK" not in out
    assert "卡壳了" in out and "待会儿再试" in out
