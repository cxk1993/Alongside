# 标准通道 v0 · 消息连接器协议（冻结本）

> **性质**：契约本体（Spec）｜**状态**：**v0.1 已冻结**（实现已落地并过门禁）
> **署名**：凝析 ｜ **时间**：2026-12-15
> **上游**：`docs/specs/workbench-v3-three-pane.md` §4「副屏 · 标准通道协议 v0（五层）」
> **实现**：后端 `services/api/modules/channels/`（14 条能力 / 21 个端点 / 47 条测试）
> **一句话**：外部大模型 API（A 路线）与外部 Agent（B 路线）被统一压成**同一种信封、同一种收发口**，
> 与本地 AI 在副屏与文件层记忆里同等待遇。

---

## 0. 这份文档与 v3 规范的关系

v3 规范 §4 给的是**形状示意**（五层 + 一个 JSON 片段），没有定义：分页、去重、失败表达、
路线与类型的配对规则、能力声明怎么落成端点。这些空位在实现时必须被填，填法就是本契约。

**改动纪律**（对齐 `contracts/README.md`「未批准前允许加字段，禁止删/改字段」）：

| 动作 | 是否允许 | 说明 |
|:--|:--|:--|
| 在信封上加可选字段 | ✅ | v0.1 已加 5 个（见 §2.1） |
| 改/删已有字段名或语义 | ❌ 走 RFC | 前端与 AI 已按此读 |
| 新增 `api_style` 取值 | ✅ 加实现即生效 | 但必须同步进 §3 的表 + `/health.api_styles` |
| 新增 `type` / `route` / `kind` 枚举值 | ❌ 走 RFC | 这三个是**判据**，会改变配对规则 |

---

## 1. 身份层

### 1.1 `channel_id`

```
^[a-z0-9][a-z0-9_-]{0,63}$
```

- 它**同时是**：数据库主键、副屏列表 key、文件层记忆的文件名。
- 因此必须小写、无斜杠、无 `..`、无空格、长度 ≤64——不校验就是路径穿越。
- 留空时服务端按 `类型前缀 + 名称 slug` 生成（中文名会被 slug 掉，退化成 `ch_provider_xxxxxx`）。
  前缀：`ch_`(provider) / `ag_`(a2a) / `gp_`(group) / `lo_`(local)。
- **改名不改 id**：id 是文件名，改它等于搬历史。

### 1.2 三组枚举与配对规则

| 字段 | 取值 | 含义 |
|:--|:--|:--|
| `type` | `local` / `provider` / `a2a` / `group` | 这个通道**是谁** |
| `route` | `A` / `B` / `local` | 从哪条路**接进来** |
| `route_impl` | `provider_gateway` / `mcp_a2a_agui` / `local_loop` | 路线的实现名（由 route 唯一决定） |
| `channel_class` | `resident` / `broadcast` / `ephemeral` | 侧栏组织学里的「三等公民」 |

配对规则（服务端当场校验，错配直接 422 —— 因为错配的运行时表现是
「拿 chat/completions 的解析器去读 JSON-RPC 响应」，比报错难查得多）：

| `type` | 默认 `route` | 允许 | 禁止 |
|:--|:--|:--|:--|
| `provider` | `A` | A | local（本进程不是外部模型） |
| `a2a` | `B` | B、A（少见） | — |
| `group` | `B` | B | — |
| `local` | `local` | local | B（外部协议不接本地进程） |

`channel_class` 的行为差异是**真的拦**，不是显示偏好：

| class | send（人发出） | inbound（对端推入） | 生命周期 |
|:--|:--|:--|:--|
| `resident` | ✅ 投递上游 | ✅ | 常驻，手动归档 |
| `broadcast` | ❌ **409**（只进不出） | ✅ | 常驻 |
| `ephemeral` | ✅ | ✅ | 超过 `config.ttl_minutes`（默认 1440）未有新消息 → **读到时自动归档**；`config.keep=true` 不再自动归档 |

---

## 2. 消息层

### 2.1 统一信封（落盘与出参**同形**）

