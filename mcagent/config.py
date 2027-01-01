"""Configuration loading, defaults and safety validation.

All connection parameters, constants and toggles live here (G11).
Security guardrails (cross-machine, D2-v0.3):
  * binding a non-loopback address requires a token and TLS, unless
    ``security.unsafe_allow_plaintext_remote`` is explicitly enabled;
  * non-loopback tokens must be at least 32 characters.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from .outbound import OutboundConfig

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TOKEN_ENV_DEFAULT = "MCAGENT_TOKEN"
MC_PLATFORM_ID = "mcagent_mc"


class ConfigError(ValueError):
    """Raised when the configuration is missing or unsafe."""


# 模型可见失败文案默认词表（可由 sanitize.reason_labels 覆盖；代码里不散落硬编码文案）。
DEFAULT_REASON_LABELS = {
    "missing_materials": "缺少材料",
    "option_not_applicable": "当前方案不适用",
    "invalid_option": "方案无效",
    "region_not_authorized": "区域未授权",
    "place_not_authorized": "地点未授权",
    "region_too_small": "区域太小",
    "region_too_large": "区域太大",
    "out_of_scope": "目标超出授权范围",
    "terrain_uneven": "地面不平",
    "unsafe_geometry": "结构不安全",
    "blueprint_invalid": "图纸无效",
    "blueprint_too_large": "图纸过大",
    "blueprint_conflict": "图纸冲突",
    "site_not_clear": "场地未清空",
    "world_changed": "已建部分发生变化",
    "invalid_support": "缺少放置依托",
    "placement_failed": "放置未完成",
    "plan_not_found": "找不到勘测计划",
    "plan_invalid": "勘测计划无效",
    "plan_mismatch": "勘测条件已变化",
    "world_not_observed": "世界状态未观察到",
    "not_at_target": "没有到达目标位置",
    "station_required": "需要工作台",
    "station_not_found": "找不到工作台",
    "no_suitable_position": "找不到合适位置",
    "inventory_full": "背包已满",
    "item_not_found": "缺少物品",
    "wrong_item": "物品不对",
    "no_tool": "缺少工具",
    "no_path": "没有可行路径",
    "move_timeout": "移动超时",
    "move_failed": "移动失败",
    "timeout": "执行超时",
    "stuck": "卡住了",
    "stopped": "被中断",
    "died": "角色死亡",
    "dead": "角色死亡",
    "disconnected": "角色断线",
    "preempted": "被抢占",
    "blocked": "条件不满足",
    "failed": "执行失败",
    "unknown": "未知原因",
    "unknown_error": "未知错误",
    "verification_failed": "结果核对未通过",
    "collect_unconfirmed": "拾取未确认",
    "no_targets": "没有可操作目标",
    "target_not_found": "找不到目标",
    "out_of_range": "目标超出范围",
    "protected_block": "目标方块受保护",
    "invalid_state": "当前状态不允许",
    "no_logs": "缺少原木",
    "not_enough_logs": "原木不足",
    "no_supplement": "缺少补充材料",
    "no_support_for_fill": "缺少支撑",
    "no_work_pose": "找不到工作位置",
    "water_above_plane": "水面上方无法施工",
    "water_inflow": "有水流入",
    "sponge_not_collected": "湿海绵未收集",
    "unload_insufficient": "卸载点容量不足",
    "no_authorized_unload": "没有可用卸载点",
    "player_not_found": "找不到玩家",
    "interrupted": "被中断",
    "invalid_params": "参数无效",
    "busy": "角色正忙",
    "block_not_allowed": "这种方块不允许操作",
    "capability_unavailable": "该能力当前不可用",
    "food_full": "现在不饿",
    "no_held_item": "主手没有拿物品",
    "no_open_window": "没有打开的容器窗口",
    "not_connected": "角色未连接",
    "not_food": "这不是食物",
    "not_found": "找不到目标",
    "not_interactable": "这个方块不能交互",
    "target_occupied": "目标位置被占用",
    "unsupported_target": "不支持这种目标",
    "unavailable": "联系不上身体",
    "backend_rejected": "这一步没被接受",
    "not_accepted": "这件事没被接受",
}

DEFAULT_GENERIC_REASON_TEXT = "执行失败"

# 异常类失败的对外分类与文案：模型只看到类别与一句对外话，异常原文只进日志/审计。
DEFAULT_FAILURE_CATEGORIES = {
    "timeout": {"label": "超时", "text": "等太久了，还没结果，先核对一下再决定。"},
    "unavailable": {"label": "联系不上身体", "text": "现在连不上角色，稍后再试。"},
    "rejected": {"label": "被拒绝", "text": "这一步没被接受。"},
    "unknown": {"label": "出了点问题", "text": "这次没做成，稍后再试。"},
}

# L2 回执 data 里不展示给模型的工程字段（window_id 等操作令牌必须保留，校验会拦截误配）。
DEFAULT_DROP_DATA_FIELDS = [
    "request_id",
    "run_id",
    "task_id",
    "trace_id",
    "job_id",
    "session_id",
    "event_id",
    "requestId",
    "runId",
    "taskId",
    "traceId",
    "jobId",
    "seq",
    "nonce",
    "checksum",
    "hash",
]


@dataclass
class TlsConfig:
    enabled: bool = False
    cert_file: str = ""      # server 模式：证书链 PEM
    key_file: str = ""       # server 模式：私钥 PEM
    ca_cert_path: str = ""   # client 模式：自定义 CA PEM（自签证书时用）


@dataclass
class LinkConfig:
    # client：插件主动连模组（默认，适合面板服）；server：模组连插件（旧拓扑）
    mode: str = "client"
    host: str = "127.0.0.1"
    port: int = 18765
    path: str = "/mcagent"
    token: str = ""
    token_env: str = TOKEN_ENV_DEFAULT
    heartbeat_seconds: int = 10
    request_timeout_seconds: int = 10
    connect_timeout_seconds: int = 10
    reconnect_max_seconds: int = 30
    max_frame_bytes: int = 262144


@dataclass
class SecurityConfig:
    allowed_ips: list[str] = field(default_factory=list)
    max_connections: int = 8
    auth_fail_limit: int = 5
    auth_fail_cooldown_seconds: int = 60
    unsafe_allow_plaintext_remote: bool = False


@dataclass
class AdaptersConfig:
    llm: list[str] = field(default_factory=list)
    ops: list[str] = field(default_factory=list)
    unknown_adapter: str = "drop"


@dataclass
class ApprovalConfig:
    ttl_seconds: int = 60
    code_length: int = 8
    max_attempts: int = 3
    one_pending_per_admin: bool = True
    ai_unavailable_action: str = "need_approval"  # or "deny"


@dataclass
class SmallAIConfig:
    provider_id: str = ""
    model: str = ""
    timeout_seconds: int = 5


@dataclass
class LimitsConfig:
    chat_max_length: int = 256
    qq_to_mc_rate: float = 1.0  # messages per second
    mc_to_qq_rate: float = 3.0
    event_queue_max: int = 1000
    max_inflight_requests: int = 8


@dataclass
class PlayerClientConfig:
    """Local player-character backend for mono's in-game body (L1 / U06, ADR 0001)."""

    backend: str = "mcagent-body"  # mcagent-body（mineflayer sidecar，主）| mcc（冻结降级通道）
    base_url: str = ""  # 本机执行后端，例如 http://127.0.0.1:8765；只允许回环 http
    timeout_seconds: float = 5.0
    nav_timeout_seconds: float = 65.0  # 单次 /nav 等待上限（桥接会等到到达或失败）
    max_move_distance: float = 256.0  # 单次指令允许的最大直线距离（格）
    follow_interval_seconds: float = 2.0
    follow_distance: float = 3.0  # 距目标不超过该距离视为“跟上了”
    follow_timeout_seconds: float = 120.0
    # G07：允许方块交互（门/按钮/拉杆）的坐标白名单，元素形如 "x,y,z"（整数方块坐标）。
    # 留空 = 全部拒绝（fail-closed）：未授权拉杆不因邻近而误触。
    interact_targets: tuple[str, ...] = ()
    # G12：已登记的公开地点（name/x/y/z/range/stay_seconds/open_doors）。
    places: list[dict[str, Any]] = field(default_factory=list)
    # 任务框架授权区域（name/min/max）；只向任务下发明确登记且被申请的语义区域。
    regions: list[dict[str, Any]] = field(default_factory=list)
    # 区域列表模式：True=白名单（坐标必须落在已登记区域内）；False=黑名单（已登记区域是禁区）。
    regions_whitelist: bool = True


