# MC Agent 协议 v1（PROTOCOL.md）

本文件是插件（AstrBot 侧）与模组（Fabric 侧）之间的唯一协议规范。两端各有一份副本，必须随协议版本同步；命令分级表 `command-policy.json` 双端共用同一份。

- 协议版本：`1.0`（主版本 `1`，主版本不同直接拒绝）
- 传输：WebSocket 文本帧，UTF-8 JSON，信封对齐 JSON-RPC 2.0 骨架
- 拓扑无关：**谁监听 WS（服务端）由部署模式决定**——默认 `link.mode=server`（模组监听、插件主动拨入，与 `astrbot_plugin_minecraft_adapter` 同方向）；旧拓扑 `link.mode=client`（插件监听、模组拨出）。两种模式下协议语义完全相同。
- 方向约束：**请求只允许插件 → 模组**；**响应与事件只允许模组 → 插件**；握手 `hello` 是唯一允许模组发起的请求（两种拓扑下都由模组在连接建立后发送）
- 默认端点：`ws://127.0.0.1:18765/mcagent`（跨机见 §9）

---

## 1. 传输与连接

| 项 | 默认值 | 说明 |
|---|---|---|
| 路径 | `/mcagent` | 路径不匹配直接 HTTP 404，不进入 WS |
| 单帧上限 | 262144 字节（256 KiB） | 两端都要在解析 JSON 前检查；超限拒绝 |
| 握手超时 | 5 秒 | 连接后 5 秒内必须发出 `hello`，否则关闭（1008） |
| 心跳 | 10 秒 | WS ping；连续 3 次无响应判死并重连 |
| 请求超时 | 10 秒 | 插件侧等待响应；超时后写操作结果为“未知”，不自动重试 |

### 1.1 鉴权

- **WS 客户端**（拨出方）在 upgrade 请求里携带 `Authorization: Bearer <token>`：默认拓扑下是插件，旧拓扑下是模组。
- token 来源：配置 `link.token`，为空时读环境变量 `link.token_env`（默认 `MCAGENT_TOKEN`）。
- token 不放 URL、不进日志、不进审计。
- **WS 服务端**（默认拓扑下是模组，旧拓扑下是插件）使用常量时间比较。失败返回 HTTP 401（带 `WWW-Authenticate: Bearer`），不建立应用层会话，不暴露细节；路径不匹配直接 HTTP 404。
- 插件作为服务端时（旧拓扑）额外支持：同一 IP 连续失败达到 `security.auth_fail_limit`（默认 5）次后进入冷却 `auth_fail_cooldown_seconds`（默认 60 秒），期间返回 HTTP 429 + `Retry-After`；顺序：路径（404）→ 冷却（429）→ IP 白名单（403）→ 并发上限（503）→ 鉴权（401）。
- 模组作为服务端时（默认拓扑）只做路径 404 与 Bearer 401（记录 `link.auth_failed` 审计），不做按 IP 冷却；公网暴露时必须使用 TLS（或显式接受明文风险）并保持 token ≥ 32 字符。

### 1.2 单连接约束

- 同一时刻只服务一个节点会话。
- 默认拓扑（模组监听）：新连接直接顶替旧连接（关闭码 4001，模组记 `link.replaced`），旧连接上未完成的请求立即以“未连接”失败。
- 旧拓扑（插件监听）：相同 `node_id` 重连顶替旧连接（4001）；不同 `node_id` 在已有活动会话时连接返回 `-32006`（busy）并关闭（1013）。

---

## 2. 信封

```jsonc
// 请求（仅插件 → 模组；hello 为例外，模组 → 插件）
{"jsonrpc":"2.0","id":"req-uuid","method":"status.get","params":{}}

// 成功响应
{"jsonrpc":"2.0","id":"req-uuid","result":{"ok":true}}

// 错误响应
{"jsonrpc":"2.0","id":"req-uuid","error":{"code":-32005,"message":"denied by guard","data":{"reason":"tier T3","path":["op"]}}}

// 事件（模组 → 插件，无 id）
{"jsonrpc":"2.0","method":"event","params":{"event":"chat","event_id":42,"ts":1790000000000,"data":{}}}
```

