"""插件模型：标准通道 v0 —— 通道注册表。

★ 表名必须以插件 id 为前缀（`channels_`），否则内核拒绝建表。
★ 时间列一律用 `db.base.TimestampTZ`（UTC 存储 + 往返保时区）。
★ Mixin 里的字段只能用 `sa_type=` / `sa_column=` 按规则来（见 calendar/catalog 头注）。
★ 本文件只 import `db.base`（内核），不 import 其它插件，也不 import 本插件兄弟文件：
  内核按文件路径加载插件（core/plugins/discover.py），相对导入在这里会炸。

★ 为什么**只有注册表一张表**，消息不落库
--------------------------------------
契约把会话层钉在文件层（`data/memory/<channel_id>.jsonl`），理由不是省事：
  · 消息历史要能**跨模型携带**——换 provider / 换 agent 时，一份 jsonl 直接可读可迁移；
  · 落库会让同一条数据有两个真相源（库里一份、文件里一份），漂移只会靠人肉维护；
  · 文件是人能直接 `cat` 的东西，排障时不必先学会一套 SQL。
⇒ 库里只存**通道这一行的元数据**（身份/路由/开关/未读/序号水位），
  `last_seq` 是 jsonl 的**发号器**（序号在事务里分配，不在文件里数行数）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, Index, Text
from sqlmodel import Field

from db.base import PkMixin, TimestampMixin, TimestampTZ


class ChannelRow(PkMixin, TimestampMixin, table=True):
    """一条通道（一行 = 一个可以收发消息的对象）。"""

    __tablename__ = "channels_channel"
    __table_args__ = (
        Index("ix_channels_channel_type_enabled", "type", "enabled"),
        Index("ix_channels_channel_archived_last", "archived", "last_message_at"),
    )

    # ── 身份层（契约 §1）──
    # ★ 主键刻意**不用** PkMixin 的 uuid，而是人类可读的 channel_id：
    #   channel_id 同时是 jsonl 的文件名与前端列表的 key，必须可猜、可手输、可跨机搬。
    #   PkMixin 只提供 `id` 字段的类型形状，默认值在这里覆盖掉。
    id: str = Field(
        default="",
        primary_key=True,
        max_length=64,
        description="channel_id：^[a-z0-9][a-z0-9_-]{0,63}$，同时是记忆文件名",
    )
    name: str = Field(default="", max_length=120, index=True)
    type: str = Field(default="provider", max_length=16)  # local | provider | a2a | group
    route: str = Field(default="A", max_length=8)  # A | B | local
    route_impl: str = Field(default="provider_gateway", max_length=32)

    # 通道三等公民（契约 §1.4）：常驻对话 / 广播订阅 / 临时会话
    channel_class: str = Field(default="resident", max_length=16)

    # ── 接入层（契约 §3）──
    endpoint: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=120)
    api_style: str = Field(default="openai", max_length=32)
    # ★ 只存**引用**不存密钥：`env:VAR` / 裸变量名，由 core.config.read_setting 解析。
    #   任何出参都不许回显解析后的值（见 service._public_row）。
    auth_ref: str | None = Field(default=None, max_length=200)
    system_prompt: str | None = Field(default=None, sa_column=Column(Text))

    # 后端私有配置（timeout / temperature / max_tokens / history_window /
    # ttl_minutes / keep / tool / tool_args …），形状由 schema.py 白名单收敛
    config: Any = Field(default_factory=dict, sa_column=Column(JSON, nullable=True))

    # ── 能力层（契约 §4）──
    capabilities: Any = Field(default_factory=list, sa_column=Column(JSON, nullable=True))
    components: Any = Field(default_factory=list, sa_column=Column(JSON, nullable=True))

    # ── 运行态 ──
    enabled: bool = Field(default=True)
    archived: bool = Field(default=False)
    unread: int = Field(default=0)
    last_seq: int = Field(default=0)
    last_message_at: datetime | None = Field(default=None, sa_type=TimestampTZ)
    #: 契约 §5 的会话层指针（与 `memory.rel_path(id)` 同值；存下来是为了档案视图不用重算）
    memory_path: str = Field(default="", max_length=300)
    note: str | None = Field(default=None, max_length=1000)
