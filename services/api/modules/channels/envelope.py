"""消息层（契约 §2）+ 能力层的 AG-UI 映射 —— 统一信封的**唯一**实现点。

★ 为什么这个文件要独立存在
------------------------
信封是「本地 AI / 外部 Provider / 外部 Agent」三类来源**共享**的形状。
一旦各处自己拼 dict，形状就会在三个方向上各自漂移，前端要为每个通道写分支。
所以：**信封的构造、校验、序列化、以及和 AG-UI 事件的互转，只在这里做一遍。**

★ 与规范原文的关系（v0 → v0.1）
------------------------------
`docs/specs/workbench-v3-three-pane.md` §4 给的是**形状示意**（未定义分页、去重、
失败表达）。v0.1 在它之上**只加字段、不改不删字段**（加字段合法，见 contracts/README
「未批准前允许加字段」）：
  · `seq`       —— 通道内单调序号，历史分页与「读到哪里了」的唯一依据；
  · `mid`       —— 消息 id（uuid hex），前端去重 / React key 用，不参与排序；
  · `direction` —— `out`（人发出）/ `in`（对方发来），副屏左右分侧的唯一判据；
  · `ok`/`error`—— 失败也要**留在历史里**（否则 UI 只会「转圈然后什么都没有」）。
原示意里的 `channel_id / type / route / message{from,ts,kind,payload} / memory_path`
逐字保留。

★ AG-UI 事件名依据
-----------------
AG-UI（agentuserinterface）1.0 的八族事件：RUN_* / STEP_* / TEXT_MESSAGE_* /
TOOL_CALL_* / STATE_* / MESSAGES_SNAPSHOT / RAW / CUSTOM。本模块只映射它实际用到的子集，
未映射的一律走 `CUSTOM`（`payload.ui_component` 原样透传），**不发明事件名**。
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

# ───────────────────────── 枚举（契约的字面值） ─────────────────────────

#: 身份层：通道类型（规范原文的四类，一字未改）
CHANNEL_TYPES = ("local", "provider", "a2a", "group")
#: 接入层：A 路线（Provider 聚合）/ B 路线（MCP·A2A·AG-UI）/ local（本进程 AI）
ROUTES = ("A", "B", "local")
#: route → 实现层名字（规范里写在同一个字符串里，这里拆成两个字段好判）
ROUTE_IMPL = {
    "A": "provider_gateway",
    "B": "mcp_a2a_agui",
    "local": "local_loop",
}
IMPL_ROUTE = {v: k for k, v in ROUTE_IMPL.items()}
#: 通道三等公民（侧栏组织学纪律 4）
CHANNEL_CLASSES = ("resident", "broadcast", "ephemeral")
#: 消息层：内容形态
MESSAGE_KINDS = ("text", "card", "tool_call", "stream")
#: 方向
DIRECTIONS = ("out", "in")

#: channel_id 的合法形状：同时是文件名，所以必须文件系统安全 + 无路径分隔 + 无 `..`
CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def is_valid_channel_id(cid: str) -> bool:
    return bool(CHANNEL_ID_RE.fullmatch(cid or ""))


def now_iso() -> str:
    """带时区的 ISO8601（主人本地时区由 db 层负责；这里只保证**带偏移**）。"""
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def new_mid() -> str:
    return "m_" + uuid4().hex[:16]


# ───────────────────────── 信封本体 ─────────────────────────


class MessageBody(BaseModel):
    """信封里那条 `message`（规范原文的五字段 + `mid`）。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_: str = Field(
        alias="from",
        default="user",
        min_length=1,
        max_length=120,
        description="发送者显示名：人发出时固定 `user`，对方发来用通道名/agent 名",
    )
    ts: str = Field(
        default_factory=now_iso, description="ISO8601 带时区，如 2026-12-15T17:06:00+08:00"
    )
    kind: Literal["text", "card", "tool_call", "stream"] = Field(
        default="text",
        description="text=纯文本；card=生成式卡片（payload.ui_component）；tool_call=工具调用；stream=流式分片",
    )
    payload: dict[str, Any] = Field(
        default_factory=dict, description="按 kind 解释的内容体（见契约 §2.2）"
    )
    mid: str = Field(default_factory=new_mid, description="消息 id（去重用，不参与排序）")

    @classmethod
    def make(
        cls,
        sender: str,
        kind: str,
        payload: dict[str, Any],
        ts: str,
        mid: str,
    ) -> MessageBody:
        """具名构造入口（`from` 是 Python 关键字，直接写 kwarg 会被类型检查器拒）。

        ★ 走 model_validate 而不是 model_construct：契约里写的 min_length / 枚举
          要在构造这一层真的生效，否则「构造点」就成了绕过校验的后门。
        """
        return cls.model_validate(
            {"from": sender, "kind": kind, "payload": payload, "ts": ts, "mid": mid}
        )

    # `from` 是 Python 关键字，序列化时必须还原成别名
    def as_message_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, mode="json")


