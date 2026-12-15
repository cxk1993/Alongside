"""接入层（契约 §3）—— Provider 抽象层的**底座**：通道上下文、返回形状、密钥引用、出网边界。

★ 这份抽象要解决的真问题
--------------------
「外部大模型 API」与「外部 Agent」长得很不一样（前者是 chat/completions 的同步补全，
后者是 JSON-RPC 的任务式往返），但副屏只想要一件事：**给它一条消息，还它一条消息。**
所以：
  · 对上（service）只暴露一个方法：`reply(ctx, text, history) -> Reply`；
  · 对下（各家 provider / agent）的差异全部封在实现里，**字段名不许泄漏到上层**；
  · 失败必须显式：配置不齐 → 503，上游报错 → 502。**绝不用假回复冒充成功**
    （与 ai-chat 的 StubGateway 同一口径：宁可说「未配置」，不许看起来成功了）。

★ 密钥的去向（硬约束）
-------------------
本模块**不存密钥**。通道行只存 `auth_ref`（一个引用串），两种写法：
    `env:VAR_NAME`  → 读环境变量 / 项目 .env 里的 VAR_NAME
    `VAR_NAME`      → 同上（裸名，省一层前缀）
⇒ 数据库里没有明文密钥，`.env` 不进仓库（.gitignore 已钉）；
⇒ 出参只回显 `auth_ref` 本身与 `auth_ready`（配没配上），**永不回显值**。

★ 出网边界（为什么不是「随便连」）
------------------------------
通道端点由用户在界面上填，等于把「服务端可以被指挥去访问任意地址」交了出去（SSRF）。
⇒ 默认只放行 `127.0.0.1` / `localhost`（自有 one-api / model-gateway 的真实形态）；
  其余主机必须写进 `CHANNELS_NET_ALLOW_HOSTS`（逗号分隔，`*` = 明确放开全网）。
⇒ 这是一道**会误伤**的边界，所以拒绝时把「怎么放开」原话写进错误里。
"""
from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

from core.config import read_setting
from core.errors import AppError, ValidationError

#: 一次上游往来的默认超时（秒）。通道可在 config.timeout 里单独覆盖。
DEFAULT_TIMEOUT = 30.0
#: 拼进 prompt 的历史窗口条数（太大既慢又贵，太小记不住事）。
DEFAULT_HISTORY_WINDOW = 12

ALLOW_HOSTS_DEFAULT = ("127.0.0.1", "localhost")


# ───────────────────────── 通道上下文（后端唯一入参） ─────────────────────────


