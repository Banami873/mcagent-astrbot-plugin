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
        lines.append(
            "- 角色控制已启用（mc_character_* 工具）：这是你自己的 MC 角色（mono 的化身），"
            "动作由程序执行和核对，你只负责决定做什么并如实转述结果。"
            "mc_character_status 看是否在线/坐标/生命/饥饿/是否在移动；"
            "mc_character_say 用角色身份在游戏公屏发言；"
            "mc_character_go 走到坐标附近（自动寻路绕障，不挖不放不传送，可设 sneak 潜行）；mc_character_turn 原地转向看向某点；mc_character_swim 游过水面到坐标附近（脚本闭环控制，不挖不放）；"
            "mc_character_inventory 看背包与装备；mc_character_sort_inventory 整理背包合并散叠；mc_character_equip 切换主手/穿戴护甲；"
            "mc_character_toss 按明确要求丢弃指定数量物品；mc_character_eat 吃随身食物；"
            "mc_character_interact 操作已授权白名单内的门/按钮/拉杆，未授权会被拒绝；mc_character_shield 举盾格挡（按住再放下，由程序计时）；"
            "mc_character_commission_to_place 去已登记的公开地点（绕障、开授权门、到达后停留，完成后在游戏和 QQ 各报一次，不要重复调用）；mc_character_follow 跟随指定在线玩家；mc_character_flee 有危险时立即远离；"
            "mc_character_stop 立即叫停当前移动/跟随。"
            "一次只能一个改变世界的任务；会等待的任务超时后不要重发（结果未知时也一样），"
            "先用 mc_character_status 核对；做不到或缺少条件时如实说明。"
        )
    return "\n".join(lines)
