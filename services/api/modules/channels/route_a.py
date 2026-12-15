"""A 路线 · Provider 聚合（契约 §3.1）：把「一个 OpenAI 兼容的 chat/completions 端点」
接成一条通道。

★ 为什么 v0 只做 OpenAI 兼容
------------------------
Alongside 的 A 路线现实形态是 **one-api / model-gateway 一类的聚合网关**
（`docs/specs/workbench-v3-three-pane.md` §4 与原型里的「A 路线网关（one-api）」），
它们对外统一暴露 OpenAI 形状；`/v1/chat/completions` 一种形状就覆盖了
DeepSeek / Gemini / Claude 的转发面。为每家原生协议各写一个后端，在 v0 是**负资产**：
真接一家、验一家，验不动的就是债。⇒ Anthropic 原生 / Gemini 原生留到 M2，
且新增一个 style 只需在这里加一个类并登记进 `STYLES`。

★ 三种 style（`STYLES` 是唯一真相）
--------------------------------
  openai  真出网（过 base.guard_outbound）
  echo    不出网，回显最后一句 —— 给前端联调与自动化测试用，**在 /health 里明说**
  stub    不出网，永远 503「未配置」 —— 占位通道（注册了但没填端点）的诚实形态
"""
from __future__ import annotations

import json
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
    to_https_url,
)
from .envelope import Envelope

#: api_style → 后端类名（service 与 /health 都从这里取，不各写一份）
STYLE_OPENAI = "openai"
STYLE_ECHO = "echo"
STYLE_STUB = "stub"
STYLES = (STYLE_OPENAI, STYLE_ECHO, STYLE_STUB)


def _history_messages(history: Sequence[Envelope], limit: int) -> list[dict[str, Any]]:
    """把文件层历史压成 chat/completions 的 messages（跳过失败行与空文本）。"""
    msgs: list[dict[str, Any]] = []
    for env in list(history)[-limit:]:
        if env.is_error:
            continue
        text = env.message.payload.get("text") if isinstance(env.message.payload, dict) else None
        if not text:
            continue
        role = "user" if env.direction == "out" else "assistant"
        msgs.append({"role": role, "content": str(text)})
    return msgs