class Envelope(BaseModel):
    """统一消息信封：一行 jsonl = 一个 Envelope。"""

    model_config = ConfigDict(extra="forbid")

    channel_id: str = Field(description="通道 id（同时是记忆文件名）")
    type: Literal["local", "provider", "a2a", "group"] = Field(description="通道类型")
    route: Literal["A", "B", "local"] = Field(description="接入路线")
    message: MessageBody
    memory_path: str = Field(default="", description="该消息所在的文件层记忆路径（相对仓库根）")
    seq: int = Field(default=0, ge=0, description="通道内单调序号，历史分页游标")
    direction: Literal["out", "in"] = Field(default="out", description="out=人发出，in=对方发来")
    ok: bool = Field(default=True, description="false 表示这次往来失败（error 里有原因）")
    error: str | None = Field(
        default=None, max_length=2000, description="失败原因（人话，ok=true 时为空）"
    )

    def as_line_dict(self) -> dict[str, Any]:
        """落盘形状（message 还原成 `from` 别名，其余字段名即契约字段名）。"""
        return {
            "channel_id": self.channel_id,
            "type": self.type,
            "route": self.route,
            "message": self.message.as_message_dict(),
            "memory_path": self.memory_path,
            "seq": self.seq,
            "direction": self.direction,
            "ok": self.ok,
            "error": self.error,
        }

    def to_json_dict(self) -> dict[str, Any]:
        """HTTP 出参形状（与落盘同形——文件层就是真相源，不再另造一套字段名）。"""
        return self.as_line_dict()

    # ── 便捷读法 ──
    @property
    def text(self) -> str:
        return str(self.message.payload.get("text") or "")

    @property
    def is_error(self) -> bool:
        return not self.ok


# ───────────────────────── payload 形状（按 kind） ─────────────────────────

#: text / stream:      {"text": "...", "delta": bool, "done": bool, "meta": {...}}
#: card:              {"text": 兜底文本, "ui_component": "ag-ui/action-card", "props": {...}}
#: tool_call:         {"name", "call_id", "args", "result", "state": pending|done|error}


def text_payload(text: str, **extra: Any) -> dict[str, Any]:
    return {"text": text, **extra}


def card_payload(ui_component: str, props: dict[str, Any] | None = None, text: str = "") -> dict[str, Any]:
    return {"text": text, "ui_component": ui_component, "props": props or {}}