```json
{
  "channel_id": "ch_claude_ext_01",
  "type": "provider",
  "route": "A",
  "message": {
    "from": "claude",
    "ts": "2026-12-15T17:06:00+08:00",
    "kind": "text",
    "payload": { "text": "……" },
    "mid": "m_3f1a9c0b7d2e4a15"
  },
  "memory_path": "data/memory/ch_claude_ext_01.jsonl",
  "seq": 7,
  "direction": "in",
  "ok": true,
  "error": null
}
```

字段来源与语义（★ = v0.1 新增，非 v3 原文）：

| 字段 | 必填 | 语义 |
|:--|:--|:--|
| `channel_id` | ✅ | 通道 id |
| `type` / `route` | ✅ | 快照当时的通道类型/路线（通道后来改了也不影响已落库的行） |
| `message.from` | ✅ | 发送者显示名；人发出固定 `user` |
| `message.ts` | ✅ | ISO8601 **带时区偏移** |
| `message.kind` | ✅ | `text` \| `card` \| `tool_call` \| `stream` |
| `message.payload` | ✅ | 按 kind 解释，见 §2.2 |
| `message.mid` ★ | ✅ | 消息 id（`m_` + 16 hex）。前端去重/React key 用，**不参与排序** |
| `memory_path` | ✅ | 该行所属文件（逻辑路径，见 §5.1） |
| `seq` ★ | ✅ | 通道内**单调递增**序号：分页游标、增量轮询、未读判断的唯一依据 |
| `direction` ★ | ✅ | `out`=人发出 / `in`=对方发来（副屏左右分侧的唯一判据） |
| `ok` ★ | ✅ | `false` = 这次往来失败（原因在 `error`） |
| `error` ★ | — | 人话失败原因；`ok=true` 时为 `null` |

### 2.2 payload 按 kind 的形状

| kind | payload | 渲染建议 |
|:--|:--|:--|
| `text` | `{"text": "...", "meta": {...}}`；A 路线的 meta 带 `model/finish_reason/usage`，B 路线带 `a2a_state` | 气泡 |
| `stream` | `{"text": "...", "delta": true, "done": bool}` | 同一 `mid` 逐帧替换 |
| `card` | `{"text": 兜底文本, "ui_component": "ag-ui/action-card", "props": {...}}` | 生成式微组件；**必须有 text 兜底** |
| `tool_call` | `{"name","call_id","args","result","state": pending\|done\|error}` | 折叠的工具调用行；`state=error` 标红 |

### 2.3 三条不可省略的语义

1. **失败也进历史**。上游 5xx / 连不上 / 没配置时，`POST /messages` 返回 502/503，
   但历史里会留下「你发的那条 + 一条 `ok=false` 的失败信封」。
   否则副屏的表现是「转圈然后什么都没有」，用户无法区分「AI 在想」和「网关没配」。
2. **`in` 不等于「对方在线」**。`inbound` 是推入口，任何来源（对端回调、群汇聚、人工补录）都写同一种行。
3. **`stream` 的实时面在 v0 未接通**（见 §10）。`kind=stream` 的值域保留，
   但当前后端只在收到 AG-UI 流式事件入站时产出 `text` 合并结果。

---

## 3. 接入层

### 3.1 A 路线 · `provider_gateway`

| `api_style` | 真打网络 | 行为 | 用途 |
|:--|:--|:--|:--|
| `openai` | ✅ | `POST {endpoint}/chat/completions`（OpenAI 兼容，含 one-api / model-gateway 聚合层） | 生产 |
| `echo` | ❌ | 回显 `echo:<原文>`，`payload.meta.dev_only=true` | 联调/自测（`/health.dev_only_styles` 会把它点出来） |
| `stub` | ❌ | 发消息当场 503 并说明缺什么 | 占位通道（**不静默吞消息**） |

- `endpoint` 三种填法都接受：`…/v1`、`…/v1/chat/completions`、网关根。
- `model` **必填**（聚合网关按 model 路由到具体厂商）；缺失 → 503 明说。
- 请求体除 `model/messages` 外，仅在 `config` 显式给了值时才带：
  `temperature / top_p / max_tokens / stop / presence_penalty / frequency_penalty / tools`。