规则：

- `jsonrpc` 必须为 `"2.0"`；`id` 为非空字符串（建议 UUID hex）；`params` 为对象。
- `id` 由发起方生成；响应必须回显同一 `id`。
- 未知 `method` 的请求返回 `-32003`。
- 解析失败返回 `-32700`；信封不合法返回 `-32600`；`params` 不合法返回 `-32004`。
- 事件是单向通知（notification），没有 `id`，不需要响应。

---

## 3. 错误码

| 码 | 名称 | 含义 |
|---|---|---|
| -32700 | parse_error | 帧不是合法 UTF-8 / JSON |
| -32600 | invalid_request | 信封不合法（缺字段、jsonrpc 非 2.0） |
| -32601 | method_not_found | JSON-RPC 层未知方法 |
| -32602 | invalid_params | JSON-RPC 层参数不合法 |
| -32603 | internal_error | JSON-RPC 内部错误 |
| -32001 | version_mismatch | 协议主版本不匹配（hello 时拒绝并关闭，1002） |
| -32002 | unauthorized | 未认证/认证失败（不暴露细节） |
| -32003 | unknown_method | 未知方法 |
| -32004 | bad_params | 参数 schema 校验失败 |
| -32005 | denied_by_guard | 被守卫拒绝，`data` 含 `tier` / `path` / `reason` |
| -32006 | busy | 忙/过载；读操作可重试 |
| -32007 | timeout | 超时；结果未知（写操作不可自动重试） |
| -32008 | internal_error | 内部错误 |
| -32009 | result_unknown | 写操作已发出但未确认；只能查询或让用户重发 |
| -32010 | unsupported_capability | 对方未声明该能力 |

---

## 4. 握手与能力协商

连接建立后，模组必须发送的第一条消息是 `hello` 请求（与谁是 WS 服务端无关：默认拓扑下模组在 upgrade 完成后立即发 `hello`；旧拓扑下模组拨通后立即发 `hello`）：

```json
{
  "jsonrpc": "2.0",
  "id": "1",
  "method": "hello",
  "params": {
    "protocol": "1.0",
    "node_id": "mc-main",
    "server_name": "测试服",
    "mc_version": "26.3",
    "mod_version": "0.1.0",
    "capabilities": [
      "status.get@1", "players.list@1", "player.get@1", "command.exec@1",
      "chat.send@1", "event.chat@1", "event.player@1", "event.advancement@1"
    ]
  }
}
```

插件响应：

```json
{
  "jsonrpc": "2.0",
  "id": "1",
  "result": {
    "server_id": "mc-main",
    "protocol": "1.0",
    "capabilities": ["status.get@1", "players.list@1", "player.get@1", "command.exec@1", "chat.send@1", "event.chat@1"],
    "policy": {
      "max_frame_bytes": 262144,
      "request_timeout_seconds": 10,
      "write_retry": false
    }
  }
}
```

规则：

- `protocol` 主版本（`.` 之前）必须为 `1`，否则返回 `-32001` 并关闭连接（1002）。
- `node_id` 必填，1–64 字符；它同时是 `server_id`，用于审批记录与审计。
- 能力格式为 `名字@版本`（版本为非负整数）。双方都声明同名能力时取**较小版本**；协商结果以 welcome 中的列表为准，插件只调用协商后的能力。
- 未知/格式错误的能力条目被忽略。
- 协议常量不一致时取更严格值（更小帧上限、更短超时）。

### 4.1 能力列表（v1）