def build_envelope(
    *,
    channel_id: str,
    channel_type: str,
    route: str,
    sender: str,
    kind: str = "text",
    payload: dict[str, Any] | None = None,
    seq: int = 0,
    direction: str = "out",
    memory_path: str = "",
    ok: bool = True,
    error: str | None = None,
    ts: str | None = None,
    mid: str | None = None,
) -> Envelope:
    """构造信封的唯一入口（宁可这里啰嗦，也不要在别处手拼 dict）。

    ★ 越界的枚举值一律**收敛到默认档**而不是抛错：历史文件要能被任何版本的
      读取端读出来；读的时候宁可降级成 text/A，也不要把整段会话判死。
    """
    safe_kind: Literal["text", "card", "tool_call", "stream"] = cast(
        "Literal['text', 'card', 'tool_call', 'stream']", kind if kind in MESSAGE_KINDS else "text"
    )
    safe_type: Literal["local", "provider", "a2a", "group"] = cast(
        "Literal['local', 'provider', 'a2a', 'group']",
        channel_type if channel_type in CHANNEL_TYPES else "provider",
    )
    safe_route: Literal["A", "B", "local"] = cast(
        "Literal['A', 'B', 'local']", route if route in ROUTES else "A"
    )
    safe_dir: Literal["out", "in"] = cast(
        "Literal['out', 'in']", direction if direction in DIRECTIONS else "in"
    )
    body = MessageBody.make(
        sender=sender or "user",
        kind=safe_kind,
        payload=payload or {},
        ts=ts or now_iso(),
        mid=mid or new_mid(),
    )
    return Envelope(
        channel_id=channel_id,
        type=safe_type,
        route=safe_route,
        message=body,
        seq=seq,
        direction=safe_dir,
        memory_path=memory_path,
        ok=ok,
        error=error,
    )


def from_dict(obj: Any) -> Envelope | None:
    """从一行 dict 造信封：读侧的唯一入口（jsonl 与 HTTP 出参共用一套宽容规则）。

    ★ 宽容但不装干净：坏对象返回 None，由调用方**计数上报**（`bad_lines`），不静默。
    """
    if not isinstance(obj, dict):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    # 兼容三种 from 写法：`from`（契约）、`from_`（误用 pydantic 字段名）、缺失
    sender = msg.get("from") or msg.get("from_") or "unknown"
    kind = str(msg.get("kind") or "text")
    raw_payload = msg.get("payload")
    payload_obj: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    try:
        return Envelope(
            channel_id=str(obj.get("channel_id") or ""),
            type=cast(
                "Literal['local', 'provider', 'a2a', 'group']", str(obj.get("type") or "provider")
            ),
            route=cast("Literal['A', 'B', 'local']", str(obj.get("route") or "A")),
            memory_path=str(obj.get("memory_path") or ""),
            seq=int(obj.get("seq") or 0),
            direction=cast("Literal['out', 'in']", str(obj.get("direction") or "in")),
            ok=bool(obj.get("ok", True)),
            error=(str(obj["error"])[:2000] if obj.get("error") else None),
            message=MessageBody.make(
                sender=str(sender)[:120],
                ts=str(msg.get("ts") or now_iso()),
                kind=kind if kind in MESSAGE_KINDS else "text",
                payload=payload_obj,
                mid=str(msg.get("mid") or new_mid()),
            ),
        )
    except Exception:  # noqa: BLE001 - 单行坏数据不许拖垮整段历史
        return None


def parse_line(line: str) -> Envelope | None:
    """读一行 jsonl。**宽容但不装干净**：坏行返回 None 由调用方计数上报。"""
    import json

    raw = line.strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return from_dict(obj)


# ───────────────────────── AG-UI 互转（能力层 ⇄ 消息层） ─────────────────────────