- 上游返回 `tool_calls` → 落 `kind=tool_call`（`state=pending`），v0 **不代为执行工具**。

### 3.2 B 路线 · `mcp_a2a_agui`

| `api_style` | 方向 | 真打网络 | 请求形状 | 落库形状 |
|:--|:--|:--|:--|:--|
| `a2a` | 双向 | ✅ | JSON-RPC `SendMessage`，`params.contextId = channel_id` | 每个 artifact part 一条；`status.state=failed/canceled/rejected` ⇒ `ok=false` |
| `mcp` | 双向 | ✅ | JSON-RPC `tools/call`，`arguments = {config.arg_key: 文本}`（默认键 `message`） | 一条 `text`；`isError=true` ⇒ `tool_call` + `ok=false` |
| `agui` | **只进** | ❌（不发问） | 对端 `POST /{channel_id}/agui` | 见 §3.4 |

- `endpoint` 前缀即子路选择器：`a2a://host/path`、`mcp://host/path/tool`、`agui://host/path`；
  写 `http(s)://…` 时子路由 `api_style` 显式指定（缺省 a2a）。
- A2A 与 MCP 的响应既吃 `application/json` 也吃 `text/event-stream` 分帧（取最后一个可解析 `data:`）。
- ⚠️ **v0 的 MCP 是无状态单发 POST**（对齐 `modules/mcp/external.py` 的既有口径）。
  需要 `initialize` 会话握手的上游接不了，会把对端原文错误带回 502。

### 3.3 密钥与出网（两条硬边界）

```
auth_ref  ::= "env:<VAR>" | "<VAR>"        # 值只从环境变量 / 项目 .env 读
```

- 数据库里**永不明文存密钥**；出参只给 `auth_ref`（原样）+ `auth_ready`（布尔）+ `auth_preview`（`••••` + 末四位）。
- 出网白名单：`CHANNELS_NET_ALLOW_HOSTS`（逗号分隔，默认 `127.0.0.1,localhost`，`*` = 全放开）。
  不在名单里的主机 **创建时就 422**，错误文案直接写明怎么放开。
  理由：端点由界面填写 = 把「服务端可被指挥访问任意地址」交了出去（SSRF）。

### 3.4 AG-UI 事件 ⇄ 信封（能力层的投影）

| AG-UI 事件 | 落到信封 |
|:--|:--|
| `TEXT_MESSAGE_CONTENT` / `TEXT_MESSAGE_CHUNK` | 同段**合并成一条** `text` |
| `TOOL_CALL_START → ARGS* → [RESULT] → END` | 合并成**一条** `tool_call`（args 拼好后尝试 JSON 解析） |
| `CUSTOM{name:"channel.card", value:{ui_component,props,text}}` | `card` |
| `RUN_ERROR` | `text` + `ok=false` |
| `STATE_SNAPSHOT` / `STATE_DELTA` / `MESSAGES_SNAPSHOT` / `RAW` | `card`（`ui_component="ag-ui/<事件名小写>"`） |
| `RUN_*` / `STEP_*` / `TEXT_MESSAGE_START|END` | **不落历史**（过程不是内容；计入返回的 `skipped`） |

反方向：`GET /{channel_id}/agui` 把历史投影回事件流（`TEXT_MESSAGE_START/CONTENT/END` 三段式 +
`TOOL_CALL_*` + `CUSTOM`），会说 AG-UI 的客户端不必读通道私有格式。
事件名依据 AG-UI 1.0 的八族（RUN/STEP/TEXT_MESSAGE/TOOL_CALL/STATE/MESSAGES_SNAPSHOT/RAW/CUSTOM），
**未发明新事件名**；无对应内置族的一律走 `CUSTOM`。

---

## 4. 能力层（Component as Tool）

- 通道行带两个清单：`capabilities`（声明，人可编辑）与 `backend_capabilities`（该实现**真的**支持，只读）。
  前端按 `backend_capabilities` 决定能做什么，按 `capabilities` 决定愿意开什么 —— 两者不一致时**取交集**。