| 能力 | 含义 |
|---|---|
| `status.get@1` | 服务器状态查询 |
| `players.list@1` | 在线玩家列表 |
| `player.get@1` | 单个玩家详情 |
| `command.exec@1` | 受控执行服务器指令 |
| `chat.send@1` | 系统身份向公屏发送聊天 |
| `event.chat@1` | `chat` 事件 |
| `event.player@1` | `player.join` / `player.leave` / `player.death` 事件 |
| `event.advancement@1` | `advancement` 事件 |
| `approval.mc@1` | MC 内审批通道（`approval.prompt` / `approval.reply`） |

---

## 5. 方法（插件 → 模组）

所有方法都需要对应能力已协商，否则返回 `-32010`。所有方法都在模组的 server thread 上执行。

### 5.1 `status.get`

请求：`{}`

响应：

```json
{
  "node_id": "mc-main",
  "server_name": "测试服",
  "mc_version": "26.3",
  "mod_version": "0.1.0",
  "uptime_seconds": 1234,
  "players_online": 2,
  "max_players": 20,
  "bots": ["mono"],
  "tps": 20.0
}
```

### 5.2 `players.list`

请求：`{}`

响应：

```json
{
  "players": [
    {"name": "Steve", "is_bot": false, "ping": 23, "dimension": "minecraft:overworld"},
    {"name": "mono", "is_bot": true}
  ]
}
```

### 5.3 `player.get`

请求：`{"player": "Steve"}`

响应（字段可按调用者角色过滤；普通成员只应看到摘要）：

```json
{
  "name": "Steve",
  "is_bot": false,
  "health": 20.0,
  "food": 18,
  "game_mode": "survival",
  "dimension": "minecraft:overworld",
  "position": {"x": 10.5, "y": 64.0, "z": -3.5},
  "inventory": [{"item": "minecraft:bread", "count": 16}]
}
```

玩家不存在：`-32004`（bad_params，`data.reason = "player_not_found"`）。

### 5.4 `command.exec`

请求：

```json
{
  "command": "weather clear",
  "idempotency_key": "0190f0f0-0000-7000-8000-000000000000",
  "actor": {"adapter_id": "llm-1", "user_id": "u1", "role": "admin", "name": "owner", "mc_name": "Steve"},
  "approval_proof": {
    "channel": "qq_private",
    "request_id": "a1b2c3d4e5f6",
    "admin": "owner",
    "command_hash": "…",
    "approved_at": 1790000000
  }
}
```

- `command`：不带前导 `/`，长度 ≤ 256。
- `idempotency_key`：插件生成的 UUID；模组侧 `key → 结果` LRU（默认 1024 条 / 10 分钟），仅进程生命周期内有效。相同 key 重复请求直接返回缓存结果。
- `approval_proof`：可选，仅 T2（以及小 AI 要求审批的 T1）需要。**P0 中模组只校验其存在与字段格式，不验证人工审批真伪**（威胁模型 G1：模组 guard 只做能力上限 + 参数校验 + 固定权限源）。
- 模组 guard 流程：schema 校验 → 用 Brigadier 解析命令路径 → 查共享表（未列出/T3 拒绝；T2 需 `approval_proof`；T1 校验参数约束）→ 以固定权限源（非 console）在 server thread 执行并捕获输出 → 返回。
- 成功响应：

```json
{"executed": true, "output": "Set the time to 1000", "source": {"level": 4, "position": "world_spawn"}}
```

- 拒绝响应：`-32005`，`data: {"reason": "...", "tier": "T3", "path": ["op"]}`。
- 超时/断线后插件不得自动重试写操作，只能返回“结果未知”并让管理员确认。

### 5.5 `chat.send`

请求：`{"text": "[QQ] Alex: 大家好", "idempotency_key": "…"}`

- 插件侧已限长（`limits.chat_max_length`）、限速、剥控制字符。
- 模组以系统消息形式发到公屏（不冒用任何玩家身份）；模组侧再次截断并剥控制字符。
- 响应：`{"sent": true}`。

### 5.6 `approval.prompt`

插件 → 模组（能力 `approval.mc@1`）。向在线且已通过服主口令验证的服主角色私发审批提示，不走公屏、不进入 `chat` 事件。

请求：

