"""标准通道 v0 路由（薄层：取参 + 调 service + 交形状）。

★ 前缀由内核按 manifest.api.base 自动加（/api/v1/channels），这里不写 prefix=。
★ 不自己捕获异常，内核统一转 RFC7807。
★ 本文件**不要**加 `from __future__ import annotations`（204 端点会崩，见 catalog/router.py 头注）。
★ 静态路径（/health /manifest /files /probe）必须注册在 `/{channel_id}` 之前——
  FastAPI 先注册先匹配，否则 `GET /files` 会被当成「id=files 的通道」。
"""
import json
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from fastapi import Path as FPath
from sqlmodel import Session

from core.deps import get_current_user, get_db
from core.security import User

from .schema import (
    AguiInboundIn,
    AguiOut,
    ArchiveOut,
    ChannelCreate,
    ChannelListOut,
    ChannelOut,
    ChannelUpdate,
    ComponentInvokeIn,
    ComponentInvokeOut,
    ComponentListOut,
    HealthOut,
    HistoryOut,
    MemoryFilesOut,
    MemoryStatsOut,
    MessageInboundIn,
    MessageSendIn,
    ProbeAllOut,
    ProbeOut,
    SendOut,
)
from .service import ChannelService

router = APIRouter()

_MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.json"
with _MANIFEST_PATH.open(encoding="utf-8") as _f:
    _MANIFEST = json.load(_f)

DbDep = Session
UserDep = User


# ───────────────────────────── 自检（静态路径先行） ─────────────────────────────


@router.get("/health", response_model=HealthOut)
def health(db: Annotated[DbDep, Depends(get_db)]) -> HealthOut:
    """通道子系统体检：注册表可读、会话层目录可写、当前出网白名单与可用 api_style。

    `memory_writable=false` 时**所有**消息写入都会 503——先看这一项，再看通道本身。
    """
    return HealthOut(**ChannelService(db).health())


@router.get("/manifest")
def manifest() -> dict:
    """本模块清单（能力面/事件面）——内核注册表是真相，这里给一份可直读的副本。"""
    return _MANIFEST


@router.get("/files", response_model=MemoryFilesOut)
def memory_files(
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> MemoryFilesOut:
    """文件层记忆档案清单（v3 的 arch 空间直接吃这个）：有哪些 jsonl、多大、多少行。

    `registered < len(files)` 说明目录里有**孤儿文件**（通道被删而历史保留），如实列出。
    """
    return MemoryFilesOut(**ChannelService(db).memory_files())


@router.get("/probe", response_model=ProbeAllOut)
def probe_all(
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    include_disabled: Annotated[bool, Query(description="是否连停用的通道也探一遍")] = False,
) -> ProbeAllOut:
    """逐条探测所有未归档通道（原型里「已鉴权 · 3 通道 / 已握手 · 3 邻居」的数据源）。

    ★ 串行而非并发：通道数是个位数，并发探测会让一个慢上游拖住整批的失败归因。
    """
    return ProbeAllOut(**ChannelService(db).probe_all(include_disabled=include_disabled))
  


# ───────────────────────────── 通道（身份层） ─────────────────────────────


@router.get("", response_model=ChannelListOut)
def list_channels(
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    type: Annotated[str | None, Query(description="按类型过滤：local / provider / a2a / group")] = None,
    route: Annotated[str | None, Query(description="按路线过滤：A / B / local")] = None,
    channel_class: Annotated[str | None, Query(alias="class", description="按常驻/广播/临时过滤")] = None,
    enabled: Annotated[bool | None, Query(description="只看启用（true）或只看停用（false）；不传=全部")] = None,
    archived: Annotated[bool, Query(description="true=列归档区（默认列活跃区）")] = False,
    q: Annotated[str | None, Query(description="在名称/id/模型/端点/备注里做子串匹配（⌘K 共用）")] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="返回条数上限")] = 100,
    offset: Annotated[int, Query(ge=0, description="跳过条数（列表很短，分页是为将来留口）")] = 0,
) -> ChannelListOut:
    """通道列表（副屏右栏 + 侧栏「+ 添加通道」弹窗共用）。

    排序口径：有消息的按时间倒序在前，没说过话的按名称垫后——
    「最近聊过的」才是用户要一眼看到的，未接入的占位通道不该抢位置。
    """
    return ChannelListOut(**ChannelService(db).list_channels(
        type_=type, route=route, channel_class=channel_class, enabled=enabled,
        archived=archived, q=q, limit=limit, offset=offset,
    ))