- v0 真正据以行动的两个能力名（其余是给人看的标签）：
  - `component.invoke` —— 开了才允许调 invoke 端点；
  - `no_auto_history` —— 开了 `send` 变纯存档（对端自己管上下文）。
- `components[]` 形状：

```json
{"ui_component": "ag-ui/action-card", "name": "行动卡", "description": "…",
 "input_schema": {"type":"object","properties":{"choice":{"type":"string"}}}, "invoke": true}
```

- **`invoke=false` 的组件：可渲染、不可调用**（GET 清单里是灰的，POST 当场 409）。
  与 proposals 的 V1 边界同口径——不许给不可用能力出真按钮。
- v0 的 invoke 语义 = **结构化回投**：落 `tool_call(state=pending)` → 把
  `[component] <ui_component> <args json>` 发给该通道的后端 → 结果落 `tool_call(state=done|error)`。
  **不是**「远端渲染一个组件」——那需要组件产物通道，属 M2。

---

## 5. 会话层

### 5.1 位置

```
<仓库根>/data/memory/<channel_id>.jsonl        # 一行一信封，append-only
```

- 出参里的 `memory_path` 是这个**逻辑路径**（相对仓库根）；
  实际根目录由环境变量 `CHANNELS_MEMORY_DIR` 决定（测试/多实例用），
  真实绝对路径看 `GET /health` 的 `memory_root`。
- `data/` 已在 `.gitignore` 里（迁移 = 复制这个目录），历史文件**不进仓库**。

### 5.2 四条规矩

1. **append-only**：不改写、不重排某一行。要删只能删整个通道文件（`DELETE ?purge=true`）。
2. **`seq` 在事务里发号**（`channels_channel.last_seq`），文件只是投影 —— 数行数取号必撞号。
3. **坏行如实报告**：单行 JSON 坏了跳过并计入 `bad_lines`，绝不拖垮整段历史。
4. **删除默认保留文件**：`DELETE /{channel_id}` 只删注册行；同名通道重新注册即接上旧会话
   （「跨模型可携带」这条愿景的全部兑现点就在这里）。`?purge=true` 才连文件一起删。

---

## 6. API 清单（前缀 `/api/v1/channels`，全部需 Bearer JWT）

| 方法 | 路径 | 说明 |
|:--|:--|:--|
| GET | `/health` | 三层体检（注册表 / 会话层可写 / 出网白名单 + 可用 style）**不鉴权** |
| GET | `/manifest` | 模块清单（能力面/事件面）不鉴权 |
| GET | `` | 列表：`type/route/class/enabled/archived/q/limit/offset` → `{items,total,counts}` |
| POST | `` | 注册（201） |
| GET | `/{channel_id}` | 详情 |
| PATCH | `/{channel_id}` | 改（`null`=不改，`""`=清除 auth_ref/system_prompt） |
| DELETE | `/{channel_id}` | 删（204；`?purge=true` 连记忆文件） |
| GET | `/files` | 档案清单（arch 空间直接吃这个）：`{root,writable,files,registered}` |
| GET | `/probe` | 逐条握手探测（原型的「已鉴权 · N 通道 / 已握手 · N 邻居」） |
| GET | `/{channel_id}/messages` | 历史：`after/before/limit/order` |
| POST | `/{channel_id}/messages` | 发一条并等回复（201；失败 502/503 但消息已入历史） |
| POST | `/{channel_id}/messages/inbound` | 推入对端消息（201；`notify=false` 不刷未读） |
| POST | `/{channel_id}/agui` | 收一组 AG-UI 事件（201；增量合并） |
| GET | `/{channel_id}/agui` | 历史投影成 AG-UI 事件流 |
| POST | `/{channel_id}/read` | 清未读 |
| POST | `/{channel_id}/archive` `/restore` | 归档 / 恢复（`restore?keep=true` 顺手保留） |
| GET | `/{channel_id}/components` | 组件清单（含每项 `invoke` 真值） |
| POST | `/{channel_id}/components/invoke` | 调用组件（**组件名在请求体**，因其含斜杠） |
| GET | `/{channel_id}/memory` | 该通道文件体检 |
| GET | `/{channel_id}/probe` | 单条握手探测 |

