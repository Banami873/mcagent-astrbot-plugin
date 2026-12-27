from mcagent.context import build_llm_context, build_wake_note


def test_private_chat_with_owner_says_code_arrives_here():
    note = build_llm_context(
        is_private=True,
        adapter_id="default_1905738266",
        sender_name="Banami873",
        actor_name="Banami873",
        actor_role="admin",
        owner_name="Banami873",
        approval_enabled=True,
    )
    assert "私聊，只有你和 Banami873 两个人" in note
    assert "对方 Banami873 就是服主 Banami873" in note
    assert "直接发在这个私聊对话里" in note
    assert "对方就是审批人本人" in note
    assert "is_bot=true" in note and "不是假人" in note


def test_group_chat_says_code_goes_elsewhere():
    note = build_llm_context(
        is_private=False,
        group_id="123456",
        sender_name="Alice",
        actor_name="Alice",
        actor_role="member",
        owner_name="Banami873",
        approval_enabled=True,
    )
    assert "群聊（群号 123456）" in note
    assert "审批验证码只会私聊发给服主 Banami873" in note
    assert "不会发到当前这个会话里" in note
    assert "直接发在这个私聊对话里" not in note


def test_private_chat_with_non_owner_does_not_claim_owner_is_here():
    note = build_llm_context(
        is_private=True,
        sender_name="Alice",
        actor_name="Alice",
        actor_role="member",
        owner_name="Banami873",
        approval_enabled=True,
    )
    assert "私聊，只有你和 Alice 两个人" in note
    assert "对方 Alice 就是服主" not in note
    assert "要等服主 Banami873 确认" in note


def test_approval_disabled_omits_approval_lines():
    note = build_llm_context(
        is_private=True,
        sender_name="Banami873",
        actor_name="Banami873",
        actor_role="admin",
        owner_name="Banami873",
        approval_enabled=False,
    )
    assert "审批" not in note
    assert "is_bot=true" in note


def test_embodiment_note_only_when_enabled():
    off = build_llm_context(is_private=True, sender_name="Alice", actor_name="Alice", actor_role="member")
    assert "角色控制已启用" not in off
    assert "mc_character" not in off
    on = build_llm_context(
        is_private=True, sender_name="Alice", actor_name="Alice", actor_role="member",
        embodiment_enabled=True,
    )
    assert "角色控制已启用" in on
    assert "以本轮提供的角色工具说明为准" in on
    assert "动作由程序执行和核对" in on
    assert "超时后不要重发" in on
    assert "未授权或缺少条件会被拒绝" in on
    assert "主动下线" in on and "叫醒上线" in on
    assert "mc_actions" in on and "mc_do" in on and "mc_observe" in on and "mc_task" in on
    assert "不填逐块坐标" not in on
    assert "不要填逐块方块清单" in on
    assert "按上下文里调用方玩家或角色自身的位置用坐标指定区域/地点" in on
    assert "不要让用户点任务名或区域 ID" in on
    # Stage 2: the context note no longer enumerates tool names or repeats their schemas;
    # actions live in the tool description itself.
    for stale in (
        "mc_character_go",
        "mc_character_status",
        "mc_character_say",
        "mc_character_commission_to_place",
        "mc_character_offline",
        "mc_players_list",
        "mc_player_get",
        "mc_character_",
    ):
        assert stale not in on


def test_wake_note_reports_success_already_online_and_failure():
    ok = build_wake_note({"ok": True, "already_online": False, "state": "connected"})
    assert "重新上线" in ok and "不要说" in ok
    already = build_wake_note({"ok": True, "already_online": True, "state": "connected"})
    assert "已经在线" in already
    failed = build_wake_note({"ok": False, "already_online": False, "message": "后端不可达"})
    assert "未成功" in failed and "后端不可达" in failed
    assert "不要谎称" in failed
    assert build_wake_note(None) == ""
    assert build_wake_note({}) == ""


def test_mc_chat_context_includes_caller_position_and_unified_snapshot():
    snapshot = "【统一接地快照（插件自动提供，每轮更新，不是用户说的话）】\n【角色自身】\n- 位置：(1.0, 65.0, 2.0)"
    note = build_llm_context(
        is_private=False,
        adapter_id="mcagent_mc",
        sender_name="Alice",
        actor_name="Alice",
        actor_role="member",
        owner_name="Owner",
        mc_chat=True,
        mc_server="测试服",
        embodiment_enabled=True,
        caller_position="(10.00, 64.00, 20.00)",
        snapshot=snapshot,
    )
    assert "Alice 在游戏中的位置：(10.00, 64.00, 20.00)" in note
    assert "【统一接地快照" in note
    assert "你的角色当前在游戏中的位置" not in note


def test_qq_context_includes_bound_player_position():
    note = build_llm_context(
        is_private=True,
        sender_name="Alice",
        actor_name="Alice",
        actor_role="member",
        owner_name="Owner",
        caller_mc_name="AliceMC",
        caller_position="(3.00, 64.00, 4.00)",
    )
    assert "对方绑定的 MC 玩家 AliceMC 在游戏中的位置：(3.00, 64.00, 4.00)" in note
    assert "你的角色当前在游戏中的位置" not in note
    assert "【统一接地快照" not in note
