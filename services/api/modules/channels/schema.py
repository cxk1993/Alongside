"""出入参形状（HTTP 契约）。

★ 出参直接返回资源本身，不包 `{code,data}`（全项目统一）。
★ 时间字段带时区 ISO8601（`db.base.TimestampTZ`：库里 UTC，读出转主人本地）。
★ **每个 Field 都要有 description**：`tools/check_api_docs.py` 数的是「参数有没有解释」，
  而这些描述会经 MCP 桥进 inputSchema —— AI 全靠它认字段。漏一个描述就是给未来的调用方挖坑。
★ 密钥只进不出：入参收 `auth_ref`（引用），出参给 `auth_ready` / `auth_preview`（末四位掩码）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .envelope import Envelope

# ─────────────────────────── 通道（身份层 + 接入层） ───────────────────────────

TypeLit = Literal["local", "provider", "a2a", "group"]
RouteLit = Literal["A", "B", "local"]
ClassLit = Literal["resident", "broadcast", "ephemeral"]


class ChannelCreate(BaseModel):
    """注册一条通道。`type` 决定默认路线，`api_style` 决定用哪个后端实现。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1, max_length=120, description="显示名（副屏通道列表与头像首字用它）"
    )
    type: TypeLit = Field(
        default="provider",
        description="通道类型：local=本进程 AI；provider=外部大模型 API（A 路线）；a2a=外部 Agent（B 路线）；group=多方汇聚",
    )
    channel_id: str | None = Field(
        default=None,
        max_length=64,
        description="自定义 channel_id（^[a-z0-9][a-z0-9_-]{0,63}$，同时是记忆文件名）；留空则按名称自动生成",
    )
    route: RouteLit | None = Field(
        default=None, description="接入路线；留空按 type 推导（provider→A，a2a/group→B，local→local）"
    )
    channel_class: ClassLit = Field(
        default="resident",
        description="通道三等公民：resident=常驻对话，broadcast=广播订阅（只收不发），ephemeral=临时会话（过期自动归档）",
    )
    endpoint: str | None = Field(
        default=None,
        max_length=500,
        description="接入端点：A 路线填 OpenAI 兼容 base_url（如 http://127.0.0.1:3000/v1）；"
        "B 路线填 a2a://host/ 或 mcp://host/mcp/tool",
    )
    model: str | None = Field(
        default=None,
        max_length=120,
        description="A 路线的模型名（网关按它路由）；MCP 通道可复用为工具名"
    )
    api_style: str | None = Field(
        default=None,
        max_length=32,
        description="后端实现选择：A=openai|echo|stub，B=a2a|mcp|agui；留空按 type 与 endpoint 推导",
    )
    auth_ref: str | None = Field(
        default=None,
        max_length=200,
        description="密钥引用（**不是密钥本身**）：`env:VAR_NAME` 或裸变量名，值只从环境变量/.env 读",
    )
    system_prompt: str | None = Field(
        default=None,
        max_length=8000,
        description="系统提示（A 路线每次带上；B 路线作为 metadata.system 传给对端）",
    )
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="后端私有配置白名单键：timeout/temperature/top_p/max_tokens/stop/history_window/"
        "ttl_minutes/keep/headers/tools/tool/arg_key/args/method/scheme/url；未知键当场 422（不静默吞）",
    )
    capabilities: list[str] = Field(
        default_factory=list, max_length=40, description="能力清单（Component as Tool 的开关与副屏动态渲染依据）"
    )
    components: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=40,
        description="该通道提供的生成式微组件声明：[{ui_component,name,description,input_schema,invoke}]",
    )
    enabled: bool = Field(
        default=True, description="是否启用：停用后通道仍在列表里（标「未接入」），但 send 直接 503"
    )
    note: str | None = Field(
        default=None, max_length=1000, description="备注（给未来的自己看：为什么建、给谁用）"
    )


