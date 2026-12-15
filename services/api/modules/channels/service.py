"""标准通道 v0 的业务编排：注册表 + 接入层 + 会话层 + 事件，四者在这里咬合。

★ 分层（与 router.py 的分工）
--------------------------
router.py 只做「取参 + 调这里 + 交形状」，异常一律向上抛给内核转 RFC7807；
本文件不碰 HTTP，也不自己捕获异常。

★ 三条会咬人的规矩（都在这层实现，别在别处再实现一遍）
----------------------------------------------------
1. **seq 只在事务里发号**：`last_seq += 1` 与写文件同时发生，
   文件不是序号的真相源（并发写会撞号）。
2. **失败也进历史**：上游炸了要落一条 `ok=false` 的信封，
   否则副屏只会「转圈然后什么都没有」，用户无法知道是网断了还是没配。
3. **广播型不接受发出**：`channel_class=broadcast` 的通道只进不出（409），
   这是契约里的语义，不是前端的显示偏好。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from core.errors import ConflictError, NotFoundError, ServiceUnavailableError, ValidationError
from core.events import event_bus

from . import memory, route_a, route_b
from .base import ChannelContext, Reply
from .envelope import (
    CHANNEL_TYPES,
    ROUTE_IMPL,
    ROUTES,
    Envelope,
    build_envelope,
    from_dict,
    is_valid_channel_id,
    to_agui_events,
)
from .models import ChannelRow
from .route_b import merge_agui_events

log = logging.getLogger("channels.service")

#: 通道私有配置允许的键（★ 白名单而不是「随你塞」：脏键会被当成生效配置，是最难查的那类 bug）
CONFIG_KEYS = frozenset(
    {
        "timeout",
        "temperature",
        "top_p",
        "max_tokens",
        "stop",
        "presence_penalty",
        "frequency_penalty",
        "tools",
        "history_window",
        "ttl_minutes",
        "keep",
        "headers",
        "method",
        "scheme",
        "url",
        "tool",
        "arg_key",
        "args",
    }
)
#: 能力清单里本模块**真的**据以行动的那几个（其余是给人看的标签）
CAP_COMPONENT_INVOKE = "component.invoke"
CAP_NO_AUTO_HISTORY = "no_auto_history"
#: 只有这些 style 会被真打上网络/进程（其余为存档模式）
DELIVERING_STYLES = frozenset({"openai", "a2a", "mcp"})
#: 联调专用（生产里出现就该被看见）
DEV_ONLY_STYLES = frozenset({"echo"})
#: ephemeral 通道的默认自动归档时限（分钟）
DEFAULT_TTL_MINUTES = 1440

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _slugify(name: str) -> str:
    raw = (name or "").strip().lower()
    ascii_part = _SLUG_RE.sub("_", raw).strip("_")
    ascii_part = re.sub(r"_{2,}", "_", ascii_part)[:40]
    # ★ 中文名会整段被过滤掉（这正是要防的：不能拿它当文件名）⇒ 退化到类型前缀 + 随机尾
    return ascii_part or ""


def _emit(topic: str, payload: dict[str, Any]) -> None:
    """发事件。**发布失败不许把业务带崩**：总线是进程内的旁路通知，
    落库已经成功的事实不该因为一个订阅者报错被回滚成 500。"""
    try:
        event_bus.publish(topic, payload=payload, source="channels")
    except Exception as exc:  # noqa: BLE001
        log.warning("事件发布失败 topic=%s：%s", topic, exc)


class ChannelService:
    """一个请求一个实例（Session 由 `Depends(get_db)` 注入，作用域=channels_*）。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    # ─────────────────────── 内部工具 ───────────────────────

    def _require(self, channel_id: str) -> ChannelRow:
        row = self.db.get(ChannelRow, channel_id)
        if row is None:
            raise NotFoundError(f"通道不存在：{channel_id!r}（列表见 GET /api/v1/channels）")
        return row

    def _validate_config(self, config: dict[str, Any] | None) -> dict[str, Any]:
        if not config:
            return {}
        if not isinstance(config, dict):  # pragma: no cover - pydantic 已挡
            raise ValidationError("config 必须是对象")
        unknown = sorted(set(config) - CONFIG_KEYS)
        if unknown:
            raise ValidationError(
                f"config 含未支持的键：{', '.join(unknown)}。可用键：{', '.join(sorted(CONFIG_KEYS))}"
            )
        for num_key in ("timeout", "temperature", "top_p", "max_tokens", "history_window", "ttl_minutes"):
            if config.get(num_key) is None:
                continue
            try:
                float(config[num_key])
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"config.{num_key} 必须是数字，收到 {config[num_key]!r}") from exc
        if "headers" in config and not isinstance(config["headers"], dict):
            raise ValidationError("config.headers 必须是对象（自定义请求头）")
        if "args" in config and not isinstance(config["args"], dict):
            raise ValidationError("config.args 必须是对象（MCP 工具的固定参数）")
        return dict(config)

    def _derive_route(
        self,
        channel_type: str,
        route: str | None,
        api_style: str | None,
        endpoint: str | None,
    ) -> tuple[str, str, str]:
        """定下 (route, route_impl, api_style)。

        ★ 校验的是**配对关系**而不是逐个字段：`type=provider` 配 `route=B` 这种组合
          看起来只是别扭，落到运行时就是「拿 chat/completions 的解析器去读 JSON-RPC 响应」。
        """
        if channel_type not in CHANNEL_TYPES:
            raise ValidationError(
                f"未知通道类型 {channel_type!r}（可用：{', '.join(CHANNEL_TYPES)}）"
            )
        default_route = {"provider": "A", "a2a": "B", "group": "B", "local": "local"}[channel_type]
        chosen = route or default_route
        if chosen not in ROUTES:
            raise ValidationError(f"未知路线 {chosen!r}（可用：A / B / local）")
        if channel_type == "provider" and chosen == "local":
            raise ValidationError(
                "type=provider 是外部大模型，不能走 local 路线（本进程 AI 请用 type=local）"
            )
        if channel_type == "local" and chosen == "B":
            raise ValidationError(
                "type=local 是本进程 AI，不接外部协议（外部 Agent 请用 type=a2a）"
            )
        style = (api_style or "").strip().lower()
        if chosen == "A":
            style = style or "openai"
            if style not in route_a.STYLES:
                raise ValidationError(
                    f"A 路线不支持 api_style={style!r}（可用：{', '.join(route_a.STYLES)}）"
                )
        elif chosen == "B":
            style = style or route_b.style_from_endpoint(endpoint)
            if style not in route_b.B_STYLES:
                raise ValidationError(
                    f"B 路线不支持 api_style={style!r}（可用：{', '.join(route_b.B_STYLES)}）"
                )
        else:
            style = style or "local"
        return chosen, ROUTE_IMPL[chosen], style

    def _next_seq(self, row: ChannelRow) -> int:
        row.last_seq = int(row.last_seq or 0) + 1
        return row.last_seq

    def _store(
        self,
        row: ChannelRow,
        *,
        sender: str,
        kind: str,
        payload: dict[str, Any] | None,
        direction: str,
        ok: bool = True,
        error: str | None = None,
        ts: str | None = None,
    ) -> Envelope:
        seq = self._next_seq(row)
        env = build_envelope(
            channel_id=row.id,
            channel_type=row.type,
            route=row.route,
            sender=sender,
            kind=kind,
            payload=payload or {},
            seq=seq,
            direction=direction,
            memory_path=memory.rel_path(row.id),
            ok=ok,
            error=error,
            ts=ts,
        )
        row.memory_path = memory.rel_path(row.id)
        row.last_message_at = _utcnow()
        try:
            memory.append(row.id, env)
        except OSError as exc:
            raise ServiceUnavailableError(f"会话层写入失败（{row.memory_path}）：{exc}") from exc
        return env

    def _backend(self, row: ChannelRow) -> Any:
        if row.route == "A":
            return route_a.pick_route_a(row.api_style)
        if row.route == "B":
            return route_b.pick_route_b(row.api_style)
        raise ServiceUnavailableError(
            f"通道 {row.id} 是 local 路线：本进程 AI 的对话循环在 /api/v1/ai-chat，"
            "本模块只做通道身份与会话存档（send 请带 deliver=false）"
        )

    def _ctx(self, row: ChannelRow) -> ChannelContext:
        return ChannelContext(
            channel_id=row.id,
            name=row.name,
            type=row.type,
            route=row.route,
            route_impl=row.route_impl,
            api_style=row.api_style,
            endpoint=row.endpoint,
            model=row.model,
            auth_ref=row.auth_ref,
            system_prompt=row.system_prompt,
            config=dict(row.config or {}),
        )

    def _backend_caps(self, row: ChannelRow) -> list[str]:
        try:
            backend = self._backend(row)
        except ServiceUnavailableError:
            return []
        try:
            return list(backend.capabilities())
        except Exception:  # noqa: BLE001
            return []

    def _public(self, row: ChannelRow, *, memory_exists: bool | None = None) -> dict[str, Any]:
        from .base import secret_present

        preview = ""
        if secret_present(row.auth_ref):
            value = _resolve_for_mask(row.auth_ref)
            preview = f"••••{value[-4:]}" if value and len(value) > 8 else ("••••" if value else "")
        declared = list(row.capabilities or [])
        exists_flag = memory.exists(row.id) if memory_exists is None else bool(memory_exists)
        return {
            "channel_id": row.id,
            "name": row.name,
            "type": row.type,
            "route": row.route,
            "route_impl": row.route_impl,
            "channel_class": row.channel_class,
            "endpoint": row.endpoint,
            "model": row.model,
            "api_style": row.api_style,
            "auth_ref": row.auth_ref,
            "auth_ready": secret_present(row.auth_ref),
            "auth_preview": preview,
            "system_prompt": row.system_prompt,
            "config": dict(row.config or {}),
            "capabilities": declared,
            "backend_capabilities": self._backend_caps(row),
            "components": list(row.components or []),
            "enabled": bool(row.enabled),
            "archived": bool(row.archived),
            "unread": int(row.unread or 0),
            "last_seq": int(row.last_seq or 0),
            "last_message_at": row.last_message_at,
            "memory_path": row.memory_path or memory.rel_path(row.id),
            "memory_exists": exists_flag,
            "note": row.note,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    # ─────────────────────── 注册表（身份层） ───────────────────────

    def list_channels(
        self,
        *,
        type_: str | None = None,
        route: str | None = None,
        channel_class: str | None = None,
        enabled: bool | None = None,
        archived: bool = False,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        rows = self._all_rows()
        self._lazy_auto_archive(rows)
        items: list[ChannelRow] = []
        for row in rows:
            if bool(row.archived) != bool(archived):
                continue
            if type_ and row.type != type_:
                continue
            if route and row.route != route:
                continue
            if channel_class and row.channel_class != channel_class:
                continue
            if enabled is not None and bool(row.enabled) != bool(enabled):
                continue
            if q:
                needle = q.strip().lower()
                hay = f"{row.name} {row.id} {row.model or ''} {row.endpoint or ''} {row.note or ''}".lower()
                if needle not in hay:
                    continue
            items.append(row)
        def _sort_key(r: ChannelRow) -> tuple[bool, float, str]:
            stamp = r.last_message_at.timestamp() if r.last_message_at else 0.0
            return (r.last_message_at is None, -stamp, r.name)

        items.sort(key=_sort_key)
        total = len(items)
        page = items[offset : offset + max(1, limit)]
        by_type: dict[str, int] = {}
        by_route: dict[str, int] = {}
        for row in items:
            by_type[row.type] = by_type.get(row.type, 0) + 1
            by_route[row.route] = by_route.get(row.route, 0) + 1
        return {
            "items": [self._public(row) for row in page],
            "total": total,
            "counts": {
                "by_type": {k: v for k, v in sorted(by_type.items())},
                "by_route": {k: v for k, v in sorted(by_route.items())},
                "unread_total": sum(int(r.unread or 0) for r in items),
                "archived": sum(1 for r in self._all_rows() if r.archived),
                "enabled": sum(1 for r in items if r.enabled),
            },
        }

    def _all_rows(self) -> list[ChannelRow]:
        return list(self.db.exec(select(ChannelRow)).all())

    def _lazy_auto_archive(self, rows: Sequence[ChannelRow]) -> int:
        """临时通道的「用完自动归档」在**被读到时**推进（没有后台线程也能成立）。

        ★ 为什么不写定时任务：本模块是纪律边界内的插件，起线程等于给自己加一份
          「重启后谁还记得它」的债。读时推进 + 写时不推进，语义简单可测。
        """
        changed = 0
        now = _utcnow()
        for row in rows:
            if row.channel_class != "ephemeral" or row.archived:
                continue
            if bool((row.config or {}).get("keep")):
                continue
            ttl = int((row.config or {}).get("ttl_minutes") or DEFAULT_TTL_MINUTES)
            if ttl <= 0 or row.last_message_at is None:
                continue
            if now - row.last_message_at <= timedelta(minutes=ttl):
                continue
            row.archived = True
            changed += 1
        if changed:
            self.db.commit()
        return changed

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        self._lazy_auto_archive([row])
        return self._public(row)

    def create_channel(self, body: dict[str, Any]) -> dict[str, Any]:
        channel_type = str(body.get("type") or "provider")
        endpoint = (body.get("endpoint") or "").strip() or None
        api_style_in = body.get("api_style")
        route, route_impl, style = self._derive_route(channel_type, body.get(
            "route"), api_style_in, endpoint
        )
        config = self._validate_config(body.get("config"))
        channel_class = str(body.get("channel_class") or "resident")
        if channel_class not in ("resident", "broadcast", "ephemeral"):
            raise ValidationError(
                f"未知 channel_class {channel_class!r}（可用：resident / broadcast / ephemeral）"
            )
        cid = str(body.get("channel_id") or "").strip() or self._auto_id(str(body.get(
            "name") or ""), channel_type
        )
        if not is_valid_channel_id(cid):
            raise ValidationError(
                f"非法 channel_id：{cid!r}。要求 ^[a-z0-9][a-z0-9_-]{{0,63}}$（小写字母/数字/_/-，同时是文件名）"
            )
        if self.db.get(ChannelRow, cid) is not None:
            raise ConflictError(f"channel_id 已存在：{cid!r}（换名或先删旧通道）")
        if route == "A" and style in DELIVERING_STYLES:
            _ = route_a.pick_route_a(style)  # 早失败：未知 style 在创建时就报，而不是第一次发消息时
            if endpoint:
                route_base_guard(endpoint)
        if route == "B" and style == "agui":
            endpoint = endpoint or f"agui://{cid}"
        elif route == "B" and style != "agui" and not endpoint:
            raise ValidationError(f"B 路线（{style}）必须填 endpoint，如 a2a://127.0.0.1:9901/ 或 mcp://host/mcp/tool")
        row = ChannelRow(
            id=cid,
            name=str(body.get("name") or cid)[:120],
            type=channel_type,
            route=route,
            route_impl=route_impl,
            channel_class=channel_class,
            endpoint=endpoint,
            model=(body.get("model") or None),
            api_style=style,
            auth_ref=(body.get("auth_ref") or None),
            system_prompt=body.get("system_prompt") or None,
            config=config,
            capabilities=_clean_str_list(body.get("capabilities"), field="capabilities", limit=40),
            components=_clean_components(body.get("components")),
            enabled=bool(body.get("enabled", True)),
            archived=False,
            unread=0,
            last_seq=0,
            memory_path=memory.rel_path(cid),
            note=(body.get("note") or None),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        out = self._public(row)
        _emit(
            "channels.channel.created",
            {k: out[k] for k in ("channel_id", "name", "type", "route", "api_style", "enabled")},
        )
        return out

    def _auto_id(self, name: str, channel_type: str) -> str:
        base = _slugify(name) or channel_type
        prefix = {"provider": "ch", "a2a": "ag", "group": "gp", "local": "lo"}.get(
            channel_type, "ch"
        )
        candidate = f"{prefix}_{base}"[:64].strip("_") or f"{prefix}_channel"
        if self.db.get(ChannelRow, candidate) is None and is_valid_channel_id(candidate):
            return candidate
        import uuid

        return f"{candidate}_{uuid.uuid4().hex[:6]}"[:64]

    def update_channel(self, channel_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        row = self._require(channel_id)
        given = {k: v for k, v in patch.items() if v is not None}
        if "auth_ref" in patch and patch["auth_ref"] == "":
            row.auth_ref = None  # 显式空串 = 清除引用（None 才是「不改」）
        if "system_prompt" in patch and patch["system_prompt"] == "":
            row.system_prompt = None
        if "config" in given:
            row.config = self._validate_config(given["config"])
        if "capabilities" in given:
            row.capabilities = _clean_str_list(given[
                "capabilities"], field="capabilities", limit=40
            )
        if "components" in given:
            row.components = _clean_components(given["components"])
        if "channel_class" in given:
            cc = str(given["channel_class"])
            if cc not in ("resident", "broadcast", "ephemeral"):
                raise ValidationError(f"未知 channel_class {cc!r}")
            row.channel_class = cc
        if "name" in given:
            row.name = str(given["name"])[:120]
        if "note" in given:
            row.note = str(given["note"])[:1000] if given["note"] else None
        if "endpoint" in given:
            row.endpoint = str(given["endpoint"])[:500] or None
        if "model" in given:
            row.model = str(given["model"])[:120] or None
        if "enabled" in given:
            row.enabled = bool(given["enabled"])
        if "archived" in given:
            row.archived = bool(given["archived"])
        if "auth_ref" in given and given["auth_ref"]:
            row.auth_ref = str(given["auth_ref"])[:200]
        if "system_prompt" in given and given["system_prompt"]:
            row.system_prompt = str(given["system_prompt"])[:8000]
        # 类型/路线/风格变了要重新配对（复用创建时的校验，避免两套规则各说一遍）
        if any(k in given for k in ("type", "route", "api_style")):
            route, route_impl, style = self._derive_route(
                str(given.get("type") or row.type),
                str(given.get("route") or row.route),
                str(given.get("api_style") or row.api_style),
                str(given.get("endpoint") or row.endpoint or ""),
            )
            row.type = str(given.get("type") or row.type)
            row.route, row.route_impl, row.api_style = route, route_impl, style
        if row.route == "A" and row.api_style in DELIVERING_STYLES and row.endpoint:
            route_base_guard(row.endpoint)
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        out = self._public(row)
        _emit(
            "channels.channel.updated",
            {
                "channel_id": out["channel_id"],
                "changed": sorted(k for k in patch if patch[k] is not None),
                "enabled": out["enabled"],
                "archived": out["archived"],
            },
        )
        return out

    def delete_channel(self, channel_id: str, *, purge_memory: bool = False) -> dict[str, Any]:
        row = self._require(channel_id)
        cid = row.id
        removed_file = False
        if purge_memory:
            removed_file = memory.remove(cid)
        self.db.delete(row)
        self.db.commit()
        _emit(
            "channels.channel.deleted",
            {"channel_id": cid, "purged_memory": purge_memory, "file_removed": removed_file},
        )
        return {
            "channel_id": cid,
            "deleted": True,
            "memory_removed": removed_file,
            "memory_kept": not purge_memory,
        }

    # ─────────────────────── 消息层（收发） ───────────────────────

    def send(self, channel_id: str, *, text: str, kind: str = "text", payload: dict[str, Any] | None = None,
             deliver: bool | None = None, history_window: int | None = None) -> dict[str, Any]:
        row = self._require(channel_id)
        if row.channel_class == "broadcast":
            raise ConflictError(
                f"通道 {row.id} 是 broadcast（广播订阅型）：只进不出。"
                "要双向对话请把它改成 resident，或改用 /messages/inbound 推入对端内容"
            )
        if not row.enabled:
            raise ServiceUnavailableError(f"通道 {row.id} 已停用（enabled=false），先把开关打开")
        body = dict(payload or {})
        body["text"] = text
        sent = self._store(row, sender="user", kind=kind, payload=body, direction="out")
        want_deliver = self._default_deliver(row) if deliver is None else bool(deliver)
        window = (
            history_window
            if history_window is not None
            else int((row.config or {}).get("history_window", 12) or 12)
        )
        replies: list[Envelope] = []
        try:
            self.db.commit()
            if not want_deliver:
                _emit(
                    "channels.message.sent",
                    {"channel_id": row.id, "seq": sent.seq, "delivered": False, "direction": "out"},
                )
                return {
                    "channel_id": row.id,
                    "sent": sent.to_json_dict(),
                    "replies": [],
                    "delivered": False,
                    "last_seq": row.last_seq,
                }
            history = memory.tail(row.id, max(window, 1))[:-1] if window > 0 else []
            backend = self._backend(row)
            answers: Sequence[Reply] = backend.reply(self._ctx(row), text, history)
            for reply in answers:
                env = self._store(
                    row,
                    sender=reply.sender or row.name,
                    kind=reply.kind,
                    payload=reply.payload,
                    direction="in",
                    ok=reply.ok,
                    error=reply.error,
                )
                replies.append(env)
            if not replies:
                env = self._store(row, sender=row.name, kind="text", payload={"text": ""}, direction="in",
                                  ok=False, error="上游没返回可读内容")
                replies.append(env)
            self.db.commit()
        except ValidationError:
            raise  # 参数类错误不该被改写成「失败信封 + 502」，原样交内核
        except Exception as exc:  # noqa: BLE001 - 失败也要留在历史里，再向上抛给内核转 problem+json
            self.db.commit()
            err_text = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
            # ★ 记失败信封本身也可能再炸（磁盘只读时），那不该把原始异常顶掉——
            #   「上游连不上」是用户要看的原因，「历史写不进去」是另一件事，各记各的。
            try:
                failed = self._store(
                    row, sender=row.name, kind="text", payload={"text": ""}, direction="in",
                    ok=False, error=str(err_text)[:2000],
                )
                self.db.commit()
                _emit("channels.message.received", {
                    "channel_id": row.id, "seq": failed.seq, "ok": False}
                )
            except Exception as store_exc:  # noqa: BLE001
                self.db.rollback()
                log.warning("失败信封未能写入历史（%s/%s）：%s", row.id, err_text, store_exc)
            raise exc
        payload_out = {
            "channel_id": row.id,
            "sent": sent.to_json_dict(),
            "replies": [e.to_json_dict() for e in replies],
            "delivered": True,
            "last_seq": int(row.last_seq or 0),
        }
        _emit(
            "channels.message.sent",
            {"channel_id": row.id, "seq": sent.seq, "delivered": True, "direction": "out"},
        )
        for env in replies:
            _emit(
                "channels.message.received",
                {
                    "channel_id": row.id,
                    "seq": env.seq,
                    "ok": env.ok,
                    "kind": env.message.kind,
                    "direction": "in"
                },
            )
        return payload_out

    def _default_deliver(self, row: ChannelRow) -> bool:
        """没显式写 deliver 时，决定这条通道**是不是真该打上游**。

        存档模式（deliver=false）只有两种正当场景：
          · `route=local` —— 对话循环在 /api/v1/ai-chat，本模块只做身份与存档；
          · 声明了 `no_auto_history` 能力 —— 对端自己管上下文，本侧只镜像历史。
        ★ 占位通道（api_style=stub）**不再静默存档**：它没接上，
          就该在第一次发消息时当场 503 并说明缺什么——「消息收下了但没人回」
          是最容易被误读成「AI 在想」的假成功。
        """
        if CAP_NO_AUTO_HISTORY in (row.capabilities or []):
            return False
        return row.route != "local"

    def inbound(
        self,
        channel_id: str,
        *,
        text: str | None,
        kind: str = "text",
        payload: dict[str, Any] | None = None,
        sender: str | None = None,
        ts: str | None = None,
        ok: bool = True,
        error: str | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        row = self._require(channel_id)
        body = dict(payload or {})
        if text is not None:
            body["text"] = text
        env = self._store(
            row,
            sender=sender or row.name,
            kind=kind,
            payload=body,
            direction="in",
            ok=ok,
            error=error,
            ts=ts,
        )
        if notify:
            row.unread = int(row.unread or 0) + 1
        self.db.commit()
        out = self._public(row)
        _emit(
            "channels.message.received",
            {
                "channel_id": row.id,
                "seq": env.seq,
                "ok": ok,
                "kind": kind,
                "unread": out["unread"],
                "direction": "in",
            },
        )
        return {
            "channel_id": row.id,
            "envelope": env.to_json_dict(),
            "unread": out["unread"],
            "last_seq": out["last_seq"],
        }

    def history(self, channel_id: str, *, after: int | None = None, before: int | None = None,
                limit: int = 50, order: str = "asc") -> dict[str, Any]:
        row = self._require(channel_id)
        page = memory.read_page(row.id, after=after, before=before, limit=limit, order=order)
        page["channel_id"] = row.id
        return page

    def agui_inbound(self, channel_id: str, *, events: list[dict[str, Any]] | None = None,
                     event: dict[str, Any] | None = None, thread_id: str | None = None,
                     sender: str | None = None) -> dict[str, Any]:
        """收一组 AG-UI 事件：文本增量合并成条，过程事件不落历史。"""
        row = self._require(channel_id)
        incoming = list(events or [])
        if isinstance(event, dict):
            incoming.append(event)
        merged = merge_agui_events(incoming)
        skipped = len(incoming) - len([e for e in incoming if isinstance(e, dict) and _is_meaningful(
            e)]
        )
        stored: list[Envelope] = []
        for kind, payload in merged:
            payload.setdefault("meta", {})
            if thread_id:
                payload["meta"]["thread_id"] = thread_id
            env = self._store(
                row, sender=sender or row.name, kind=kind, payload=payload, direction="in"
            )
            stored.append(env)
        if stored:
            row.unread = int(row.unread or 0) + len(stored)
        self.db.commit()
        out = self._public(row)
        for env in stored:
            _emit(
                "channels.message.received",
                {"channel_id": row.id, "seq": env.seq, "via": "agui", "direction": "in"},
            )
        return {
            "channel_id": row.id,
            "accepted": len(incoming),
            "stored": [e.to_json_dict() for e in stored],
            "skipped": max(0, skipped),
            "last_seq": out["last_seq"],
        }

    def agui_events(self, channel_id: str, *, after: int | None = None, limit: int = 200) -> dict[str, Any]:
        """把历史投影成 AG-UI 事件流（AG-UI 客户端不必读通道私有格式）。"""
        row = self._require(channel_id)
        page = memory.read_page(row.id, after=after, limit=limit, order="asc")
        events: list[dict[str, Any]] = []
        for raw in page["items"]:
            env = from_dict(raw)
            if env is not None:
                events.extend(to_agui_events(env))
        return {"channel_id": row.id, "events": events, "count": len(events), "next_after": page[
            "next_after"]
        }

    def mark_read(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        row.unread = 0
        self.db.commit()
        out = self._public(row)
        _emit("channels.channel.updated", {"channel_id": row.id, "changed": [
            "unread"], "unread": 0}
        )
        return {"channel_id": row.id, "unread": 0, "last_seq": out["last_seq"]}

    # ─────────────────────── 生命周期（三等公民） ───────────────────────

    def archive(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        row.archived = True
        self.db.commit()
        _emit("channels.channel.archived", {"channel_id": row.id, "archived": True, "by": "manual"})
        return {
            "channel_id": row.id,
            "archived": True,
            "kept": bool((row.config or {}).get("keep")),
            "ttl_minutes": (row.config or {}).get("ttl_minutes") if row.channel_class == "ephemeral" else None,
            "reason": "手动归档（消息历史文件保留未删）",
        }

    def restore(self, channel_id: str, *, keep: bool | None = None) -> dict[str, Any]:
        row = self._require(channel_id)
        row.archived = False
        config = dict(row.config or {})
        if keep is not None:
            config["keep"] = bool(keep)
            row.config = config
        self.db.commit()
        _emit("channels.channel.archived", {
            "channel_id": row.id, "archived": False, "by": "manual"}
        )
        return {
            "channel_id": row.id,
            "archived": False,
            "kept": bool(config.get("keep")),
            "ttl_minutes": config.get("ttl_minutes") if row.channel_class == "ephemeral" else None,
            "reason": "手动恢复为活跃通道" + ("（已标记保留，不再自动归档）" if config.get(
                "keep") else ""
            ),
        }

    # ─────────────────────── 能力层（Component as Tool） ───────────────────────

    def components(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        declared = CAP_COMPONENT_INVOKE in (row.capabilities or [])
        items: list[dict[str, Any]] = []
        for comp in row.components or []:
            if not isinstance(comp, dict):
                continue
            items.append(
                {
                    "ui_component": str(comp.get("ui_component") or ""),
                    "name": str(comp.get("name") or ""),
                    "description": str(comp.get("description") or ""),
                    "input_schema": comp.get("input_schema") if isinstance(comp.get("input_schema"), dict) else {},
                    # ★ 只有「通道声明了 + 组件自己说可以 + 通道启用」三条同时成立，前端才许出按钮
                    "invoke": bool(declared and row.enabled and comp.get("invoke", True)),
                }
            )
        return {"channel_id": row.id, "items": items, "invokable": declared and bool(row.enabled)}

    def invoke_component(self, channel_id: str, ui_component: str, args: dict[str, Any]) -> dict[str, Any]:
        row = self._require(channel_id)
        if CAP_COMPONENT_INVOKE not in (row.capabilities or []):
            raise ConflictError(
                f"通道 {row.id} 未声明能力 {CAP_COMPONENT_INVOKE}：Component as Tool 不可用。"
                "要开就在 PATCH 里把它加进 capabilities，并同时声明 components"
            )
        known = {str((c or {}).get("ui_component")) for c in (row.components or []) if isinstance(
            c, dict)
        }
        if ui_component not in known:
            raise NotFoundError(
                f"该通道没有组件 {ui_component!r}（已声明：{', '.join(sorted(x for x in known if x)) or '无'}）"
            )
        if not row.enabled:
            raise ServiceUnavailableError(f"通道 {row.id} 已停用")
        # ★ 组件自己声明「只给人看」时后端也不接这个活：
        #   前端按 components[].invoke 把按钮置灰，但 API 不能因为「有人手搓请求」就放行。
        target = next(
            (
                c
                for c in (row.components or [])
                if isinstance(c, dict) and str(c.get("ui_component")) == ui_component
            ),
            None,
        )
        if target is not None and not bool(target.get("invoke", False)):
            raise ConflictError(
                f"组件 {ui_component!r} 声明为只读（invoke=false）：可渲染、不可调用。"
                "要开放调用请 PATCH components 把该项的 invoke 置 true"
            )
        text = f"[component] {ui_component} {json.dumps(args or {}, ensure_ascii=False)}"
        call = self._store(row, sender="user", kind="tool_call",
            payload={
                "name": ui_component,
                "call_id": f"c_{row.last_seq}",
                "args": args or {},
                "state": "pending",
            },
                           direction="out")
        envelopes = [call]
        try:
            answers = self._backend(row).reply(self._ctx(row), text, memory.tail(row.id, 8)[:-1])
        except Exception as exc:  # noqa: BLE001
            self.db.commit()
            detail = getattr(exc, "detail", None) or str(exc)
            err = self._store(row, sender=row.name, kind="tool_call",
                              payload={"name": ui_component, "call_id": call.message.payload.get("call_id", ""),
                                       "args": args or {}, "state": "error", "error": str(detail)[:1000]},
                              direction="in", ok=False, error=str(detail)[:2000])
            self.db.commit()
            envelopes.append(err)
            raise exc
        results: dict[str, Any] = {}
        for reply in answers:
            payload = dict(reply.payload or {})
            payload.setdefault("name", ui_component)
            payload.setdefault("call_id", call.message.payload.get("call_id", ""))
            payload["state"] = "done" if reply.ok else "error"
            payload.setdefault("result", payload.get("text", ""))
            results = payload
            env = self._store(row, sender=reply.sender or row.name, kind="tool_call", payload=payload,
                              direction="in", ok=reply.ok, error=reply.error)
            envelopes.append(env)
        self.db.commit()
        for env in envelopes[1:]:
            _emit(
                "channels.message.received",
                {"channel_id": row.id, "seq": env.seq, "via": "component", "ok": env.ok},
            )
        return {
            "channel_id": row.id,
            "ui_component": ui_component,
            "result": results,
            "envelopes": [e.to_json_dict() for e in envelopes],
        }

    # ─────────────────────── 会话层 ───────────────────────

    def memory_stats(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        st = memory.stats(row.id)
        return {"channel_id": row.id, "memory_path": row.memory_path or memory.rel_path(
            row.id), **st
        }

    def memory_files(self) -> dict[str, Any]:
        writable, reason = memory.probe_writable()
        files = memory.list_memory_files()
        registered = {r.id for r in self._all_rows()}
        return {
            "root": str(memory.memory_dir()),
            "writable": writable,
            "reason": reason if not writable else "",
            "files": files,
            "registered": sum(1 for f in files if f["channel_id"] in registered),
        }

    # ─────────────────────── 自检与探测 ───────────────────────

    def probe(self, channel_id: str) -> dict[str, Any]:
        row = self._require(channel_id)
        base = {
            "channel_id": row.id,
            "name": row.name,
            "type": row.type,
            "route": row.route,
            "api_style": row.api_style,
        }
        if not row.enabled:
            return {**base, "reachable": False, "reason": "通道已停用（enabled=false）", "detail": {
                }
            }
        try:
            backend = self._backend(row)
        except ServiceUnavailableError as exc:
            return {**base, "reachable": False, "reason": str(exc.detail), "detail": {}}
        try:
            res = backend.probe(self._ctx(row))
        except Exception as exc:  # noqa: BLE001 - 探测失败本身不是业务失败，报出来就行
            res = {
                "reachable": False,
                "reason": f"{type(exc).__name__}: {getattr(exc, 'detail', None) or exc}"
            }
        reason = str(res.pop("reason", "") or "")
        return {**base, "reachable": bool(res.pop(
            "reachable", False)), "reason": reason, "detail": res
        }

    def probe_all(self, *, include_disabled: bool = False) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for row in self._all_rows():
            if row.archived or (not row.enabled and not include_disabled):
                continue
            items.append(self.probe(row.id))
        return {
            "items": items,
            "ok_count": sum(1 for i in items if i["reachable"]),
            "fail_count": sum(1 for i in items if not i["reachable"]),
        }

    def health(self) -> dict[str, Any]:
        rows = self._all_rows()
        by_type: dict[str, int] = {}
        by_route: dict[str, int] = {}
        for row in rows:
            by_type[row.type] = by_type.get(row.type, 0) + 1
            by_route[row.route] = by_route.get(row.route, 0) + 1
        writable, reason = memory.probe_writable()
        from .base import allowed_hosts

        return {
            "ok": bool(writable),
            "channels_total": len(rows),
            "by_type": {k: v for k, v in sorted(by_type.items())},
            "by_route": {k: v for k, v in sorted(by_route.items())},
            "unread_total": sum(int(r.unread or 0) for r in rows),
            "memory_root": str(memory.memory_dir()),
            "memory_writable": writable,
            "memory_reason": reason if not writable else "",
            "net_allow_hosts": list(allowed_hosts()),
            "api_styles": {"A": list(route_a.STYLES), "B": list(route_b.B_STYLES)},
            "dev_only_styles": sorted(DEV_ONLY_STYLES),
        }


# ───────────────────────────── 模块级辅助 ─────────────────────────────


def route_base_guard(endpoint: str) -> None:
    """A 路线创建/更新时就把端点过一遍出网边界（**早失败**，别等第一条消息）。"""
    from .base import guard_outbound

    guard_outbound(endpoint)


def _resolve_for_mask(ref: str | None) -> str:
    from .base import resolve_secret

    return resolve_secret(ref) or ""


def _clean_str_list(raw: Any, *, field: str, limit: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError(f"{field} 必须是字符串数组")
    out: list[str] = []
    for item in raw[:limit]:
        text = str(item).strip()
        if text and text not in out:
            out.append(text[:80])
    return out


def _clean_components(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("components 必须是对象数组")
    out: list[dict[str, Any]] = []
    for item in raw[:40]:
        if not isinstance(item, dict):
            raise ValidationError("components 的每一项必须是对象")
        ui = str(item.get("ui_component") or "").strip()
        if not ui:
            raise ValidationError("components[].ui_component 不能为空（副屏按它选渲染器）")
        out.append(
            {
                "ui_component": ui[:160],
                "name": str(item.get("name") or ui)[:80],
                "description": str(item.get("description") or "")[:500],
                "input_schema": item.get("input_schema") if isinstance(item.get("input_schema"), dict) else {},
                "invoke": bool(item.get("invoke", False)),
            }
        )
    return out


def _is_meaningful(event: dict[str, Any]) -> bool:
    from .envelope import from_agui_event

    return from_agui_event(event) is not None


