"""Routing tests: an adapter may host both mono chat (LLM) and approval replies.

Only real ops traffic is consumed; ordinary chat must keep flowing to the LLM.
"""

from mcagent.config import AdaptersConfig
from mcagent.ingress import (
    TrafficRouter,
    has_bridge_trigger,
    is_admin_command,
    ops_group_route,
    ops_private_route,
)

CODE_LEN = 8
VALID_CODE = "ABCD2345"


def test_router_allows_ops_adapter_to_be_llm_too():
    router = TrafficRouter(AdaptersConfig(llm=["default", "default_1905738266"], ops=["default_1905738266"]))
    assert router.classify("default_1905738266") == "ops"
    assert router.is_llm("default_1905738266") is True
    assert router.is_ops("default_1905738266") is True
    assert router.classify("unknown") == "drop"
    assert router.is_llm("unknown") is False


def test_private_chat_ordinary_messages_go_to_llm():
    # 服主在审批 QQ 上正常和 mono 聊天：不消费
    for text in ["你现在可以用mcagent插件吗", "help", "好的", "1234567", "这是一段很长的聊天内容 ABCDEFGH"]:
        assert ops_private_route(text, is_admin=True, code_length=CODE_LEN) == "pass", text
    # 非管理员一律不消费（也不碰审批）
    assert ops_private_route(VALID_CODE, is_admin=False, code_length=CODE_LEN) == "pass"
    assert ops_private_route("/mcagent status", is_admin=False, code_length=CODE_LEN) == "pass"


def test_private_chat_admin_command_and_approval_code_consumed():
    assert ops_private_route("/mcagent status", is_admin=True, code_length=CODE_LEN) == "admin_command"
    assert ops_private_route("/mcagent", is_admin=True, code_length=CODE_LEN) == "admin_command"
    assert ops_private_route(VALID_CODE, is_admin=True, code_length=CODE_LEN) == "approval"
    assert ops_private_route("ABCD-2345", is_admin=True, code_length=CODE_LEN) == "approval"
    assert ops_private_route("abcd 2345", is_admin=True, code_length=CODE_LEN) == "approval"
    # 含非验证码字符（如中文或字母表外的 U）不算验证码
    assert ops_private_route("你好AB2345", is_admin=True, code_length=CODE_LEN) == "pass"
    assert ops_private_route("ABCDEFGU", is_admin=True, code_length=CODE_LEN) == "pass"


def test_group_route_only_explicit_traffic_consumed():
    # 普通群聊交给 mono
    assert ops_group_route("今天天气怎么样", is_admin=True) == "pass"
    assert ops_group_route("今天天气怎么样", is_admin=False) == "pass"
    assert ops_group_route("#mc", is_admin=False) == "pass"
    assert ops_group_route("#mc你好", is_admin=False) == "pass"
    # 显式桥接触发
    assert ops_group_route("#mc 你好", is_admin=False) == "bridge"
    assert ops_group_route("#mc   你好", is_admin=True) == "bridge"
    # 绑定命令
    assert ops_group_route("/mc bind Steve", is_admin=False) == "bind"
    assert ops_group_route("/mc bind", is_admin=False) == "bind"
    # 管理员命令仅管理员消费
    assert ops_group_route("/mcagent status", is_admin=True) == "admin_command"
    assert ops_group_route("/mcagent status", is_admin=False) == "pass"


def test_helpers():
    assert is_admin_command("/mcagent status") is True
    assert is_admin_command("mcagent") is True
    assert is_admin_command("/mcagentX") is False
    assert has_bridge_trigger("#mc 正文", "#mc") is True
    assert has_bridge_trigger("#mc ", "#mc") is False
    assert has_bridge_trigger("正文", "#mc") is False