```json
{"request_id": "a1b2c3d4e5f6", "text": "【MC Agent 审批】申请 a1b2c3d4e5f6"}
```

- `request_id` 与 `text` 必填；`text` 超过 500 字符时截断。
- 响应：`{"ok": true, "delivered": 1}`，`delivered` 为实际送达的服主数。
- 服主在 MC 内批准/拒绝后，模组以私有事件 `approval.reply` 回传（见 §6）。

---

## 6. 事件（模组 → 插件）

```json
{"jsonrpc":"2.0","method":"event","params":{"event":"chat","event_id":42,"ts":1790000000000,"data":{"player_name":"Steve","message":"hi","is_bot":false}}}
```

| 事件 | 能力 | data |
|---|---|---|
| `chat` | `event.chat@1` | `player_name`、`message`、`is_bot`（mono 自己的角色（`identity.mono_players` 命中）为 true，插件会过滤） |
| `player.join` | `event.player@1` | `player_name`、`is_bot` |
| `player.leave` | `event.player@1` | `player_name`、`is_bot` |
| `player.death` | `event.player@1` | `player_name`、`message` |
| `advancement` | `event.advancement@1` | `player_name`、`advancement` |
| `approval.reply` | `approval.mc@1` | `request_id`、`decision`（`approve` / `reject`）、`actor`；私有事件，仅由通过口令验证的服主触发 |

语义：

- `event_id` 在会话内从 1 开始单调递增；重连后从 1 重新计数（新会话）。
- 插件按 `last_event_id` 去重（`event_id <= last` 丢弃）；发现缺口时记 warning 并累计 `event_gaps`。
- 断线期间事件会丢失；重连后插件用 `status.get` / `players.list` 对账，不假设事件流完整。
- 事件队列有界（默认 1000）；聊天事件可丢最旧，任务状态类事件合并为最新态。
- 事件 `data` 内的文本一律视为不可信数据：插件剥控制字符、限长、过滤 `is_bot`。

---

## 7. 幂等与重试

| 类型 | 自动重试 |
|---|---|
| 读（`status.get` / `players.list` / `player.get`） | 可重试 1 次 |
| 写（`command.exec` / `chat.send`） | 不自动重试；超时/断线后结果为“未知” |

- 模组重启后幂等缓存丢失；插件通过 `status.get` 感知节点重连，并把未完成写操作标为“结果未知”。

---

## 8. 线程模型

- 模组：所有 MC 世界/玩家访问都在 server thread；WS 线程只做编解码；请求从 WS 线程投递到 server thread 执行，再把结果回传。事件从 server thread 入有界队列，由 WS 线程发送。
- 插件：全异步 asyncio；每个节点会话同一时刻只有一个在途请求表；事件处理派发为独立任务。

---

## 9. 跨机部署（v0.3，双方向）

两种链路方向，由模组 `link.mode` 与插件 `link.mode` 成对选择（两者必须相反）：

- **默认：模组监听、插件拨入**（模组 `mode=server` / 插件 `mode=client`，Adapter 方向）
  - 模组 `link.listen_host` / `link.listen_port` / `link.path` 决定监听地址；面板服需要额外分配一个 TCP 端口。
  - 非回环监听且未启用 TLS 时，除非显式设置 `link.unsafe_allow_plaintext_remote=true`，否则模组拒绝启动；非回环监听时 token 至少 32 字符。
  - 模组 TLS：`link.tls.enabled=true` + `link.tls.keystore_path`（PKCS12/JKS）+ `keystore_password`，证书 SAN 必须与插件 `link.host` 一致。
  - 插件侧：`link.host`/`link.port` 指向模组；`link.tls.enabled=true` + `link.tls.ca_cert_path`（自签证书 PEM）；非回环目标且未启用 TLS 时，必须显式 `security.unsafe_allow_plaintext_remote=true`，token ≥ 32 字符；`security.allowed_ips` 在 client 模式不生效。
  - 重连由插件负责：指数退避 + 抖动，上限 `link.reconnect_max_seconds`（默认 30 秒）；重连后重新 `hello`。