def to_agui_events(env: Envelope, *, run_id: str | None = None) -> list[dict[str, Any]]:
    """一条信封 → 一段 AG-UI 事件流（前端按 AG-UI 渲染器消费，不必为通道写分支）。

    ★ 刻意不发 `RUN_STARTED`/`RUN_FINISHED` 的**假成功**语义：
      一次落库的历史消息没有「正在跑」的过程，只补 `MESSAGES_SNAPSHOT` 语义需要的
      文本三段式；运行过程（stream）由调用方在实时路径上自己包 RUN_* 事件。
    """
    rid = run_id or f"ch-{env.channel_id}-{env.seq}"
    mid = env.message.mid
    kind = env.message.kind
    payload = env.message.payload or {}
    out: list[dict[str, Any]] = []

    if kind in ("text", "stream"):
        text = str(payload.get("text") or "")
        out.append({"type": "TEXT_MESSAGE_START", "messageId": mid, "role": "assistant"})
        out.append({"type": "TEXT_MESSAGE_CONTENT", "messageId": mid, "delta": text})
        out.append({"type": "TEXT_MESSAGE_END", "messageId": mid})
    elif kind == "tool_call":
        call_id = str(payload.get("call_id") or mid)
        out.append(
            {
                "type": "TOOL_CALL_START",
                "toolCallId": call_id,
                "toolCallName": str(payload.get("name") or ""),
                "parentMessageId": mid,
            }
        )
        out.append(
            {
                "type": "TOOL_CALL_ARGS",
                "toolCallId": call_id,
                "delta": _dumps(payload.get("args") or {}),
            }
        )
        state = str(payload.get("state") or "done")
        if payload.get("result") is not None:
            out.append(
                {
                    "type": "TOOL_CALL_RESULT",
                    "toolCallId": call_id,
                    "content": _dumps(payload.get("result")),
                    "role": "tool",
                }
            )
        out.append({"type": "TOOL_CALL_END", "toolCallId": call_id})
        if state == "error":
            out.append({"type": "RUN_ERROR", "runId": rid, "message": str(payload.get(
                "error") or "tool failed")}
            )
    else:  # card：生成式微组件即工具产物，AG-UI 里没有对应内置族 ⇒ 走 CUSTOM
        out.append(
            {
                "type": "CUSTOM",
                "name": "channel.card",
                "value": {
                    "messageId": mid,
                    "ui_component": payload.get("ui_component"),
                    "props": payload.get("props") or {},
                    "text": payload.get("text") or "",
                },
            }
        )
    if env.is_error:
        out.append({"type": "RUN_ERROR", "runId": rid, "message": env.error or "channel error"})
    return out


def from_agui_event(event: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """一条 AG-UI 事件 → (kind, payload)；返回 None 表示该事件**不进历史**（过程事件）。

    ★ 过程事件（RUN_STARTED / STEP_* / TEXT_MESSAGE_START|END）不落库：
      落库会让历史里出现半句话；文本用 `*_CONTENT` 的 delta 累积，
      由调用方（service.agui_inbound）在同一次调用内**合并成一条**。
    """
    etype = str(event.get("type") or "").upper()
    if etype == "TEXT_MESSAGE_CONTENT":
        return "text", {"text": str(event.get("delta") or "")}
    if etype == "TEXT_MESSAGE_CHUNK":
        return "text", {"text": str(event.get("delta") or event.get("text") or "")}
    if etype in ("TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"):
        return "tool_call", {
            "name": event.get("toolCallName") or "",
            "call_id": event.get("toolCallId") or "",
            "args": event.get("delta") or event.get("args") or "",
            "result": event.get("content"),
            "state": "done",
        }
    if etype == "CUSTOM":
        raw_value = event.get("value")
        value: dict[str, Any] = raw_value if isinstance(raw_value, dict) else {}
        raw_props = value.get("props")
        return "card", {
            "text": str(value.get("text") or ""),
            "ui_component": str(value.get("ui_component") or event.get("name") or "ag-ui/custom"),
            "props": raw_props if isinstance(raw_props, dict) else value,
        }
    if etype == "RUN_ERROR":
        return "text", {"text": "", "error_event": True, "error": str(event.get(
            "message") or "run error")
        }
    if etype in ("STATE_SNAPSHOT", "STATE_DELTA", "MESSAGES_SNAPSHOT", "RAW"):
        return "card", {
            "text": "",
            "ui_component": f"ag-ui/{etype.lower()}",
            "props": {k: v for k, v in event.items() if k != "type"},
        }
    return None  # 生命周期/步骤事件：不落历史


def _dumps(value: Any) -> str:
    import json

    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)