@dataclass(frozen=True)
class ChannelContext:
    """从注册行裁出来的、后端**需要知道**的那部分（不含密钥明文）。"""

    channel_id: str
    name: str
    type: str
    route: str
    route_impl: str
    api_style: str
    endpoint: str | None
    model: str | None
    auth_ref: str | None
    system_prompt: str | None
    config: dict[str, Any] = field(default_factory=dict)

    def cfg(self, key: str, default: Any = None) -> Any:
        val = (self.config or {}).get(key)
        return default if val is None else val

    def timeout(self) -> float:
        try:
            raw = float(self.cfg("timeout", DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT
        return raw if 1.0 <= raw <= 300.0 else DEFAULT_TIMEOUT


@dataclass
class Reply:
    """后端的一次回答（可以是一条，也可以是多条——A2A 一次任务可能出多段）。"""

    kind: Literal["text", "card", "tool_call", "stream"] = "text"
    payload: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    error: str | None = None
    sender: str | None = None

    @property
    def text(self) -> str:
        return str(self.payload.get("text") or "")


class UpstreamError(AppError):
    """上游可达但答坏/答砸了（502，与「没配置」分档，否则排障方向会被带偏）。"""

    status_code = 502
    title = "Upstream Channel Error"


# ───────────────────────── 后端协议 ─────────────────────────


@runtime_checkable
class ChannelBackend(Protocol):
    """一个接入实现。`impl` 必须落在 ROUTE_IMPL 的三个名字之一里。"""

    impl: str

    def capabilities(self) -> list[str]:
        """该实现**真的**支持的能力（用于诚实的 /health 与通道 capabilities 交集）。"""

    def reply(self, ctx: ChannelContext, text: str, history: Sequence[Any]) -> list[Reply]:
        """发一条、收若干条。失败请抛 AppError，不要返回假内容。"""


def open_client(timeout: float) -> httpx.Client:
    """出站 HTTP 客户端的唯一入口。

    ★ 为什么要包一层：测试把这里换成 `httpx.Client(transport=MockTransport(...))`，
      就能在**不真出网**的情况下跑到请求构造、鉴权头、响应解析的每一行；
      直连 `httpx.post` 反而没法注入，只能整段 mock，测的就不是真代码了。
    """
    return httpx.Client(timeout=timeout)


# ───────────────────────── 密钥引用 ─────────────────────────


def resolve_secret(ref: str | None) -> str | None:
    """把 `auth_ref` 解析成实际令牌（只在后端调用瞬间存在，不落库、不出参）。"""
    raw = (ref or "").strip()
    if not raw:
        return None
    if raw.startswith("env:"):
        key = raw[4:].strip()
    elif raw.startswith("setting:"):
        key = raw[len("setting:") :].strip()
    else:
        key = raw
    if not key:
        return None
    val = read_setting(key, "") or ""
    return val.strip() or None


def secret_present(ref: str | None) -> bool:
    """只回答「配上了没有」——给 /health 与前端灰灯用，绝不返回值本身。"""
    return resolve_secret(ref) is not None


def mask_secret(value: str | None) -> str:
    if not value:
        return ""
    return f"••••{value[-4:]}" if len(value) > 8 else "••••"


# ───────────────────────── 出网边界 ─────────────────────────


def allowed_hosts() -> tuple[str, ...]:
    raw = (
        os.environ.get("CHANNELS_NET_ALLOW_HOSTS")
        or read_setting("CHANNELS_NET_ALLOW_HOSTS", "")
        or ""
    ).strip()
    if not raw:
        return ALLOW_HOSTS_DEFAULT
    return tuple(x.strip().lower() for x in raw.split(",") if x.strip())


def guard_outbound(url: str) -> str:
    """校验并归一化一个出站地址；不合规当场抛 422（错误里写清怎么放开）。

    接受的写法：
      · `https://host[:port]/path` / `http://127.0.0.1:3000/path`
      · `a2a://host/path`、`mcp://server/tool`、`agui://host/path`（B 路线语义前缀，
        前缀只说明**用哪个后端**，主机名照样过这道边界）
    """
    u = (url or "").strip()
    if not u:
        raise ValidationError("通道端点为空：A 路线填 base_url，B 路线填 a2a://… 或 mcp://…")
    scheme, sep, rest = u.partition("://")
    if not sep:
        raise ValidationError(f"端点缺少协议前缀（http/https/a2a/mcp/agui）：{url!r}")
    scheme = scheme.lower()
    if scheme not in ("http", "https", "a2a", "mcp", "agui"):
        raise ValidationError(f"不支持的端点协议：{scheme}（可用 http/https/a2a/mcp/agui）")
    if scheme in ("http", "https"):
        host = rest.split("/", 1)[0].split("@")[-1].split(":")[0].lower()
    else:
        # 语义前缀：a2a://agent.local/research → 主机名取第一段
        host = rest.split("/", 1)[0].split(":")[0].lower()
    if not host:
        raise ValidationError(f"端点没有主机名：{url!r}")
    allow = allowed_hosts()
    if "*" in allow:
        return u
    if host not in allow:
        raise ValidationError(
            f"端点主机 {host!r} 不在出网白名单里（当前允许：{', '.join(allow) or '（空）'}）。"
            "确需访问请把主机名加进环境变量 CHANNELS_NET_ALLOW_HOSTS（逗号分隔，* 为全放开）。"
        )
    return u


def to_https_url(url: str, default_scheme: str = "https") -> str:
    """把 B 路线的语义前缀换成真 HTTP 目标；已是 http(s) 的原样返回。"""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.lower() in ("http", "https"):
        return url
    if scheme.lower() == "mcp":
        # mcp://server/tool 没有 DNS 形态的主机名，交给调用方用 config.url 指定真端点
        return f"{default_scheme}://{rest}"
    return f"{default_scheme}://{rest}"


def split_endpoint(url: str) -> tuple[str, str, str]:
    """把 `mcp://server/tool` 这类语义端点拆成 (scheme, host_part, tail)。"""
    scheme, sep, rest = url.partition("://")
    if not sep:
        return "", url, ""
    host, _, tail = rest.partition("/")
    return scheme.lower(), host, tail
