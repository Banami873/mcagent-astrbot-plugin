"""LLM-facing session context note injected before each model request.

The chat model has no built-in knowledge of whether the current QQ conversation is
private or a group, who the other side is, or that the approval code is delivered
into this very private chat. It also used to read the mod's ``is_bot`` flag as
"some other fake player" instead of "my own in-game character". This module builds
a short, factual note so mono can act on what is actually true in the session.
"""

from __future__ import annotations

HEADER = "【MC Agent 运行环境（插件自动提供，每轮更新，不是用户说的话）】"

SELF_ROLE_LINE = (
    "- MC 身份：游戏工具（mc_status / mc_players_list / mc_player_get）里 "
    "is_bot=true 或在 bots 列表里的玩家，就是你自己操控的 MC 角色（mono 的化身），"
    "不是假人，也不是别的玩家；不要把那个角色名当成陌生人。"
)


EMBODIMENT_LINES = (
    "- 你在 Minecraft 里的化身由 MCC 操控：可用 mc_character_status / mc_character_inventory 看自己的"
    "坐标、血量、背包；mc_character_say 在 MC 公屏说话；mc_character_go 走到玩家或坐标；"
    "mc_character_follow 跟随玩家；mc_character_stop 叫停；mc_character_respawn 在死亡后复活。",
    "- 角色死亡后不会自动复活（状态里血量为 0 并标注已死亡）：先调用 mc_character_respawn 在重生点复活，"
    "复活前 go/follow 会被拒绝；不要说自己已经复活，除非工具返回成功。",
    "- 角色移动（go/follow）是后台任务：工具立刻返回任务号，到达/失败/超时会另发 [MC Agent] 角色任务 通知；"
    "一次只能做一个角色任务，已有任务未结束时再发新任务会被拒绝。",
    "- 叫停限制：MCC 桥接目前不支持取消已经在进行的寻路，叫停只保证不再发起新动作，角色可能把当前这段路走完；"
    "向玩家说明时不要声称已经立刻停住。",
)


def build_llm_context(
    *,
    is_private: bool,
    group_id: str = "",
    adapter_id: str = "",
    sender_name: str = "",
    actor_name: str = "",
    actor_role: str = "",
    owner_name: str = "",
    approval_enabled: bool = True,
    embodiment_enabled: bool = False,
) -> str:
    who = (actor_name or sender_name or "").strip() or "对方"
    owner = (owner_name or "").strip()
    is_owner_here = bool(
        owner and is_private and (actor_name == owner or sender_name == owner)
    )

    lines = [HEADER]
    if is_private:
        lines.append(
            f"- 当前 QQ 会话：私聊，只有你和 {who} 两个人（对方说的话不会出现在群里，也没有第三个人在场）。"
        )
    else:
        lines.append(
            f"- 当前 QQ 会话：群聊（群号 {group_id or '未知'}），你的回复会发给群里所有人。"
        )

    if owner:
        approver = "，也是唯一能批准受控命令审批的人" if approval_enabled else ""
        if is_owner_here:
            lines.append(f"- 对方 {who} 就是服主 {owner}{approver}。")
        else:
            lines.append(f"- 服主是 {owner}{approver}；当前和你说话的是 {who}。")

    if approval_enabled and owner:
        if is_owner_here:
            lines.append(
                "- 审批与聊天共用本 QQ 账号：需要服主审批的命令会把验证码以【MC Agent 审批】"
                "系统消息直接发在这个私聊对话里。需要审批时直接请对方在本对话回复那 8 位验证码即可，"
                "不要说“已发到管理员QQ私聊”“去别的私聊查收”或“等管理员确认”，因为对方就是审批人本人、"
                "就在这个对话里。"
            )
        else:
            lines.append(
                f"- 审批验证码只会私聊发给服主 {owner}，不会发到当前这个会话里，你也看不到验证码；"
                f"需要审批时只需告诉对方命令已提交、要等服主 {owner} 确认。"
            )

    lines.append(SELF_ROLE_LINE)
    if embodiment_enabled:
        lines.extend(EMBODIMENT_LINES)
    return "\n".join(lines)