14 条 `provides` 全部机械映射成 MCP 工具（`channels_message_send` 等），
零登记；本轮为此给 `modules/mcp/registry_adapter.py` 补了 6 个动词（见 §11 变更记录）。

---

## 7. 事件（`GET /api/v1/events/subscribe?topics=channels.*`）

| topic | 触发时机 | payload |
|:--|:--|:--|
| `channels.channel.created` | 注册成功 | `{channel_id,name,type,route,api_style,enabled}` |
| `channels.channel.updated` | 改配置 / 清未读 | `{channel_id,changed[],enabled,archived}` / `{channel_id,changed:["unread"],unread}` |
| `channels.channel.deleted` | 删除 | `{channel_id,purged_memory,file_removed}` |
| `channels.channel.archived` | 归档/恢复 | `{channel_id,archived,by}` |
| `channels.message.sent` | 人发出已落库 | `{channel_id,seq,delivered,direction:"out"}` |
| `channels.message.received` | 对方内容落库 | `{channel_id,seq,ok,kind,direction:"in",unread?}` |

★ 订阅侧是 fail-closed 的：只有写进 `manifest.emits` 的 topic 才发得出去，
发未声明的 topic 当场 `UndeclaredPublication`（有测试守着）。

---

## 8. 副屏接线（给 v3）

### 8.1 TS 类型

```ts
export type ChannelType = "local" | "provider" | "a2a" | "group";
export type ChannelRoute = "A" | "B" | "local";
export type ChannelClass = "resident" | "broadcast" | "ephemeral";
export type MessageKind = "text" | "card" | "tool_call" | "stream";

export interface MessageBody {
  from: string; ts: string; kind: MessageKind;
  payload: { text?: string; ui_component?: string; props?: Record<string, unknown>;
             name?: string; call_id?: string; args?: unknown; result?: unknown;
             state?: "pending" | "done" | "error"; meta?: Record<string, unknown> };
  mid: string;
}
export interface Envelope {
  channel_id: string; type: ChannelType; route: ChannelRoute;
  message: MessageBody; memory_path: string;
  seq: number; direction: "out" | "in"; ok: boolean; error: string | null;
}
export interface Channel {   // GET /api/v1/channels → items[]
  channel_id: string; name: string; type: ChannelType; route: ChannelRoute;
  route_impl: string; channel_class: ChannelClass;
  endpoint: string | null; model: string | null; api_style: string;
  auth_ref: string | null; auth_ready: boolean; auth_preview: string;
  capabilities: string[]; backend_capabilities: string[];
  components: Array<{ ui_component: string; name: string; description: string;
                     input_schema: Record<string, unknown>; invoke: boolean }>;
  enabled: boolean; archived: boolean; unread: number; last_seq: number;
  last_message_at: string | null; memory_path: string; memory_exists: boolean;
  note: string | null; created_at: string; updated_at: string;
}
```

### 8.2 与现有组件的对应

| v3 现有位置 | 接法 |
|:--|:--|
| `channels.tsx` 的 `Channel{id,name,type,enabled,unread}` | 直接映射 `Channel{channel_id→id, …}`；`type` 想显示短标签就取 `api_style` 或 `type` |
| 「未接入」灰标 | `enabled === false \|\| !memory_exists`（占位通道） |
| 未读徽标 / 唯一越狱权 | `unread`；打开该通道调 `POST /{id}/read` |
| 副屏消息流 | `GET /{id}/messages?limit=50` 首屏，之后 `?after=<last_seq>` 增量（**不要**整段重拉） |
| 实时增量 | `POST /events/ticket` 换票 → `EventSource("/api/v1/events/subscribe?ticket=…&topics=channels.message.*")`，收到再按 `after` 补拉 |
| 发送 | `POST /{id}/messages {text}`；425+ 的失败态：读 `replies`/problem `detail`，失败行会在历史里以 `ok=false` 出现 |
| 生成式卡片 | `message.kind==="card"` → 按 `payload.ui_component` 选渲染器，`payload.text` 是兜底（**没有渲染器也要有字**） |
| 通道列表「+ 添加通道」弹窗 | A 路线：填 `name/endpoint/model/auth_ref`；B 路线：填 `name/endpoint`（`a2a://` 或 `mcp://`）；C 路线按规范**不做** |
| 状态胶囊「已鉴权 · N 通道」 | `GET /probe` 的 `ok_count` / `fail_count` |
| arch 空间 | `GET /files` |