class ChannelUpdate(BaseModel):
    """改通道。**整组替换**语义：capabilities / components / config 传了就全覆盖。"""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120, description="改显示名")
    type: TypeLit | None = Field(default=None, description="改类型（会同步重推 route/route_impl）")
    channel_class: ClassLit | None = Field(default=None, description="改常驻/广播/临时")
    endpoint: str | None = Field(default=None, max_length=500, description="改接入端点")
    model: str | None = Field(default=None, max_length=120, description="改模型名/工具名")
    api_style: str | None = Field(
        default=None, max_length=32, description="改后端实现（openai/echo/stub 或 a2a/mcp/agui）"
    )
    auth_ref: str | None = Field(
        default=None, max_length=200, description="改密钥引用（传空串=清除引用，值本来就不落库）"
    )
    system_prompt: str | None = Field(
        default=None, max_length=8000, description="改系统提示（传空串=清除）"
    )
    config: dict[str, Any] | None = Field(default=None, description="整组替换后端私有配置")
    capabilities: list[str] | None = Field(
        default=None, max_length=40, description="整组替换能力清单"
    )
    components: list[dict[str, Any]] | None = Field(
        default=None, max_length=40, description="整组替换生成式组件声明"
    )
    enabled: bool | None = Field(default=None, description="启用/停用")
    archived: bool | None = Field(
        default=None, description="手动归档/取消归档（临时通道的自动归档走同一字段）"
    )
    note: str | None = Field(default=None, max_length=1000, description="改备注")


class ChannelOut(BaseModel):
    """通道出参（永不含密钥值）。"""

    channel_id: str = Field(description="通道 id（= 记忆文件名，前端 key）")
    name: str = Field(description="显示名")
    type: TypeLit = Field(description="local | provider | a2a | group")
    route: RouteLit = Field(description="A=Provider 聚合 / B=MCP·A2A·AG-UI / local=本进程")
    route_impl: str = Field(description="路线实现名：provider_gateway | mcp_a2a_agui | local_loop")
    channel_class: ClassLit = Field(description="resident | broadcast | ephemeral")
    endpoint: str | None = Field(default=None, description="接入端点（不含密钥）")
    model: str | None = Field(default=None, description="模型名或 MCP 工具名")
    api_style: str = Field(description="后端实现短名（openai/echo/stub/a2a/mcp/agui）")
    auth_ref: str | None = Field(default=None, description="密钥引用（原样回显，便于核对填没填错）")
    auth_ready: bool = Field(description="引用是否解析到了真值（前端据此亮绿灯；**不透露值**）")
    auth_preview: str = Field(
        default="", description="解析到值时的末四位掩码，如 ••••ab12；未配则空串"
    )
    system_prompt: str | None = Field(default=None, description="系统提示")
    config: dict[str, Any] = Field(default_factory=dict, description="后端私有配置")
    capabilities: list[str] = Field(
        default_factory=list, description="能力清单（声明 ∧ 后端真支持）"
    )
    backend_capabilities: list[str] = Field(
        default_factory=list, description="后端实现**真的**支持的能力（未接上游时为空）"
    )
    components: list[dict[str, Any]] = Field(default_factory=list, description="生成式微组件声明")
    enabled: bool = Field(description="是否启用")
    archived: bool = Field(
        description="是否已归档（归档后不在默认列表，需 archived=true 才查得到）"
    )
    unread: int = Field(
        description="未读条数（= 侧栏徽标；inbound 才累加，send 的即时回复不计未读）"
    )
    last_seq: int = Field(description="已分配的最后一个 seq（增量轮询的游标上界）")
    last_message_at: datetime | None = Field(default=None, description="最后一条消息时间（带时区）")
    memory_path: str = Field(description="文件层记忆路径（相对仓库根，posix）")
    memory_exists: bool = Field(description="记忆文件是否已存在（False = 还没说过话）")
    note: str | None = Field(default=None, description="备注")
    created_at: datetime
    updated_at: datetime


class ChannelListOut(BaseModel):
    items: list[ChannelOut] = Field(
        description="通道列表（按 last_message_at 空值后置、再按名称排）"
    )
    total: int = Field(description="本次过滤命中数")
    counts: dict[str, Any] = Field(
        description="统计：by_type / by_route（嵌套计数）+ unread_total / archived / enabled"
    )


# ─────────────────────────── 消息层 ───────────────────────────