- **旧拓扑：插件监听、模组拨出**（插件 `mode=server` / 模组 `mode=client`）
  - 插件只监听 `127.0.0.1` + Caddy/Nginx 反代（拓扑 A），或插件直接绑定非回环并开启 `link.tls.enabled=true`（`cert_file` / `key_file`，拓扑 B）。
  - 模组 `link.url` 指向插件；TLS 配置 `link.ca_cert_path`（自签 CA）；`link.insecure_skip_verify=true` 仅允许配合 `link.unsafe_allow_insecure_tls=true` 用于测试，启动时告警。
  - 重连由模组负责：指数退避 + 抖动，上限 `reconnect_max_seconds`（默认 30 秒）；重连后重新 `hello`。

---

## 10. 审批通道

- 审批状态机在插件侧，不感知通道；P0 通道只有 `qq_private`（ops 适配器私聊）。
- `approval.mc@1` 已实现并在 `hello` 中声明：插件 → 模组 `approval.prompt` 私发提示（§5.6）；模组 → 插件私有事件 `approval.reply` 带申请号、决定与发令服主（§6）。
- `command.exec` 的 `approval_proof` 字段仍需接受（模组只校验格式），为后续切换到 MC 内审批留位。

---

## 11. 共享文件

- `protocol/command-policy.json`：命令分级表（T0/T1/T2/T3、参数约束、`deny_if_contains`、`max_command_length`）。双端各持一份相同副本，并有读取同一份 fixture 的一致性测试。
- `protocol/fixtures/`：协议一致性测试向量（信封、错误码、握手、命令分级）。


---

## 12. A 版新增约定（样例见 `fixtures/mono-a.json`）

本节只是新增方法的约定与样例；除已实现并声明的 `approval.prompt` / `approval.reply`（`approval.mc@1`）外，**两端实现并声明对应能力前，不得在 `hello` 中宣告，也不得调用**。现有 `CAPABILITIES` 保持已实现集合不变。

| 名称 | 方向 | 能力 | 说明 |
|---|---|---|---|
| `identity.bind` | 模组 → 插件（私有事件） | `identity.bind@1` | MC 内 `/mc bind <QQ>` 生成的私有事件，`data: {mc_name, qq}`；插件以外端绑定规则处理，回执只走私有通道。 |
| `privacy.grant` | 模组 → 插件（私有事件） | `privacy.grant@1` | MC 内逐项授权的私有事件，`data: {adapter_id, user_id, item_ref, audience_kind, audience_id}`；不得复用公屏广播。 |
| `approval.prompt` | 插件 → 模组 | `approval.mc@1` | 仅向服主私发审批提示：`params: {request_id, text}`；请求号与 QQ 端相同。 |
| `approval.reply` | 模组 → 插件（私有事件） | `approval.mc@1` | 服主在 MC 内批准/拒绝：`data: {request_id, decision, actor}`；发令角色由服务端提供，插件核验后进入同一审批记录。 |
| `player.message` | 插件 → 模组 | `player.message@1` | 向单个在线玩家私发系统消息（如 `identity.bind` 的成功/拒绝回执）：`params: {player, text}`；不广播、不进公屏。 |
| `admin.request` | 模组 → 插件（私有事件） | `admin.request@1` | 被 `PlayerCommandGate` 在生效前拦截的真人直输敏感命令（其他管理员或 mono）：`data: {request_id, actor, role, tier, command, created_at}`；原执行已取消，批准后由插件以 `command.exec` 单次执行，不重放原输入。 |

通用规则：

- 上述事件均为私有语义：不进入公屏、转发群、普通模型输入或角色记忆；审批内容不经过模型。
- 重复投递按 `event_id` 去重；写请求只发一次，超时按结果未知处理。
- 绑定、授权、审批命令不按 `chat` 事件转发；仅服务端确认的角色与配置名单参与身份判断。
