"""B 路线 · 协议接入（契约 §3.2）：MCP / A2A / AG-UI 三种「接身份」的形态。

★ 三条子路各自的 v0 边界（写清楚，别让人以为都通了）
------------------------------------------------
  a2a   **真往返**：JSON-RPC `SendMessage`（与本机 Hermes A2A 端点 9900/9901 实测同形状），
        `params.contextId = channel_id` ⇒ 对面对本通道保持一条连续会话。
  mcp   **真往返**：Streamable-HTTP MCP 的一次 `tools/call`（与 modules/mcp/external.py
        同口径：无状态单发 POST，Accept 同时收 json 与 SSE 分帧）。
        ⚠️ 需要 initialize 会话握手的上游 v0 不接，报 502 并把原因带回来。
  agui  **推入式**：AG-UI 是事件流协议，本模块**不主动问**，由对方向
        `POST /{channel_id}/agui` 推事件；因此它的 reply() 明确 503，
        而 `GET /{channel_id}/agui` 能把历史反投影成 AG-UI 事件流给前端。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import httpx

from core.errors import ServiceUnavailableError, ValidationError

from .base import (
    ChannelContext,
    Reply,
    UpstreamError,
    guard_outbound,
    open_client,
    resolve_secret,
    split_endpoint,
    to_https_url,
)
from .envelope import Envelope, from_agui_event

STYLE_A2A = "a2a"
STYLE_MCP = "mcp"
STYLE_AGUI = "agui"
B_STYLES = (STYLE_A2A, STYLE_MCP, STYLE_AGUI)

#: A2A 任务态 → 本模块的判读（未列出的态一律按「未知」报，不猜成功）
_A2A_DONE = {"completed", "input_required", "output_available"}
_A2A_FAILED = {"failed", "canceled", "rejected"}


def _headers(ctx: ChannelContext) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        # MCP Streamable HTTP 与部分 A2A 实现会回 SSE 分帧，两个都收下
        "Accept": "application/json, text/event-stream",
    }
    token = resolve_secret(ctx.auth_ref)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    extra = ctx.cfg("headers") or {}
    if isinstance(extra, dict):
        for k, v in extra.items():
            if str(k).lower() not in ("authorization", "host", "content-length"):
                headers[str(k)] = str(v)
    return headers


def _post_rpc(ctx: ChannelContext, url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """一次 JSON-RPC POST；把「连不上 / 答砸 / 答非 JSON」三档分清楚。"""
    try:
        with open_client(ctx.timeout()) as client:
            resp = client.post(url, json=payload, headers=_headers(ctx))
    except httpx.TimeoutException as exc:
        raise UpstreamError(f"对端超时（{ctx.timeout():.0f}s）：{url}") from exc
    except httpx.HTTPError as exc:
        raise UpstreamError(f"连不上对端：{url} · {type(exc).__name__}: {exc}") from exc
    if resp.status_code >= 400:
        raise UpstreamError(
            f"对端返回 {resp.status_code}：{_brief(resp.text)}",
            extra={"upstream_status": resp.status_code},
        )
    return _unwrap_framing(resp.text)


def _unwrap_framing(text: str) -> dict[str, Any]:
    """既是 JSON 就直接用；是 SSE 分帧（`data: {...}`）就取最后一个可解析帧。"""
    body = (text or "").strip()
    if not body:
        raise UpstreamError("对端返回空响应体")
    if body.startswith(("{", "[")):
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise UpstreamError(f"对端返回不是合法 JSON：{_brief(body)}") from exc
        return data if isinstance(data, dict) else {"result": data}
    last: dict[str, Any] | None = None
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except ValueError:
            continue
        if isinstance(obj, dict):
            last = obj
    if last is None:
        raise UpstreamError(f"对端返回既不是 JSON 也不是 SSE 分帧：{_brief(body)}")
    return last


def _brief(text: str, limit: int = 400) -> str:
    body = (text or "").strip().replace("\n", " ")
    return body[:limit] + ("…" if len(body) > limit else "")


def _history_text(history: Sequence[Envelope], limit: int) -> str:
    """把最近几轮压成一段可读上下文（A2A/MCP 的对端不一定能接结构化历史）。"""
    lines: list[str] = []
    for env in list(history)[-limit:]:
        if env.is_error:
            continue
        text = str((env.message.payload or {}).get("text") or "").strip()
        if not text:
            continue
        who = "人" if env.direction == "out" else (env.message.from_ or "对方")
        lines.append(f"{who}：{text}")
    return "\n".join(lines)


# ────────────────────────────── A2A ──────────────────────────────


class A2ABackend:
    """外部 Agent（A2A JSON-RPC）。"""

    impl = "mcp_a2a_agui"

    def capabilities(self) -> list[str]:
        return ["agent.a2a.send", "agent.a2a.probe"]

    def _url(self, ctx: ChannelContext) -> str:
        endpoint = (ctx.endpoint or "").strip()
        if not endpoint:
            raise ServiceUnavailableError(f"通道 {ctx.channel_id} 未填 endpoint（形如 http://127.0.0.1:9901/）")
        scheme, host, tail = split_endpoint(endpoint)
        if scheme in ("a2a", "agui", "mcp") and host:
            suffix = f"/{tail}" if tail else ""
            scheme = str(ctx.cfg("scheme", "http"))
            return to_https_url(endpoint, default_scheme=scheme) + suffix
        return guard_outbound(endpoint)

    def build_payload(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> dict[str, Any]:
        method = str(ctx.cfg("method", "SendMessage"))
        params: dict[str, Any] = {
            "message": {
                "role": "user",
                "parts": [{"text": text, "mediaType": "text/plain"}],
                "messageId": uuid.uuid4().hex,
            }
        }
        # ★ contextId = channel_id：B 路线接的是「有身份的邻居」，会话连续性由对端保持，
        #   本侧的 jsonl 只是镜像。不带 contextId 就等于每次问都是陌生人。
        params["contextId"] = ctx.channel_id
        if ctx.system_prompt:
            params["metadata"] = {"system": ctx.system_prompt}
        return {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        url = self._url(ctx)
        data = _post_rpc(ctx, url, self.build_payload(ctx, text, history))
        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            raise UpstreamError(
                f"对端 JSON-RPC 报错：{_brief(json.dumps(err, ensure_ascii=False)) or msg}"
            )
        result = data.get("result") if isinstance(data.get("result"), dict | list | str) else data
        return self._parse(result, ctx)

    def _parse(self, result: Any, ctx: ChannelContext) -> list[Reply]:
        if isinstance(result, str):
            return [Reply(kind="text", payload={"text": result})]
        if isinstance(result, list):  # 直接给了一组 parts
            return _from_parts(result, ctx)
        if not isinstance(result, dict):
            raise UpstreamError(f"无法解读的 result 类型：{type(result).__name__}")
        raw_task = result.get("task")
        task: dict[str, Any] = raw_task if isinstance(raw_task, dict) else result
        raw_status = task.get("status")
        status: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
        state = str(status.get("state") or "")
        replies: list[Reply] = []
        raw_artifacts = task.get("artifacts")
        for art in raw_artifacts if isinstance(raw_artifacts, list) else []:
            if isinstance(art, dict):
                replies.extend(_from_parts(art.get("parts") or [], ctx))
        if not replies:  # 没有产物就看 status.message（要求补输入时也走这里）
            raw_msg = status.get("message")
            msg = raw_msg if isinstance(raw_msg, dict) else {}
            replies.extend(_from_parts(msg.get("parts") or [], ctx))
        if state in _A2A_FAILED:
            for r in replies:
                r.ok = False
                r.error = r.error or f"对端任务态 {state}"
        elif state and state not in _A2A_DONE:
            for r in replies:
                r.payload.setdefault("meta", {})["a2a_state"] = state
        for r in replies:
            r.payload.setdefault("meta", {})["a2a_state"] = state or "unknown"
        if not replies:
            return [
                Reply(
                    kind="text",
                    payload={
                        "text": "",
                        "meta": {"a2a_state": state or "unknown", "raw_keys": list(task)[:12]},
                    },
                    ok=bool(state in _A2A_DONE),
                    error=None if state in _A2A_DONE else f"对端没有返回可读文本（state={state or '未知'}）",
                )
            ]
        return replies

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        """握手：先试 `GetAgentCard`（A2A 标准发现），退化再试 `tasks/list`。"""
        url = self._url(ctx)
        for method in ("GetAgentCard", "agent/getCard", "tasks/list"):
            payload: dict[str, Any] = {
                "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": {}
            }
            try:
                data = _post_rpc(ctx, url, payload)
            except (UpstreamError, ServiceUnavailableError) as exc:
                detail = getattr(exc, "detail", str(exc))
                if "连不上" in detail or "超时" in detail:
                    return {"reachable": False, "reason": detail, "url": url, "method": method}
                continue
            if data.get("error"):
                continue
            result = data.get("result")
            card = result if isinstance(result, dict) else {}
            return {
                "reachable": True,
                "reason": "",
                "url": url,
                "method": method,
                "agent_name": card.get("name") or card.get("displayName"),
                "skills": [
                    s.get("id") or s.get("name")
                    for s in (card.get("skills") or [])
                    if isinstance(s, dict)
                ][:20],
            }
        return {
            "reachable": True,
            "reason": "端点可达，但未取到 agent card（可能只实现了 SendMessage）",
            "url": url
        }


def _from_parts(parts: Any, ctx: ChannelContext) -> list[Reply]:
    out: list[Reply] = []
    if not isinstance(parts, list):
        return out
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            out.append(
                Reply(
                    kind="text",
                    payload={"text": text, "media_type": part.get("mediaType") or "text/plain"},
                )
            )
        elif part.get("data") is not None:
            out.append(
                Reply(
                    kind="card",
                    payload={
                        "text": "",
                        "ui_component": str(part.get("ui_component") or "ag-ui/raw-json"),
                        "props": (
                            part.get("data")
                            if isinstance(part.get("data"), dict)
                            else {"value": part.get("data")}
                        ),
                    },
                )
            )
    if out:
        for r in out:
            r.sender = r.sender or ctx.name
    return out


# ────────────────────────────── MCP ──────────────────────────────


class MCPBackend:
    """外部 MCP 服务：把一条消息喂给一个工具，把工具输出接回信封。"""

    impl = "mcp_a2a_agui"

    def capabilities(self) -> list[str]:
        return ["agent.mcp.tool_call", "agent.mcp.probe"]

    def _url(self, ctx: ChannelContext) -> str:
        endpoint = (ctx.endpoint or "").strip()
        if not endpoint:
            raise ServiceUnavailableError(
                f"通道 {ctx.channel_id} 未填 endpoint（形如 mcp://host/mcp 或 https://host/mcp）"
            )
        scheme, host, tail = split_endpoint(endpoint)
        if scheme == "mcp" and host:
            base = str(ctx.cfg("url", "")).strip()
            if base:
                return guard_outbound(base)
            return f"{ctx.cfg('scheme', 'http')}://{host}/{tail}".rstrip("/")
        return guard_outbound(endpoint)

    def build_payload(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> dict[str, Any]:
        tool = str(ctx.cfg("tool") or ctx.model or "").strip()
        if not tool:
            raise ServiceUnavailableError(
                f"通道 {ctx.channel_id} 未指定 MCP 工具名（config.tool，或把 endpoint 写成 mcp://host/mcp/<tool>）"
            )
        arg_key = str(ctx.cfg("arg_key", "message"))
        arguments = {arg_key: text}
        carry = int(ctx.cfg("history_window", 0) or 0)
        if carry > 0:
            arguments["context"] = _history_text(history, carry)
        extra = ctx.cfg("args") or {}
        if isinstance(extra, dict):
            arguments.update(extra)
        return {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        scheme, host, tail = split_endpoint((ctx.endpoint or "").strip())
        tool = str(ctx.cfg("tool") or ctx.model or "").strip()
        if scheme == "mcp" and host and not tail and not tool:
            raise ValidationError(
                "mcp:// 端点要指到工具：mcp://<host>/<path>/<tool> 或写 config.tool"
            )
        url = self._url(ctx)
        data = _post_rpc(ctx, url, self.build_payload(ctx, text, history))
        if data.get("error"):
            raise UpstreamError(
                f"MCP 报错：{_brief(json.dumps(data['error'], ensure_ascii=False))}"
            )
        result = data.get("result")
        if not isinstance(result, dict):
            raise UpstreamError(
                f"MCP result 形状意外：{_brief(json.dumps(result, ensure_ascii=False))}"
            )
        if result.get("isError"):
            return [
                Reply(
                    kind="tool_call",
                    payload={
                        "name": str(ctx.cfg("tool") or ""),
                        "state": "error",
                        "result": result.get("content"),
                    },
                    ok=False,
                    error=_brief(json.dumps(result.get("content"), ensure_ascii=False)),
                )
            ]
        chunks: list[str] = []
        others: list[Any] = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                chunks.append(str(item["text"]))
            else:
                others.append(item)
        text_out = "\n".join(chunks).strip()
        if not text_out and others:
            return [
                Reply(
                    kind="card",
                    payload={
                        "text": "",
                        "ui_component": "ag-ui/mcp-content",
                        "props": {"content": others},
                    },
                )
            ]
        return [
            Reply(
                kind="text",
                payload={
                    "text": text_out,
                    "meta": {
                        "tool": str(ctx.cfg("tool") or ""),
                        "structured": bool(result.get("structuredContent")),
                    },
                },
            )
        ]

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        url = self._url(ctx)
        try:
            params = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/list", "params": {
                }
            }
            data = _post_rpc(ctx, url, params)
        except (UpstreamError, ServiceUnavailableError) as exc:
            return {"reachable": False, "reason": getattr(exc, "detail", str(exc)), "url": url}
        result = data.get("result") or {}
        tools = result.get("tools") if isinstance(result, dict) else None
        names = [str(t.get("name")) for t in (tools or []) if isinstance(t, dict) and t.get("name")]
        return {
            "reachable": bool(data.get("result")),
            "reason": "",
            "url": url,
            "tools": names[:60],
            "tool_count": len(names),
        }


# ────────────────────────────── AG-UI ──────────────────────────────


class AGUIBackend:
    """AG-UI 通道：推入式。本模块不主动发问，只负责接收、投影与存档。"""

    impl = "mcp_a2a_agui"

    def capabilities(self) -> list[str]:
        return ["agent.agui.inbound", "agent.agui.project_out"]

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        raise ServiceUnavailableError(
            f"通道 {ctx.channel_id} 是 AG-UI 推入式通道：本侧不发问。"
            f"对端请把事件 POST 到 /api/v1/channels/{ctx.channel_id}/agui。"
        )

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        return {"reachable": True, "reason": "", "mode": "inbound-only"}


#: style 名 → 单例
_B_BACKENDS: dict[str, Any] = {
    STYLE_A2A: A2ABackend(),
    STYLE_MCP: MCPBackend(),
    STYLE_AGUI: AGUIBackend(),
}


def pick_route_b(style: str) -> Any:
    """B 路线子路选择器。空 style 默认 a2a（最常见的「邻居」形态）。"""
    key = (style or "").strip().lower() or STYLE_A2A
    if key not in _B_BACKENDS:
        raise ValidationError(
            f"未知 api_style：{style!r}。B 路线当前支持 {', '.join(B_STYLES)}"
            "（A 路线请写 openai / echo / stub）"
        )
    return _B_BACKENDS[key]


def style_from_endpoint(endpoint: str | None) -> str:
    """没显式写 api_style 时，从端点前缀推 B 路线子路（显式值优先）。"""
    scheme, _, _ = split_endpoint((endpoint or "").strip())
    return scheme if scheme in B_STYLES else STYLE_A2A


def agui_events_from_envs(envs: Sequence[Envelope], *, thread_id: str = "") -> list[dict[str, Any]]:
    """把历史投影成一段 AG-UI 事件流（AG-UI 客户端可直接喂自己的 reducer）。"""
    events: list[dict[str, Any]] = [
        {"type": "RUN_STARTED", "threadId": thread_id, "runId": f"run-{thread_id or 'ch'}"}
    ]
    for env in envs:
        if env.direction == "out":
            events.append({
                "type": "RUN_STARTED", "threadId": thread_id, "runId": f"user-{env.seq}"}
            )
            events.append({
                "type": "TEXT_MESSAGE_START", "messageId": env.message.mid, "role": "user"}
            )
            events.append(
                {"type": "TEXT_MESSAGE_CONTENT", "messageId": env.message.mid, "delta": env.text}
            )
            events.append({"type": "TEXT_MESSAGE_END", "messageId": env.message.mid})
            continue
        for ev in agui_map(env):
            events.append(ev)
    events.append({
        "type": "RUN_FINISHED", "threadId": thread_id, "runId": f"run-{thread_id or 'ch'}"}
    )
    return events


def agui_map(env: Envelope) -> list[dict[str, Any]]:
    from .envelope import to_agui_events  # 局部导入：避免模块顶层循环依赖

    return to_agui_events(env)


def merge_agui_events(events: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """一组入站 AG-UI 事件 → 可落库的 (kind, payload) 列表。

    ★ 两处合并，理由相同：
      · 文本增量（TEXT_MESSAGE_CONTENT / _CHUNK）同段合并成**一条**——
        一次回答可能有几十个帧，逐帧落库会让 jsonl 变垃圾场、副屏出现几十条气泡；
      · 工具调用序列（START → ARGS* → [RESULT] → END）合并成**一条**——
        拆开存会得到三条互相依存的碎片，重放时必须再拼一次，不如落库时就拼好。
    ★ 生命周期/步骤事件（RUN_STARTED、STEP_*）不落历史：它们描述的是过程，不是内容。
    """
    merged: list[list[Any]] = []  # [kind, payload]
    open_tools: dict[str, int] = {}

    def _touch_args(index: int, delta: str) -> None:
        payload = merged[index][1]
        payload["args"] = str(payload.get("args") or "") + delta

    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "").upper()
        if etype.startswith("TOOL_CALL_"):
            cid = str(ev.get("toolCallId") or "")
            key = cid or f"anon-{len(merged)}"
            if etype == "TOOL_CALL_START":
                merged.append([
                    "tool_call",
                    {"name": str(ev.get("toolCallName") or ""), "call_id": cid,
                     "args": "", "result": None, "state": "pending"},
                ])
                open_tools[key] = len(merged) - 1
            elif key in open_tools:
                index = open_tools[key]
                if etype == "TOOL_CALL_ARGS":
                    _touch_args(index, str(ev.get("delta") or ""))
                elif etype == "TOOL_CALL_RESULT":
                    merged[index][1]["result"] = ev.get("content")
                elif etype == "TOOL_CALL_END":
                    merged[index][1]["state"] = "done"
            else:  # 只收到中段（缺 START）：不丢内容，单独成条并标注
                merged.append([
                    "tool_call",
                    {"name": str(ev.get("toolCallName") or ""), "call_id": cid,
                     "args": str(ev.get("delta") or ""), "result": ev.get("content"),
                     "state": "done", "orphan": True},
                ])
            continue

        mapped = from_agui_event(ev)
        if mapped is None:
            continue
        kind, payload = mapped
        if kind == "text" and payload.get("error_event"):
            merged.append(["text", {"text": "", "error": str(payload.get("error") or "run error")}])
            continue
        if (
            kind == "text"
            and payload.get("text")
            and merged
            and merged[-1][0] == "text"
            and merged[-1][1].get("text") is not None
            and "error" not in merged[-1][1]
        ):
            merged[-1][1]["text"] = str(merged[-1][1].get("text") or "") + str(payload.get(
                "text") or ""
            )
            continue
        merged.append([kind, dict(payload)])

    out: list[tuple[str, dict[str, Any]]] = []
    for kind, payload in merged:
        if kind == "tool_call" and isinstance(payload.get("args"), str):
            raw = payload["args"].strip()
            if raw.startswith("{"):
                try:
                    payload["args"] = json.loads(raw)
                except ValueError:
                    payload["args"] = {"_raw": raw}
        out.append((kind, payload))
    return out