class MessageSendIn(BaseModel):
    """人往通道里发一条。"""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20000, description="消息正文（人话）")
    kind: Literal["text", "card", "tool_call", "stream"] = Field(
        default="text", description="内容形态；一般填 text，卡片由后端产出"
    )
    payload: dict[str, Any] | None = Field(
        default=None, description="kind 非 text 时的内容体（会并到 payload 顶层）"
    )
    deliver: bool | None = Field(
        default=None,
        description="是否真投递给上游。留空=按通道推断（local/stub/广播型只存不发）；"
        "false=只写进文件层记忆（本地 AI 的历史由前端自己回灌时用）",
    )
    history_window: int | None = Field(
        default=None, ge=0, le=50, description="本次带给上游的历史条数（覆盖通道 config.history_window）"
    )


class SendOut(BaseModel):
    """一发一收的结果（失败也会**把消息留在历史里**，不是凭空消失）。"""

    channel_id: str = Field(description="通道 id")
    sent: Envelope = Field(description="人发出的那条（已落库，含 seq）")
    replies: list[Envelope] = Field(
        default_factory=list, description="对方的回复（0..n 条；失败时是一条 ok=false 的信封）"
    )
    delivered: bool = Field(description="是否真打了上游（false=只存档没投递）")
    last_seq: int = Field(description="本次分配到的最大 seq，前端可直接用作下次 after 游标")


class MessageInboundIn(BaseModel):
    """对端（B 路线 agent / 群 / 人工补录）往通道里推进来的一条。"""

    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(
        default=None, max_length=20000, description="纯文本内容（与 payload 二选一即可）"
    )
    kind: Literal["text", "card", "tool_call", "stream"] = Field(
        default="text", description="内容形态"
    )
    payload: dict[str, Any] | None = Field(
        default=None, description="kind=card/tool_call 时的内容体"
    )
    sender: str | None = Field(
        default=None, max_length=120, description="发送者显示名；留空用通道名"
    )
    ts: str | None = Field(
        default=None, max_length=40, description="对端自己的时间戳（ISO8601）；留空取服务端当前时间"
    )
    ok: bool = Field(default=True, description="对端明确报失败时传 false（会带着 error 一起入档）")
    error: str | None = Field(
        default=None, max_length=2000, description="失败原因（ok=false 时给人看的那句话）"
    )
    notify: bool = Field(
        default=True, description="是否累加未读并广播事件（批量补录历史时传 false）"
    )


class HistoryOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    items: list[Envelope] = Field(description="信封列表（与 jsonl 行同形）")
    count: int = Field(description="本次返回条数")
    matched: int = Field(description="满足游标条件的总条数（分页判断用）")
    next_after: int | None = Field(default=None, description="本批最大 seq（下次 ?after= 它）")
    next_before: int | None = Field(default=None, description="本批最小 seq（向上翻 ?before= 它）")
    bad_lines: int = Field(description="跳过的坏行数（>0 说明记忆文件被改坏过，**如实报告**）")


class AguiInboundIn(BaseModel):
    """AG-UI 事件推入（B 路线的 agui 子路）。"""

    model_config = ConfigDict(extra="forbid")

    events: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=400,
        description="AG-UI 事件数组（TEXT_MESSAGE_CONTENT / TOOL_CALL_* / CUSTOM / STATE_* …）；同段文本增量会合并成一条",
    )
    event: dict[str, Any] | None = Field(
        default=None, description="只推一条事件时的简写（与 events 二选一）"
    )
    thread_id: str | None = Field(
        default=None, max_length=120, description="对端的 run/thread 标识（进 payload.meta 便于回溯）"
    )
    sender: str | None = Field(
        default=None, max_length=120, description="发送者显示名；留空用通道名"
    )


class AguiOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    accepted: int = Field(description="收到多少条事件")
    stored: list[Envelope] = Field(
        default_factory=list, description="实际落库的信封（已合并同段增量）"
    )
    skipped: int = Field(description="被忽略的过程事件条数（RUN_STARTED/STEP_* 等不落历史）")
    last_seq: int = Field(description="本次分配到的最大 seq")


# ─────────────────────────── 能力层（Component as Tool） ───────────────────────────


class ComponentOut(BaseModel):
    ui_component: str = Field(description="组件标识，如 ag-ui/action-card")
    name: str = Field(default="", description="人话名字")
    description: str = Field(default="", description="它是干什么的")
    input_schema: dict[str, Any] = Field(
        default_factory=dict, description="调用参数形状（JSON Schema 子集）"
    )
    invoke: bool = Field(
        default=False, description="是否真的可被本后端调用（false=只能由前端渲染，不许出假按钮）"
    )


class ComponentListOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    items: list[ComponentOut] = Field(description="组件清单")
    invokable: bool = Field(
        description="本通道是否具备 component.invoke 能力（false 时 invoke 端点必然 501）"
    )


class ComponentInvokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ui_component: str = Field(
        min_length=1,
        max_length=160,
        description="组件标识，如 ag-ui/action-card（★ 走请求体而不是路径段：这类 id 含斜杠，"
        "放进 URL 会被路径参数截断，编码后又不利于 MCP/AI 直接调用）",
    )
    args: dict[str, Any] = Field(
        default_factory=dict, description="按组件 input_schema 填的参数；可空对象"
    )


class ComponentInvokeOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    ui_component: str = Field(description="被调用的组件")
    result: dict[str, Any] = Field(default_factory=dict, description="后端返回的结构化结果")
    envelopes: list[Envelope] = Field(default_factory=list, description="本次调用落进历史的信封")


# ─────────────────────────── 会话层 / 自检 ───────────────────────────


class MemoryStatsOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    memory_path: str = Field(description="相对仓库根的文件路径")
    exists: bool = Field(description="文件是否存在")
    lines: int = Field(description="总行数")
    good_lines: int = Field(description="可解析为信封的行数")
    bad_lines: int = Field(description="跳过的坏行数")
    bytes: int = Field(description="文件字节数")
    mtime: str | None = Field(default=None, description="最后写入时间（带时区）")


class MemoryFilesOut(BaseModel):
    root: str = Field(description="记忆根目录（绝对路径，排障用）")
    writable: bool = Field(description="能否创建/写入/删除（会话层自检结果）")
    reason: str = Field(default="", description="不可写时的人话原因")
    files: list[dict[str, Any]] = Field(description="目录里的 *.jsonl（arch 空间的档案清单）")
    registered: int = Field(description="其中有多少条对应已注册通道（其余是孤儿文件，如实列出）")


class ArchiveOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    archived: bool = Field(description="归档后的状态")
    kept: bool = Field(description="是否被手动保留（ephemeral 通道 keep=true 时不再自动归档）")
    ttl_minutes: int | None = Field(
        default=None, description="自动归档时限（分钟；非 ephemeral 通道为空）"
    )
    reason: str = Field(description="为什么是这个结果（含「谁触发的」）")


class ProbeOut(BaseModel):
    channel_id: str = Field(description="通道 id")
    name: str = Field(description="通道显示名")
    type: TypeLit = Field(description="通道类型")
    route: RouteLit = Field(description="接入路线")
    api_style: str = Field(description="后端实现短名")
    reachable: bool = Field(description="探到了没有")
    reason: str = Field(default="", description="探不到时的人话原因（含怎么修的线索）")
    detail: dict[str, Any] = Field(
        default_factory=dict, description="上游给的额外信息（models / tools / agent_name…）"
    )


class ProbeAllOut(BaseModel):
    items: list[ProbeOut] = Field(description="逐条探测结果（并发不做，串行即可：数量是个位数）")
    ok_count: int = Field(description="可达条数")
    fail_count: int = Field(description="不可达条数")


class HealthOut(BaseModel):
    ok: bool = Field(description="模块本体是否可用（注册表 + 会话层都正常才 true）")
    channels_total: int = Field(description="注册通道数（含归档）")
    by_type: dict[str, int] = Field(description="按类型计数")
    by_route: dict[str, int] = Field(description="按路线计数")
    unread_total: int = Field(description="全部通道未读合计")
    memory_root: str = Field(description="文件层记忆根目录")
    memory_writable: bool = Field(description="会话层自检是否通过")
    memory_reason: str = Field(default="", description="自检失败原因")
    net_allow_hosts: list[str] = Field(description="当前出网白名单（* 表示已放开全网）")
    api_styles: dict[str, list[str]] = Field(description="A/B 两条路线各自支持的 api_style 取值")
    dev_only_styles: list[str] = Field(
        description="只用于联调、不该出现在生产里的 style（如 echo）"
    )