### 8.3 ⌘K / 搜索

`GET /channels?q=<子串>` 已覆盖名称、id、模型、端点、备注——与 v3 §5「搜索是第一公民」共用同一入口即可。

---

## 9. 状态码口径

| 码 | 什么时候 | detail 里会写什么 |
|:--|:--|:--|
| 422 | 类型/路线错配、非法 `channel_id`、未知 `api_style`、`config` 含未知键、端点不在出网白名单 | 缺哪个 + 合法取值 + 怎么放开 |
| 401 | 没带 token | — |
| 404 | 通道/组件不存在 | 已声明的组件清单 |
| 409 | `channel_id` 重复、广播通道被发、组件 `invoke=false` 被调 | 为什么 + 怎么改 |
| 503 | 通道停用、stub 未接入、local 路线要求只存档、会话层写不了 | 缺哪个配置 |
| 502 | 上游 4xx/5xx、连不上、返回不可解析 | 上游原始状态码 + 响应摘要（≤400 字） |

错误体一律 RFC7807 `application/problem+json`（含 `trace_id`）。

---

## 10. v0 明确没做（不是漏，是边界）

| 未做 | 现状 | 归期 |
|:--|:--|:--|
| C 路线（官方账号会话镜像） | 按 v3 §4 范围红线**默认不做**（ToS 风险） | 不在计划 |
| 上游真流式（SSE 直读 `stream:true`） | 只落最终一条 `text`；`kind=stream` 值域已保留 | M2 |
| Anthropic / Gemini 原生协议 | 走聚合网关的 OpenAI 兼容面 | M2（加一个类即可） |
| MCP `initialize` 会话握手 | 无状态单发 `tools/call` | M2 |
| 跨通道路由（@ 一下群发到多通道） | 未实现 | 待定 |
| 工具回执（把工具结果回投给上游续跑） | `tool_call` 落 `state=pending` 就停 | M2 |
| 通道级配额/计费/限次 | 无 | 待定 |
| `contracts/channel.schema.json` | **未建**：`contracts/**` 的所有权与 RFC 流程另有其人（见 `contracts/README.md`） | 待主人/云昔批准 |

---

## 11. 变更记录

| 版本 | 时间 | 变更 | 影响 |
|:--|:--|:--|:--|
| v0 | 2026-12-15 | v3 规范 §4 的形状示意 | — |
| **v0.1** | 2026-12-15 | 冻结：信封加 `seq/mid/direction/ok/error`；`route` 与 `route_impl` 拆两字段；定 `channel_class` 行为；定 `auth_ref` 与出网白名单；定 AG-UI 事件映射表；定状态码与失败入历史；新增 21 端点 + 6 topic | 前端可开始接线 |
| v0.1 | 2026-12-15 | **实测踩到的坑**：`provides` 的 `channels.channel.mark_read` 含下划线，被 `contracts/plugin.schema.json` 的 `^[a-z][a-z0-9-]*(\.[a-z0-9-]+)+$` 判非法 ⇒ 模块在 `discover_plugins()` 里**整条被踢出**（路由照挂、MCP 工具面与能力目录全没有它）。已改名 `channels.channel.mark-read`。 | 任何新模块写能力名都要过这条正则 |
| v0.1 | 2026-12-15 | `modules/mcp/registry_adapter.py` 补动词 `send/inbound/invoke/archive/restore/mark-read` → POST，并加入 `WRITE_VERBS`（要落审计）。此前这些动词的 provides 会被 `derive_tool` **静默丢弃**：AI 看得见能力声明、工具面上没有工具。 | 与 bidiu 11-21 补 `dispatch/report/approve` 同一类修复 |