@dataclass
class FeaturesConfig:
    bridge: bool = True
    tools: bool = True
    approval: bool = True
    knowledge: bool = False
    embodiment: bool = False
    privacy: bool = False
    conversation: bool = False


@dataclass
class BridgeConfig:
    mc_to_qq_prefix: str = "[MC]"
    qq_to_mc_prefix: str = "[QQ]"
    qq_trigger_prefix: str = "#mc"
    qq_offline_prefix: str = "[QQ·离线]"
    ops_group_id: str = ""
    mapping: list[dict[str, str]] = field(default_factory=list)


@dataclass
class AdminConfig:
    name: str = ""
    mc_name: str = ""
    identities: list[dict[str, str]] = field(default_factory=list)


@dataclass
class BudgetConfig:
    daily_autonomous_tokens: int = 500000
    timezone: str = "Asia/Shanghai"


@dataclass
class AuditConfig:
    enabled: bool = True
    dir: str = ""
    retention_days: int = 30


@dataclass
class MCChatConfig:
    bot_names: list[str] = field(default_factory=list)
    allowed_players: list[str] = field(default_factory=list)
    conversation_window_seconds: int = 90


@dataclass
class MemoryGuardConfig:
    """写入人格记忆前的准入配置（测试服、测试账号、工程词）。"""

    isolated_server_ids: list[str] = field(default_factory=list)
    test_accounts: list[str] = field(default_factory=list)
    blocked_words: list[str] = field(default_factory=list)


@dataclass
class AutonomyConfig:
    enabled: bool = False
    require_players: bool = True
    idle_minutes: int = 10
    allowed_tasks: list[str] = field(default_factory=list)
    speak_mc: bool = True
    speak_qq: bool = False
    focus_enabled: bool = False
    focus_max_turns: int = 20
    focus_max_minutes: int = 120
    focus_failure_limit: int = 3