@router.post("", response_model=ChannelOut, status_code=status.HTTP_201_CREATED)
def create_channel(
    body: ChannelCreate,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ChannelOut:
    """注册一条通道。

    校验顺序：类型/路线配对 → api_style 存在 → config 键白名单 → channel_id 合法且不重 →
    端点过出网白名单。**创建时就报**，不等到第一条消息才炸。
    """
    return ChannelOut(**ChannelService(db).create_channel(body.model_dump()))


@router.get("/{channel_id}", response_model=ChannelOut)
def get_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ChannelOut:
    """单条通道详情（含能力清单、后端真支持的能力、记忆路径与未读数）。"""
    return ChannelOut(**ChannelService(db).get_channel(channel_id))


@router.patch("/{channel_id}", response_model=ChannelOut)
def update_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    body: ChannelUpdate,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ChannelOut:
    """改通道（`null`=不改；`auth_ref=""` / `system_prompt=""` = 清除）。"""
    patched = ChannelService(db).update_channel(channel_id, body.model_dump(exclude_unset=True))
    return ChannelOut(**patched)
  


@router.delete("/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    purge: Annotated[bool, Query(description="true=连 data/memory/<id>.jsonl 一起删；默认保留历史文件")] = False,
) -> None:
    """删除通道。★ 默认**只删注册行、保留记忆文件**——历史是用户资产，误删不可逆。

    留着文件不会咬人：`GET /files` 会把它列成孤儿，重新注册同名通道即复活连续会话。
    """
    ChannelService(db).delete_channel(channel_id, purge_memory=purge)


# ───────────────────────────── 消息层（收发） ─────────────────────────────


@router.get("/{channel_id}/messages", response_model=HistoryOut)
def list_messages(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    after: Annotated[int | None, Query(ge=0, description="只要 seq 大于它的（增量轮询/续聊）")] = None,
    before: Annotated[int | None, Query(ge=0, description="只要 seq 小于它的（向上翻旧消息）")] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="条数上限；都不传游标时取**最近** limit 条")] = 50,
    order: Annotated[str, Query(description="asc（默认，聊天窗口正序）或 desc（最新消息在前）")] = "asc",
) -> HistoryOut:
    """读历史（来源是文件层记忆，不是数据库——库里不存消息）。"""
    return HistoryOut(**ChannelService(db).history(
        channel_id, after=after, before=before, limit=limit, order=order
    ))