class OpenAICompatBackend:
    """OpenAI 兼容网关（one-api / model-gateway / 直连厂商的兼容层都算）。"""

    impl = "provider_gateway"

    def capabilities(self) -> list[str]:
        return ["provider.chat", "provider.probe", "provider.tool_call.echo"]

    # ── 内部：请求构造只在这里拼一次 ──
    def _url(self, endpoint: str) -> str:
        base = guard_outbound(endpoint).rstrip("/")
        # 兼容三种填法：…/v1 、 …/v1/chat/completions 、 …（网关根）
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _headers(self, ctx: ChannelContext) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = resolve_secret(ctx.auth_ref)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        extra = ctx.cfg("headers") or {}
        if isinstance(extra, dict):
            for k, v in extra.items():
                if str(k).lower() not in ("authorization", "host", "content-length"):
                    headers[str(k)] = str(v)
        return headers

    def build_body(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> dict[str, Any]:
        system = (ctx.system_prompt or "").strip()
        msgs: list[dict[str, Any]] = []
        if system:
            msgs.append({"role": "system", "content": system})
        window = int(ctx.cfg("history_window", 12) or 12)
        msgs.extend(_history_messages(history, max(0, min(window, 50))))
        msgs.append({"role": "user", "content": text})
        body: dict[str, Any] = {"model": ctx.model or ctx.cfg(
            "model", "") or "default", "messages": msgs
        }
        for key in ("temperature", "top_p", "max_tokens", "stop", "presence_penalty", "frequency_penalty"):
            val = ctx.cfg(key)
            if val is not None:
                body[key] = val
        tools = ctx.cfg("tools")
        if isinstance(tools, list) and tools:
            body["tools"] = tools
        return body

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        endpoint = (ctx.endpoint or "").strip()
        if not endpoint:
            raise ServiceUnavailableError(
                f"通道 {ctx.channel_id} 未填 endpoint（A 路线需要一个 OpenAI 兼容 base_url，"
                "如 http://127.0.0.1:3000/v1）"
            )
        if not ctx.model:
            raise ServiceUnavailableError(
                f"通道 {ctx.channel_id} 未填 model（网关按 model 路由到具体厂商）"
            )
        url = self._url(endpoint)
        body = self.build_body(ctx, text, history)
        try:
            with open_client(ctx.timeout()) as client:
                resp = client.post(url, json=body, headers=self._headers(ctx))
        except httpx.TimeoutException as exc:
            raise UpstreamError(f"上游超时（{ctx.timeout():.0f}s）：{url} · {exc}") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(f"连不上上游：{url} · {type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise UpstreamError(
                f"上游返回 {resp.status_code}：{_brief(resp.text)}",
                extra={"upstream_status": resp.status_code},
            )
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise UpstreamError(f"上游返回不是 JSON：{_brief(resp.text)}") from exc
        return self.parse(data, ctx)

    def parse(self, data: dict[str, Any], ctx: ChannelContext) -> list[Reply]:
        choices = data.get("choices") or []
        if not choices:
            raise UpstreamError(
                f"上游返回里没有 choices：{_brief(json.dumps(data, ensure_ascii=False))}"
            )
        replies: list[Reply] = []
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        for ch in choices:
            msg = ch.get("message") or {}
            calls = msg.get("tool_calls") or []
            if calls:
                for call in calls:
                    fn = call.get("function") or {}
                    args_raw = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                    except ValueError:
                        args = {"_raw": args_raw}
                    replies.append(
                        Reply(
                            kind="tool_call",
                            payload={
                                "name": fn.get("name") or "",
                                "call_id": call.get("id") or "",
                                "args": args if isinstance(args, dict) else {"_raw": args},
                                "result": None,
                                "state": "pending",
                            },
                        )
                    )
            text = str(msg.get("content") or "")
            if text or not replies:
                replies.append(
                    Reply(
                        kind="text",
                        payload={
                            "text": text,
                            "meta": {
                                "model": data.get("model") or ctx.model,
                                "finish_reason": ch.get("finish_reason"),
                                "usage": usage,
                            },
                        },
                    )
                )
        return replies

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        """鉴权/可达性探针：打一次 `{base}/models`（聚合网关普遍支持）。"""
        endpoint = (ctx.endpoint or "").strip()
        if not endpoint:
            return {"reachable": False, "reason": "未填 endpoint"}
        base = guard_outbound(endpoint)
        root = base[: base.find("/chat/completions")] if "/chat/completions" in base else base
        url = f"{root.rstrip('/')}/models"
        try:
            with open_client(min(ctx.timeout(), 10.0)) as client:
                resp = client.get(url, headers=self._headers(ctx))
        except httpx.HTTPError as exc:
            return {"reachable": False, "reason": f"{type(exc).__name__}: {exc}", "url": url}
        if resp.status_code >= 400:
            return {
                "reachable": False,
                "reason": f"HTTP {resp.status_code}：{_brief(resp.text)}",
                "url": url
            }
        data = resp.json() if resp.text.strip().startswith(("{", "[")) else {}
        items = data.get("data") if isinstance(data, dict) else data
        models = (
            [str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")]
            if isinstance(items, list)
            else []
        )
        return {"reachable": True, "reason": "", "url": url, "models": models[:80], "model_count": len(
            models)
        }


class EchoBackend:
    """联调/自测用：不出网，原样回显。**在 /health 里被标成 dev_only**。"""

    impl = "provider_gateway"

    def capabilities(self) -> list[str]:
        return ["provider.echo_only"]

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        return [Reply(kind="text", payload={"text": f"echo:{text}", "meta": {"dev_only": True}})]

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        return {"reachable": True, "reason": "", "dev_only": True}


class StubBackend:
    """占位通道：注册了但没接上。诚实报 503，不给假回复。"""

    impl = "provider_gateway"

    def capabilities(self) -> list[str]:
        return []

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Envelope]) -> list[Reply]:
        raise ServiceUnavailableError(
            f"通道 {ctx.channel_id} 尚未接入（api_style=stub）。"
            "填好 endpoint + model + auth_ref 再把 enabled 打开即可。"
        )

    def probe(self, ctx: ChannelContext) -> dict[str, Any]:
        return {"reachable": False, "reason": "api_style=stub（占位，未接真上游）"}


#: style 名 → 单例（无状态，进程内复用）
_A_BACKENDS: dict[str, Any] = {
    STYLE_OPENAI: OpenAICompatBackend(),
    STYLE_ECHO: EchoBackend(),
    STYLE_STUB: StubBackend(),
}


def pick_route_a(style: str) -> Any:
    key = (style or STYLE_OPENAI).strip().lower()
    if key not in _A_BACKENDS:
        raise ValidationError(
            f"未知 api_style：{style!r}。A 路线当前支持 {', '.join(STYLES)}"
            "（B 路线请用 a2a / mcp / agui，由 route=B 自动分派）"
        )
    return _A_BACKENDS[key]


def _brief(text: str, limit: int = 400) -> str:
    body = (text or "").strip().replace("\n", " ")
    return body[:limit] + ("…" if len(body) > limit else "")


def canonical_endpoint(url: str) -> str:  # pragma: no cover - 归一化再导出，便于 service 侧单点引用
    return to_https_url(url)