@dataclass
class SanitizeConfig:
    """模型可见工具返回的对外文案与字段过滤配置（词表放配置，代码里不留常量）。"""

    reason_labels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_REASON_LABELS))
    failure_categories: dict[str, dict[str, str]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_FAILURE_CATEGORIES.items()}
    )
    generic_reason_text: str = DEFAULT_GENERIC_REASON_TEXT
    drop_data_fields: list[str] = field(default_factory=lambda: list(DEFAULT_DROP_DATA_FIELDS))


@dataclass
class Config:
    link: LinkConfig = field(default_factory=LinkConfig)
    tls: TlsConfig = field(default_factory=TlsConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    adapters: AdaptersConfig = field(default_factory=AdaptersConfig)
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)
    small_ai: SmallAIConfig = field(default_factory=SmallAIConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    features: FeaturesConfig = field(default_factory=FeaturesConfig)
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    admins: list[AdminConfig] = field(default_factory=list)
    # 唯一审批人（服主）：填入 admins 中服主条目的 name；配置后所有 T2 审批只归该服主。
    owner_name: str = ""
    audit: AuditConfig = field(default_factory=AuditConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    mc_chat: MCChatConfig = field(default_factory=MCChatConfig)
    memory_guard: MemoryGuardConfig = field(default_factory=MemoryGuardConfig)
    autonomy: AutonomyConfig = field(default_factory=AutonomyConfig)
    player_client: PlayerClientConfig = field(default_factory=PlayerClientConfig)
    sanitize: SanitizeConfig = field(default_factory=SanitizeConfig)
    outbound: OutboundConfig = field(default_factory=OutboundConfig)
    command_table_path: str = ""
    data_dir: str = ""

    def is_loopback(self) -> bool:
        return self.link.host in LOOPBACK_HOSTS


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_int(value: Any, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是整数") from exc


def _as_mc_chat_window(value: Any) -> int:
    seconds = _as_int(value, 90, "mc_chat.conversation_window_seconds")
    if seconds < 0 or seconds > 3600:
        raise ConfigError("mc_chat.conversation_window_seconds 必须在 0–3600 之间")
    return seconds


def _as_float(value: Any, default: float, name: str) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是数字") from exc


def _as_str_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ConfigError(f"{name} 不是合法的 JSON 数组") from exc
        else:
            return [part.strip() for part in re.split(r"[,\n]+", text) if part.strip()]
    if not isinstance(value, list):
        raise ConfigError(f"{name} 必须是字符串列表")
    return [str(item).strip() for item in value if str(item).strip()]


def _as_autonomy_tasks(value: Any) -> list[str]:
    if isinstance(value, list) and any(not isinstance(item, str) for item in value):
        raise ConfigError("autonomy.allowed_tasks 必须是字符串列表")
    return _as_str_list(value, "autonomy.allowed_tasks")


def _as_json_list(value: Any, name: str) -> list[dict]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{name} 不是合法的 JSON") from exc
    if not isinstance(value, list):
        raise ConfigError(f"{name} 必须是 JSON 数组")
    result: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            raise ConfigError(f"{name} 的每一项必须是对象")
        result.append({str(k): str(v) for k, v in item.items()})
    return result


def _as_str_map(value: Any, name: str, defaults: Mapping[str, str]) -> dict[str, str]:
    """解析覆盖式词表：JSON 对象字符串或 dict，覆盖默认词表里同名键。"""

    merged = {str(k).lower(): str(v) for k, v in defaults.items()}
    if value is None or value == "":
        return merged
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{name} 不是合法的 JSON 对象") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{name} 必须是对象")
    for key, label in value.items():
        key_text = str(key or "").strip().lower()
        if not key_text or not isinstance(label, str) or not label.strip():
            raise ConfigError(f"{name} 的每一项都必须是非空键值对")
        merged[key_text] = label.strip()
    return merged


def _as_failure_categories(value: Any, name: str) -> dict[str, dict[str, str]]:
    merged = {str(k).lower(): dict(v) for k, v in DEFAULT_FAILURE_CATEGORIES.items()}
    if value is None or value == "":
        return merged
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{name} 不是合法的 JSON 对象") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{name} 必须是对象")
    for key, entry in value.items():
        key_text = str(key or "").strip().lower()
        if not key_text or not isinstance(entry, dict):
            raise ConfigError(f"{name} 的每一项必须是包含 label 与 text 的对象")
        label = entry.get("label")
        text = entry.get("text")
        if not isinstance(label, str) or not label.strip() or not isinstance(text, str) or not text.strip():
            raise ConfigError(f"{name}.{key_text} 的 label 与 text 都必须是非空字符串")
        merged[key_text] = {"label": label.strip(), "text": text.strip()}
    return merged


def load_config(raw: Mapping[str, Any] | None, env: Mapping[str, str] | None = None) -> Config:
    """Build a validated Config from AstrBot's plugin config dict."""

    raw = dict(raw or {})
    env = os.environ if env is None else env

    link_raw = dict(raw.get("link") or {})
    tls_raw = dict(link_raw.get("tls") or raw.get("tls") or {})
    security_raw = dict(raw.get("security") or {})
    adapters_raw = dict(raw.get("adapters") or {})
    approval_raw = dict(raw.get("approval") or {})
    small_ai_raw = dict(raw.get("small_ai") or raw.get("policy", {}).get("small_ai") or {})
    limits_raw = dict(raw.get("limits") or {})
    features_raw = dict(raw.get("features") or {})
    bridge_raw = dict(raw.get("bridge") or {})
    audit_raw = dict(raw.get("audit") or {})
    budget_raw = dict(raw.get("budget") or {})
    mc_chat_raw = dict(raw.get("mc_chat") or {})
    memory_guard_raw = dict(raw.get("memory_guard") or {})
    autonomy_raw = dict(raw.get("autonomy") or {})
    player_raw = dict(raw.get("player_client") or {})
    sanitize_raw = dict(raw.get("sanitize") or {})
    outbound_raw = dict(raw.get("outbound") or {})

    token_env = str(link_raw.get("token_env") or TOKEN_ENV_DEFAULT).strip() or TOKEN_ENV_DEFAULT
    token = str(link_raw.get("token") or "").strip() or str(env.get(token_env, "") or "").strip()

    cfg = Config(
        link=LinkConfig(
            mode=str(link_raw.get("mode") or "client").strip().lower(),
            host=str(link_raw.get("host") or "127.0.0.1").strip(),
            port=_as_int(link_raw.get("port"), 18765, "link.port"),
            path=str(link_raw.get("path") or "/mcagent").strip(),
            token=token,
            token_env=token_env,
            heartbeat_seconds=_as_int(link_raw.get("heartbeat_seconds"), 10, "link.heartbeat_seconds"),
            request_timeout_seconds=_as_int(link_raw.get("request_timeout_seconds"), 10, "link.request_timeout_seconds"),
            connect_timeout_seconds=_as_int(
                link_raw.get("connect_timeout_seconds"), 10, "link.connect_timeout_seconds"
            ),
            reconnect_max_seconds=_as_int(
                link_raw.get("reconnect_max_seconds"), 30, "link.reconnect_max_seconds"
            ),
            max_frame_bytes=_as_int(link_raw.get("max_frame_bytes"), 262144, "link.max_frame_bytes"),
        ),
        tls=TlsConfig(
            enabled=_as_bool(tls_raw.get("enabled"), False),
            cert_file=str(tls_raw.get("cert_file") or "").strip(),
            key_file=str(tls_raw.get("key_file") or "").strip(),
            ca_cert_path=str(tls_raw.get("ca_cert_path") or "").strip(),
        ),
        security=SecurityConfig(
            allowed_ips=_as_str_list(security_raw.get("allowed_ips"), "security.allowed_ips"),
            max_connections=_as_int(security_raw.get("max_connections"), 8, "security.max_connections"),
            auth_fail_limit=_as_int(security_raw.get("auth_fail_limit"), 5, "security.auth_fail_limit"),
            auth_fail_cooldown_seconds=_as_int(
                security_raw.get("auth_fail_cooldown_seconds"), 60, "security.auth_fail_cooldown_seconds"
            ),
            unsafe_allow_plaintext_remote=_as_bool(
                security_raw.get("unsafe_allow_plaintext_remote"), False
            ),
        ),
        adapters=AdaptersConfig(
            llm=_as_str_list(adapters_raw.get("llm"), "adapters.llm"),
            ops=_as_str_list(adapters_raw.get("ops"), "adapters.ops"),
            unknown_adapter=str(adapters_raw.get("unknown_adapter") or "drop").strip(),
        ),
        approval=ApprovalConfig(
            ttl_seconds=_as_int(approval_raw.get("ttl_seconds"), 60, "approval.ttl_seconds"),
            code_length=_as_int(approval_raw.get("code_length"), 8, "approval.code_length"),
            max_attempts=_as_int(approval_raw.get("max_attempts"), 3, "approval.max_attempts"),
            one_pending_per_admin=_as_bool(approval_raw.get("one_pending_per_admin"), True),
            ai_unavailable_action=str(approval_raw.get("ai_unavailable_action") or "need_approval").strip(),
        ),
        small_ai=SmallAIConfig(
            provider_id=str(small_ai_raw.get("provider_id") or "").strip(),
            model=str(small_ai_raw.get("model") or "").strip(),
            timeout_seconds=_as_int(small_ai_raw.get("timeout_seconds"), 5, "small_ai.timeout_seconds"),
        ),
        limits=LimitsConfig(
            chat_max_length=_as_int(limits_raw.get("chat_max_length"), 256, "limits.chat_max_length"),
            qq_to_mc_rate=_as_float(limits_raw.get("qq_to_mc_rate"), 1.0, "limits.qq_to_mc_rate"),
            mc_to_qq_rate=_as_float(limits_raw.get("mc_to_qq_rate"), 3.0, "limits.mc_to_qq_rate"),
            event_queue_max=_as_int(limits_raw.get("event_queue_max"), 1000, "limits.event_queue_max"),
            max_inflight_requests=_as_int(
                limits_raw.get("max_inflight_requests"), 8, "limits.max_inflight_requests"
            ),
        ),
        features=FeaturesConfig(
            bridge=_as_bool(features_raw.get("bridge"), True),
            tools=_as_bool(features_raw.get("tools"), True),
            approval=_as_bool(features_raw.get("approval"), True),
            knowledge=_as_bool(features_raw.get("knowledge"), False),
            embodiment=_as_bool(features_raw.get("embodiment"), False),
            privacy=_as_bool(features_raw.get("privacy"), False),
            conversation=_as_bool(features_raw.get("conversation"), False),
        ),
        bridge=BridgeConfig(
            mc_to_qq_prefix=str(bridge_raw.get("mc_to_qq_prefix") or "[MC]").strip() or "[MC]",
            qq_to_mc_prefix=str(bridge_raw.get("qq_to_mc_prefix") or "[QQ]").strip() or "[QQ]",
            qq_trigger_prefix=str(bridge_raw.get("qq_trigger_prefix") or "#mc").strip() or "#mc",
            qq_offline_prefix=str(bridge_raw.get("qq_offline_prefix") or "[QQ·离线]").strip() or "[QQ·离线]",
            ops_group_id=str(bridge_raw.get("ops_group_id") or "").strip(),
            mapping=_as_json_list(bridge_raw.get("mapping"), "bridge.mapping"),
        ),
        admins=[],
        audit=AuditConfig(
            enabled=_as_bool(audit_raw.get("enabled"), True),
            dir=str(audit_raw.get("dir") or "").strip(),
            retention_days=_as_int(audit_raw.get("retention_days"), 30, "audit.retention_days"),
        ),
        budget=BudgetConfig(
            daily_autonomous_tokens=_as_int(
                budget_raw.get("daily_autonomous_tokens"), 500000, "budget.daily_autonomous_tokens"
            ),
            timezone=str(budget_raw.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai",
        ),
        mc_chat=MCChatConfig(
            bot_names=_as_str_list(mc_chat_raw.get("bot_names"), "mc_chat.bot_names"),
            allowed_players=_as_str_list(mc_chat_raw.get("allowed_players"), "mc_chat.allowed_players"),
            conversation_window_seconds=_as_mc_chat_window(mc_chat_raw.get("conversation_window_seconds")),
        ),
        memory_guard=MemoryGuardConfig(
            isolated_server_ids=_as_str_list(
                memory_guard_raw.get("isolated_server_ids"), "memory_guard.isolated_server_ids"
            ),
            test_accounts=_as_str_list(
                memory_guard_raw.get("test_accounts"), "memory_guard.test_accounts"
            ),
            blocked_words=_as_str_list(
                memory_guard_raw.get("blocked_words"), "memory_guard.blocked_words"
            ),
        ),
        autonomy=AutonomyConfig(
            enabled=_as_bool(autonomy_raw.get("enabled"), False),
            require_players=_as_bool(autonomy_raw.get("require_players"), True),
            idle_minutes=_as_int(autonomy_raw.get("idle_minutes"), 10, "autonomy.idle_minutes"),
            allowed_tasks=_as_autonomy_tasks(autonomy_raw.get("allowed_tasks")),
            speak_mc=_as_bool(autonomy_raw.get("speak_mc"), True),
            speak_qq=_as_bool(autonomy_raw.get("speak_qq"), False),
            focus_enabled=_as_bool(autonomy_raw.get("focus_enabled"), False),
            focus_max_turns=_as_int(autonomy_raw.get("focus_max_turns"), 20, "autonomy.focus_max_turns"),
            focus_max_minutes=_as_int(autonomy_raw.get("focus_max_minutes"), 120, "autonomy.focus_max_minutes"),
            focus_failure_limit=_as_int(autonomy_raw.get("focus_failure_limit"), 3, "autonomy.focus_failure_limit"),
        ),
        player_client=PlayerClientConfig(
            backend=str(player_raw.get("backend") or "mcagent-body").strip().lower(),
            base_url=str(player_raw.get("base_url") or "").strip(),
            timeout_seconds=_as_float(player_raw.get("timeout_seconds"), 5.0, "player_client.timeout_seconds"),
            nav_timeout_seconds=_as_float(
                player_raw.get("nav_timeout_seconds"), 65.0, "player_client.nav_timeout_seconds"
            ),
            max_move_distance=_as_float(
                player_raw.get("max_move_distance"), 256.0, "player_client.max_move_distance"
            ),
            follow_interval_seconds=_as_float(
                player_raw.get("follow_interval_seconds"), 2.0, "player_client.follow_interval_seconds"
            ),
            follow_distance=_as_float(player_raw.get("follow_distance"), 3.0, "player_client.follow_distance"),
            follow_timeout_seconds=_as_float(
                player_raw.get("follow_timeout_seconds"), 120.0, "player_client.follow_timeout_seconds"
            ),
            interact_targets=_parse_interact_targets(player_raw.get("interact_targets")),
            places=_parse_places(player_raw.get("places")),
            regions=_parse_regions(player_raw.get("regions")),
            regions_whitelist=_as_bool(player_raw.get("regions_whitelist"), True),
        ),
        sanitize=SanitizeConfig(
            reason_labels=_as_str_map(
                sanitize_raw.get("reason_labels"), "sanitize.reason_labels", DEFAULT_REASON_LABELS
            ),
            failure_categories=_as_failure_categories(
                sanitize_raw.get("failure_categories"), "sanitize.failure_categories"
            ),
            generic_reason_text=(
                str(sanitize_raw.get("generic_reason_text") or "").strip() or DEFAULT_GENERIC_REASON_TEXT
            ),
            drop_data_fields=_as_str_list(
                sanitize_raw.get("drop_data_fields") if sanitize_raw.get("drop_data_fields") not in (None, "")
                else DEFAULT_DROP_DATA_FIELDS,
                "sanitize.drop_data_fields",
            ),
        ),
        outbound=OutboundConfig(
            enabled=_as_bool(outbound_raw.get("enabled"), True),
            max_segments_per_turn=_as_int(
                outbound_raw.get("max_segments_per_turn"), 1, "outbound.max_segments_per_turn"
            ),
            max_chars_per_message=_as_int(
                outbound_raw.get("max_chars_per_message"), 256, "outbound.max_chars_per_message"
            ),
            min_interval_seconds=_as_float(
                outbound_raw.get("min_interval_seconds"), 0.5, "outbound.min_interval_seconds"
            ),
            coalesce_window_seconds=_as_float(
                outbound_raw.get("coalesce_window_seconds"), 0.5, "outbound.coalesce_window_seconds"
            ),
        ),
        command_table_path=str(raw.get("command_table_path") or "").strip(),
        data_dir=str(raw.get("data_dir") or "").strip(),
        owner_name=str(raw.get("owner_name") or "").strip(),
    )

    cfg.admins = _parse_admins(raw.get("admins"))

    validate_config(cfg)
    return cfg


def _parse_interact_targets(value: Any) -> tuple[str, ...]:
    """Parse G07 interaction whitelist: ``["x,y,z", ...]`` or ``"x,y,z;x,y,z"``."""

    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(";") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ConfigError("player_client.interact_targets 必须是坐标列表或分号分隔字符串")
    out: list[str] = []
    for item in items:
        parts = [p.strip() for p in item.split(",")]
        if len(parts) != 3:
            raise ConfigError(f"player_client.interact_targets 坐标格式应为 x,y,z：{item!r}")
        try:
            coords = tuple(int(float(p)) for p in parts)
        except ValueError as exc:
            raise ConfigError(f"player_client.interact_targets 坐标无效：{item!r}") from exc
        out.append(f"{coords[0]},{coords[1]},{coords[2]}")
    return tuple(dict.fromkeys(out))


def _parse_region_point(value: Any, label: str) -> dict[str, float]:
    if isinstance(value, dict):
        parts = [value.get("x"), value.get("y"), value.get("z")]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    elif isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
    else:
        raise ConfigError(f"{label} 坐标格式应为 {{x,y,z}} 或 x,y,z 字符串")
    if len(parts) != 3:
        raise ConfigError(f"{label} 坐标必须包含 x、y、z")
    try:
        nums = [float(p) for p in parts]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} 坐标无效") from exc
    if any(not math.isfinite(v) for v in nums):
        raise ConfigError(f"{label} 坐标必须是有限数字")
    return {"x": nums[0], "y": nums[1], "z": nums[2]}


def _parse_regions(value: Any) -> list[dict[str, Any]]:
    """Parse task authorization regions: list of name/min/max boxes."""

    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ConfigError("player_client.regions 必须是区域对象列表")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ConfigError("player_client.regions 的每一项必须是对象")
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            raise ConfigError("player_client.regions 每项必须有 name")
        if name in seen:
            raise ConfigError(f"player_client.regions 区域重名：{name!r}")
        seen.add(name)
        a = _parse_region_point(item.get("min"), f"player_client.regions 区域 {name!r} 的 min")
        b = _parse_region_point(item.get("max"), f"player_client.regions 区域 {name!r} 的 max")
        lo = {"x": min(a["x"], b["x"]), "y": min(a["y"], b["y"]), "z": min(a["z"], b["z"])}
        hi = {"x": max(a["x"], b["x"]), "y": max(a["y"], b["y"]), "z": max(a["z"], b["z"])}
        out.append({"name": name, "min": lo, "max": hi})
    return out


def _parse_admins(value: Any) -> list[AdminConfig]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ConfigError("admins 不是合法的 JSON") from exc
    if not isinstance(value, list):
        raise ConfigError("admins 必须是 JSON 数组")
    admins: list[AdminConfig] = []
    for item in value:
        if not isinstance(item, dict):
            raise ConfigError("admins 的每一项必须是对象")
        identities_raw = item.get("identities") or []
        if isinstance(identities_raw, str):
            try:
                identities_raw = json.loads(identities_raw)
            except json.JSONDecodeError as exc:
                raise ConfigError("admins[].identities 不是合法的 JSON") from exc
        if not isinstance(identities_raw, list):
            raise ConfigError("admins[].identities 必须是数组")
        identities: list[dict[str, str]] = []
        for ident in identities_raw:
            if not isinstance(ident, dict):
                raise ConfigError("admins[].identities 的每一项必须是对象")
            adapter_id = str(ident.get("adapter_id", "")).strip()
            user_id = str(ident.get("user_id", "")).strip()
            if not adapter_id or not user_id:
                raise ConfigError("admins[].identities 每项都需要 adapter_id 与 user_id")
            identities.append({"adapter_id": adapter_id, "user_id": user_id})
        admins.append(
            AdminConfig(
                name=str(item.get("name", "")).strip(),
                mc_name=str(item.get("mc_name", "")).strip(),
                identities=identities,
            )
        )
    return admins


def validate_config(cfg: Config) -> None:
    link = cfg.link
    if link.mode not in {"client", "server"}:
        raise ConfigError("link.mode 只能是 client（插件连模组）或 server（模组连插件）")
    if not (0 <= link.port <= 65535):
        raise ConfigError("link.port 必须在 0–65535 之间（0 = 由系统分配，仅测试用）")
    if not link.path.startswith("/"):
        raise ConfigError("link.path 必须以 / 开头")
    if not (1024 <= link.max_frame_bytes <= 1048576):
        raise ConfigError("link.max_frame_bytes 必须在 1024–1048576 之间")
    if not (1 <= link.heartbeat_seconds <= 300):
        raise ConfigError("link.heartbeat_seconds 必须在 1–300 之间")
    if not (1 <= link.request_timeout_seconds <= 120):
        raise ConfigError("link.request_timeout_seconds 必须在 1–120 之间")
    if not (1 <= link.connect_timeout_seconds <= 120):
        raise ConfigError("link.connect_timeout_seconds 必须在 1–120 之间")
    if not (1 <= link.reconnect_max_seconds <= 300):
        raise ConfigError("link.reconnect_max_seconds 必须在 1–300 之间")

    if link.mode == "server" and cfg.tls.enabled and (not cfg.tls.cert_file or not cfg.tls.key_file):
        raise ConfigError("server 模式下 link.tls.enabled=true 时必须同时配置 cert_file 与 key_file")

    if not cfg.is_loopback():
        if not cfg.security.unsafe_allow_plaintext_remote and not cfg.tls.enabled:
            raise ConfigError(
                "跨机连接必须启用 TLS（link.tls.enabled=true；server 模式可放在 Caddy/Nginx 反代后面并绑定 127.0.0.1）。"
                "如确需明文远程，请显式设置 security.unsafe_allow_plaintext_remote=true。"
            )
        if len(link.token) < 32:
            raise ConfigError("非回环地址时 link.token 至少 32 个字符（或用环境变量 MCAGENT_TOKEN）")

    if cfg.owner_name:
        names = {admin.name for admin in cfg.admins if admin.name}
        if cfg.owner_name not in names:
            raise ConfigError("owner_name 必须是 admins 中某一条目的 name（唯一审批人配置无效）")

    if not (10 <= cfg.approval.ttl_seconds <= 300):
        raise ConfigError("approval.ttl_seconds 必须在 10–300 之间")
    if not (8 <= cfg.approval.code_length <= 12):
        raise ConfigError("approval.code_length 必须在 8–12 之间")
    if not (1 <= cfg.approval.max_attempts <= 10):
        raise ConfigError("approval.max_attempts 必须在 1–10 之间")
    if cfg.approval.ai_unavailable_action not in {"need_approval", "deny"}:
        raise ConfigError("approval.ai_unavailable_action 只能是 need_approval 或 deny")

    if not (16 <= cfg.limits.chat_max_length <= 2000):
        raise ConfigError("limits.chat_max_length 必须在 16–2000 之间")
    if not (1 <= cfg.outbound.max_segments_per_turn <= 5):
        raise ConfigError("outbound.max_segments_per_turn 必须在 1–5 之间")
    if not (16 <= cfg.outbound.max_chars_per_message <= 2000):
        raise ConfigError("outbound.max_chars_per_message 必须在 16–2000 之间")
    if not (0.0 <= cfg.outbound.min_interval_seconds <= 60.0):
        raise ConfigError("outbound.min_interval_seconds 必须在 0–60 之间")
    if not (0.0 <= cfg.outbound.coalesce_window_seconds <= 30.0):
        raise ConfigError("outbound.coalesce_window_seconds 必须在 0–30 之间")
    if cfg.limits.qq_to_mc_rate <= 0 or cfg.limits.mc_to_qq_rate <= 0:
        raise ConfigError("聊天限速必须大于 0")
    if cfg.limits.event_queue_max < 10:
        raise ConfigError("limits.event_queue_max 至少 10")
    if cfg.budget.daily_autonomous_tokens < 0:
        raise ConfigError("budget.daily_autonomous_tokens 不能为负数")
    if cfg.budget.timezone != "Asia/Shanghai":
        raise ConfigError("budget.timezone 目前只支持 Asia/Shanghai")
    if not (1 <= cfg.autonomy.idle_minutes <= 1440):
        raise ConfigError("autonomy.idle_minutes 必须在 1–1440 之间")
    if not isinstance(cfg.autonomy.allowed_tasks, list) or any(
        not isinstance(item, str) or not item.strip() for item in cfg.autonomy.allowed_tasks
    ):
        raise ConfigError("autonomy.allowed_tasks 必须是字符串列表（每项非空）")
    if not (1 <= cfg.autonomy.focus_max_turns <= 100):
        raise ConfigError("autonomy.focus_max_turns 必须在 1–100 之间")
    if not (1 <= cfg.autonomy.focus_max_minutes <= 1440):
        raise ConfigError("autonomy.focus_max_minutes 必须在 1–1440 之间")
    if not (1 <= cfg.autonomy.focus_failure_limit <= 10):
        raise ConfigError("autonomy.focus_failure_limit 必须在 1–10 之间")

    for field_name in ("isolated_server_ids", "test_accounts", "blocked_words"):
        values = getattr(cfg.memory_guard, field_name)
        if not isinstance(values, list) or any(
            not isinstance(item, str) or not item.strip() for item in values
        ):
            raise ConfigError(f"memory_guard.{field_name} 必须是字符串列表（每项非空）")

    if cfg.adapters.unknown_adapter != "drop":
        raise ConfigError("adapters.unknown_adapter 只支持 drop（fail-closed）")
    if MC_PLATFORM_ID in cfg.adapters.ops:
        raise ConfigError(f"{MC_PLATFORM_ID} 是 MC 公屏 LLM 平台，不能放进 adapters.ops")
    # 同一适配器可以同时出现在 llm 与 ops：mono 聊天的 QQ 实例也可接收服主审批回复；
    # 插件只消费其中的管理/审批/桥接触发消息，其余照常交给 LLM（见 ingress.py）。

    if cfg.security.max_connections < 1:
        raise ConfigError("security.max_connections 至少 1")
    if cfg.security.auth_fail_limit < 1 or cfg.security.auth_fail_cooldown_seconds < 1:
        raise ConfigError("认证退避参数必须大于 0")

    # 角色控制（执行层）：后端只允许本机回环 http 地址，避免把角色控制接口暴露到网络。
    from .player_client import BACKENDS

    if cfg.player_client.backend not in BACKENDS:
        raise ConfigError(
            f"player_client.backend 只支持 mcagent-body（主）或 mcc（降级），实际为 {cfg.player_client.backend!r}"
        )
    if cfg.player_client.base_url:
        from .player_client import normalize_base_url

        try:
            cfg.player_client.base_url = normalize_base_url(cfg.player_client.base_url)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
    if cfg.features.embodiment and not cfg.player_client.base_url:
        raise ConfigError(
            "features.embodiment=true 时必须配置 player_client.base_url（本机回环执行后端，如 http://127.0.0.1:8765）"
        )
    pc = cfg.player_client
    if not (0.5 <= pc.timeout_seconds <= 60):
        raise ConfigError("player_client.timeout_seconds 必须在 0.5–60 之间")
    if not (5 <= pc.nav_timeout_seconds <= 600):
        raise ConfigError("player_client.nav_timeout_seconds 必须在 5–600 之间")
    if not (1 <= pc.max_move_distance <= 4096):
        raise ConfigError("player_client.max_move_distance 必须在 1–4096 之间")
    if not (0.5 <= pc.follow_interval_seconds <= 60):
        raise ConfigError("player_client.follow_interval_seconds 必须在 0.5–60 之间")
    if not (1 <= pc.follow_distance <= 16):
        raise ConfigError("player_client.follow_distance 必须在 1–16 之间")
    if not (5 <= pc.follow_timeout_seconds <= 3600):
        raise ConfigError("player_client.follow_timeout_seconds 必须在 5–3600 之间")


    scfg = cfg.sanitize
    if not scfg.generic_reason_text:
        raise ConfigError("sanitize.generic_reason_text 不能为空")
    if not scfg.reason_labels or any(not str(v).strip() for v in scfg.reason_labels.values()):
        raise ConfigError("sanitize.reason_labels 的文案不能为空")
    if not scfg.failure_categories or any(
        not isinstance(entry, dict)
        or not str(entry.get("label") or "").strip()
        or not str(entry.get("text") or "").strip()
        for entry in scfg.failure_categories.values()
    ):
        raise ConfigError("sanitize.failure_categories 每项都需要非空的 label 与 text")
    if "window_id" in {str(f).strip() for f in scfg.drop_data_fields}:
        raise ConfigError("sanitize.drop_data_fields 不能包含 window_id（容器操作必需令牌）")
    if any(not str(f).strip() for f in scfg.drop_data_fields):
        raise ConfigError("sanitize.drop_data_fields 的字段名不能为空")


def _parse_places(value: Any) -> list[dict[str, Any]]:
    """Parse G12 registered public places: list of name/coords/range/stay/open_doors."""

    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ConfigError("player_client.places 必须是地点对象列表")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ConfigError("player_client.places 的每一项必须是对象")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ConfigError("player_client.places 每项必须有 name")
        if name in seen:
            raise ConfigError(f"player_client.places 地点重名：{name!r}")
        seen.add(name)
        try:
            x = float(item["x"])
            y = float(item["y"])
            z = float(item["z"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"player_client.places 地点 {name!r} 坐标无效") from exc
        try:
            radius = max(1, int(item.get("range", 2)))
            stay = max(0.0, float(item.get("stay_seconds", 10.0)))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"player_client.places 地点 {name!r} 的 range/stay_seconds 无效") from exc
        raw_doors = item.get("open_doors") or []
        if not isinstance(raw_doors, (list, tuple)):
            raise ConfigError(f"player_client.places 地点 {name!r} 的 open_doors 必须是坐标列表")
        doors: list[list[int]] = []
        for d in raw_doors:
            if isinstance(d, str):
                parts = [q.strip() for q in d.split(",")]
            elif isinstance(d, (list, tuple)):
                parts = list(d)
            else:
                raise ConfigError(f"player_client.places 地点 {name!r} 的 open_doors 坐标无效")
            if len(parts) != 3:
                raise ConfigError(f"player_client.places 地点 {name!r} 的 open_doors 坐标格式应为 x,y,z")
            try:
                doors.append([int(float(q)) for q in parts])
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"player_client.places 地点 {name!r} 的 open_doors 坐标无效") from exc
        out.append({
            "name": name,
            "x": x,
            "y": y,
            "z": z,
            "range": radius,
            "stay_seconds": stay,
            "open_doors": doors,
        })
    return out