@router.post("/{channel_id}/messages", response_model=SendOut, status_code=status.HTTP_201_CREATED)
def send_message(
    channel_id: Annotated[str, FPath(description="通道 id")],
    body: MessageSendIn,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> SendOut:
    """发一条消息给通道并等回复。

    上游失败时返回 **502/503**（problem+json），但这条消息**已经进历史**，
    并会额外落一条 `ok=false` 的失败信封——副屏要能把「没打通」显示出来，
    而不是转圈之后什么都没有。
    """
    return SendOut(**ChannelService(db).send(
        channel_id, text=body.text, kind=body.kind, payload=body.payload,
        deliver=body.deliver, history_window=body.history_window,
    ))


@router.post(
    "/{channel_id}/messages/inbound", response_model=dict, status_code=status.HTTP_201_CREATED
)
def inbound_message(
    channel_id: Annotated[str, FPath(description="通道 id")],
    body: MessageInboundIn,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> dict[str, Any]:
    """把「对端发来的」一条推进通道（B 路线回调、群消息汇聚、人工补录都走这里）。

    累加未读并广播 `channels.message.received`；批量补历史时传 `notify=false` 免刷徽标。
    """
    return ChannelService(db).inbound(
        channel_id, text=body.text, kind=body.kind, payload=body.payload,
        sender=body.sender, ts=body.ts, ok=body.ok, error=body.error, notify=body.notify,
    )


@router.post("/{channel_id}/agui", response_model=AguiOut, status_code=status.HTTP_201_CREATED)
def agui_inbound(
    channel_id: Annotated[str, FPath(description="通道 id")],
    body: AguiInboundIn,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> AguiOut:
    """接收一组 AG-UI 事件（B 路线 agui 子路的入站口）。

    ★ 同一段文本增量会被**合并成一条**再落库：AG-UI 一次回答可能有几十个 CONTENT 帧，
      逐帧落历史会让 jsonl 变垃圾场、副屏出现几十条气泡。
    """
    return AguiOut(**ChannelService(db).agui_inbound(
        channel_id, events=body.events, event=body.event, thread_id=body.thread_id, sender=body.sender
    ))


@router.get("/{channel_id}/agui", response_model=dict)
def agui_projection(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    after: Annotated[int | None, Query(ge=0, description="只要 seq 大于它的历史")] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="投影的历史条数上限")] = 200,
) -> dict[str, Any]:
    """把历史反投影成 AG-UI 事件流（会说 AG-UI 的客户端不必读通道私有格式）。"""
    return ChannelService(db).agui_events(channel_id, after=after, limit=limit)


@router.post("/{channel_id}/read", response_model=dict)
def mark_read(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> dict[str, Any]:
    """清零未读（副屏打开该通道即调；侧栏徽标的唯一消歧入口）。"""
    return ChannelService(db).mark_read(channel_id)


# ───────────────────────────── 生命周期（三等公民） ─────────────────────────────


@router.post("/{channel_id}/archive", response_model=ArchiveOut)
def archive_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ArchiveOut:
    """归档通道（移出默认列表，历史文件保留）。"""
    return ArchiveOut(**ChannelService(db).archive(channel_id))


@router.post("/{channel_id}/restore", response_model=ArchiveOut)
def restore_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
    keep: Annotated[bool | None, Query(description="true=顺手标记「手动保留」，临时通道不再自动归档")] = None,
) -> ArchiveOut:
    """恢复为活跃通道（一键把已归档的临时推演捞回来）。"""
    return ArchiveOut(**ChannelService(db).restore(channel_id, keep=keep))


# ───────────────────────────── 能力层（Component as Tool） ─────────────────────────────


@router.get("/{channel_id}/components", response_model=ComponentListOut)
def list_components(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ComponentListOut:
    """列出该通道声明的生成式微组件（副屏按能力动态渲染，不为每个 AI 写分支）。

    `invoke=false` 的组件**只能渲染不能点**——前端不许给不可用能力出真按钮（同 proposals 的 V1 边界口径）。
    """
    return ComponentListOut(**ChannelService(db).components(channel_id))


@router.post("/{channel_id}/components/invoke", response_model=ComponentInvokeOut)
def invoke_component(
    channel_id: Annotated[str, FPath(description="通道 id")],
    body: ComponentInvokeIn,
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ComponentInvokeOut:
    """调用一个生成式组件（v0 语义：**结构化回投**）。

    ★ 组件名放在请求体里：AG-UI 的 id（`ag-ui/action-card`）天然含斜杠，
      塞进路径段会被截断，做成 `{ui_component:path}` 又会把后面的 `/invoke` 吃进去。

    落两条历史：一条 `kind=tool_call` 的发出（state=pending），一条回投结果
    （state=done / error）。未声明 `component.invoke` 能力、或组件自身 `invoke=false`
    的通道直接 409，不会假装调用成功。
    """
    invoked = ChannelService(db).invoke_component(channel_id, body.ui_component, body.args or {})
    return ComponentInvokeOut(**invoked)
  


# ───────────────────────────── 会话层 ─────────────────────────────


@router.get("/{channel_id}/memory", response_model=MemoryStatsOut)
def channel_memory(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> MemoryStatsOut:
    """该通道记忆文件的体检（行数/坏行/字节数/mtime）——「跨模型可携带」的那一份真相。"""
    return MemoryStatsOut(**ChannelService(db).memory_stats(channel_id))


@router.get("/{channel_id}/probe", response_model=ProbeOut)
def probe_channel(
    channel_id: Annotated[str, FPath(description="通道 id")],
    db: Annotated[DbDep, Depends(get_db)],
    _user: Annotated[UserDep, Depends(get_current_user)],
) -> ProbeOut:
    """单条通道握手探测：A 路线打 `/models`，B 路线 a2a 取 agent card、mcp 取 tools/list。"""
    return ProbeOut(**ChannelService(db).probe(channel_id))
