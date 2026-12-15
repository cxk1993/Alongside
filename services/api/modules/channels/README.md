# 标准通道（插件 id：`channels`）· 副屏的统一消息面

★ 契约本体不在这里，在 `docs/specs/std-channel-v0.md`（v0.1 已冻结）。
本文件只讲**这个插件怎么搭的、改它时别踩什么**。

| 项 | 值 |
|:--|:--|
| id | `channels` |
| kind | `builtin` |
| API 前缀 | `/api/v1/channels`（21 个端点） |
| 表名前缀 | `channels_`（只有 `channels_channel` 一张） |
| 迁移目录 | `migrations/` |
| 能力 | 14 条 `provides`（全部机械映射成 MCP 工具） |
| 事件 | 6 个 `emits` |
| 依赖 | T14（模块注册表）、T18（registry_adapter 动词表）、事件总线 `core/events.py` |
| 出处 | 凝析 · 2026-12-15（v3 三块布局 M1 的后端并行件） |

## 文件分工

| 文件 | 职责 | 不许做什么 |
|:--|:--|:--|
| `envelope.py` | 消息层：枚举、`Envelope`/`MessageBody`、payload 形状、AG-UI 出站映射 | 别在别处手拼信封 dict |
| `memory.py` | 会话层：`data/memory/<id>.jsonl` 的唯一读写点 | 别做「原地改一行」（append-only） |
| `base.py` | 接入层底座：`ChannelContext`/`Reply`/密钥引用/出网白名单/`open_client` | 别在这里落库或发事件 |
| `route_a.py` | A 路线三实现：`openai` / `echo` / `stub` | 别绕过 `guard_outbound` 自己发 http |
| `route_b.py` | B 路线三实现：`a2a` / `mcp` / `agui` + AG-UI 入站合并 | 别给 agui 加发问逻辑（它是推入式） |
| `service.py` | 编排：seq 发号、失败入历史、未读、自动归档、事件 | 别碰 HTTP 语义、别自己捕获异常 |
| `router.py` | 薄层取参 | 别加 `from __future__ import annotations`（204 会崩） |

## 四条设计裁决（改了要回来说明）

1. **消息不落库**。会话层的真相是 jsonl 文件，库里只有注册行与 `last_seq` 发号器。
   两个真相源 = 迟早漂移；文件 = 「跨模型可携带」这个愿景的唯一兑现点。
2. **失败必须进历史**。`send` 上游炸了要落一条 `ok=false` 的信封再抛 502/503，
   否则副屏只会「转圈然后什么都没有」。
3. **`route=local` 不重复实现本地循环**。本进程 AI 的对话循环在 `ai-chat`；
   本模块只给它通道身份与存档（`send` 默认 `deliver=false`）。
4. **占位通道不许静默成功**。`api_style=stub` 第一次发消息就 503 并说清缺什么。

## 测试

```
cd services/api && python -m pytest tests/test_channels.py -q     # 47 条
```

覆盖：身份配对/非法 id/出网白名单/config 白名单、echo 往返、A2A 解析（含 SSE 分帧与 failed 态）、
MCP `tools/call`（含 `isError`）、AG-UI 增量合并、组件能力三面（未声明/只读/可用）、
历史分页与坏行、未读、自动归档与 keep、删除保史与复活、密钥只进不出、
`provides` ↔ 路由双向核验、事件 `emits` 双向核验。

★ 上游一律用 `httpx.MockTransport` 注入（换掉 `base.open_client`），
  这样请求构造、鉴权头、响应解析都是**真代码**在跑，只有传输层是假的。
