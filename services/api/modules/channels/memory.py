"""会话层（契约 §5）：`data/memory/<channel_id>.jsonl` —— 文件层记忆的唯一读写点。

★ 为什么是 jsonl 而不是数据库表
------------------------------
契约钉死「跨模型可携带」：换 provider、换 agent、甚至整个仓库搬家，
一份 jsonl 还是那份历史，`cat` / `jq` 直接能读，AI 也能直接读。
数据库做不到「不带 schema 迁移就搬走」。

★ 三条硬规矩（都踩过坑才写下来的）
--------------------------------
1. **append-only**：历史只追加，不改写、不重排。要「删」就删整个通道文件（连带注册行），
   绝不做「原地编辑某一行」——那会让 `seq` 游标在读侧失去意义。
2. **序号在库里发**（`channels_channel.last_seq`），文件只是投影。
   在文件里数行数取下一序号，两个并发请求会拿到同一个 seq。
3. **文件名 = channel_id，且 channel_id 必须过 `CHANNEL_ID_RE`**：
   不校验就是路径穿越（`../../etc/passwd` 也能当 id）。
   这里再兜一次底（纵深防御），service 层已经校验过。

★ 坏行处理
---------
一行坏数据（半截写入、手改写坏）不能让整段历史读不出来：
`read_page()` 跳过坏行并把它计进 `stats()["bad_lines"]`，**如实报告**，不静默。
"""
from __future__ import annotations

import json
import os
import threading
from collections import deque
from pathlib import Path
from typing import Any

from .envelope import Envelope, is_valid_channel_id, parse_line

# services/api/modules/channels/memory.py -> parents[4] == 仓库根
_REPO_ROOT = Path(__file__).resolve().parents[4]
_DEFAULT_REL_DIR = "data/memory"

_LOCK = threading.Lock()


def memory_dir() -> Path:
    """记忆根目录。

    优先级：`CHANNELS_MEMORY_DIR`（绝对路径，或相对仓库根的路径）> `<仓库根>/data/memory`。
    ★ 默认锚在**仓库根**而不是 cwd：uvicorn 与 pytest 的 cwd 都是 services/api，
      用 cwd 会让「线上的一份」和「测试的一份」分家，且换启动目录就找不到历史。
    """
    raw = os.environ.get("CHANNELS_MEMORY_DIR", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (_REPO_ROOT / p).resolve()
    return _REPO_ROOT / _DEFAULT_REL_DIR


def rel_path(channel_id: str) -> str:
    """对外展示的 `memory_path`（相对仓库根，posix 分隔——契约里就是这个形状）。"""
    return f"{_DEFAULT_REL_DIR}/{channel_id}.jsonl"


def path_for(channel_id: str) -> Path:
    """落盘绝对路径；id 非法当场抛 ValueError（调用方必须转成 4xx，不许静默兜底）。"""
    if not is_valid_channel_id(channel_id):
        raise ValueError(f"非法 channel_id（不满足 ^[a-z0-9][a-z0-9_-]{{0,63}}$）：{channel_id!r}")
    return memory_dir() / f"{channel_id}.jsonl"


def exists(channel_id: str) -> bool:
    try:
        return path_for(channel_id).is_file()
    except ValueError:
        return False


def ensure_dir() -> Path:
    d = memory_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def append(channel_id: str, env: Envelope) -> Path:
    """追加一行。返回文件路径（调用方要把它写进注册行的 memory_path）。"""
    path = path_for(channel_id)
    line = json.dumps(env.as_line_dict(), ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
    return path


def _iter_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


def read_page(
    channel_id: str,
    *,
    after: int | None = None,
    before: int | None = None,
    limit: int = 50,
    order: str = "asc",
) -> dict[str, Any]:
    """按 seq 游标取历史。

    - `after`：只要 seq > after 的（正向翻页 / 增量轮询）
    - `before`：只要 seq < before 的（向上翻旧消息）
    - 两者都不给：取**最近** limit 条（副屏打开一个通道就要这个）
    - 返回 `{"items": [...], "next_after": int, "next_before": int|None, "bad_lines": n}`
    """
    path = path_for(channel_id)
    lines = _iter_lines(path)
    envs: list[Envelope] = []
    bad = 0
    for raw in lines:
        if not raw.strip():
            continue
        env = parse_line(raw)
        if env is None:
            bad += 1
            continue
        envs.append(env)
    if after is not None:
        envs = [e for e in envs if e.seq > after]
    if before is not None:
        envs = [e for e in envs if e.seq < before]
    envs.sort(key=lambda e: e.seq)
    total = len(envs)
    envs = envs[-max(1, limit) :] if (after is None and before is None) else envs[: max(1, limit)]
    if order == "desc":
        envs = list(reversed(envs))
    first = min((e.seq for e in envs), default=None)
    last = max((e.seq for e in envs), default=None)
    return {
        "items": [e.to_json_dict() for e in envs],
        "count": len(envs),
        "matched": total,
        "next_after": last,
        "next_before": first,
        "bad_lines": bad,
    }


def tail(channel_id: str, n: int = 12) -> list[Envelope]:
    """取最近 n 条（拼 prompt 用的历史窗口）。坏行跳过，不报错。"""
    lines = _iter_lines(path_for(channel_id))
    picked: list[Envelope] = []
    for raw in deque(lines, maxlen=max(n * 4, 40)):
        env = parse_line(raw)
        if env is not None:
            picked.append(env)
    return picked[-max(1, n) :]


def stats(channel_id: str) -> dict[str, Any]:
    path = path_for(channel_id)
    if not path.is_file():
        return {"exists": False, "lines": 0, "bytes": 0, "bad_lines": 0, "mtime": None}
    lines = _iter_lines(path)
    good = sum(1 for raw in lines if raw.strip() and parse_line(raw) is not None)
    bad = sum(1 for raw in lines if raw.strip() and parse_line(raw) is None)
    return {
        "exists": True,
        "lines": len(lines),
        "good_lines": good,
        "bad_lines": bad,
        "bytes": path.stat().st_size,
        "mtime": __import__("datetime").datetime.fromtimestamp(path.stat().st_mtime).isoformat(
            timespec="seconds"
        ),
    }


def remove(channel_id: str) -> bool:
    """删除整个通道的记忆文件（唯一允许的「删」）。"""
    path = path_for(channel_id)
    if path.is_file():
        with _LOCK:
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False
    return False


def probe_writable() -> tuple[bool, str]:
    """会话层自检：目录能建、能写、能删。返回 (是否可用, 人话说明)。"""
    try:
        d = ensure_dir()
        marker = d / ".channels-probe"
        marker.write_text("ok", encoding="utf-8")
        ok = marker.read_text(encoding="utf-8") == "ok"
        marker.unlink(missing_ok=True)
        if not ok:
            return False, f"{d} 写入后读回不一致"
        return True, str(d)
    except OSError as exc:
        return False, f"{memory_dir()} 不可写：{type(exc).__name__}: {exc}"


def list_memory_files() -> list[dict[str, Any]]:
    """档案视图（arch 空间）用：目录里有哪些记忆文件、多大、多少行。"""
    d = memory_dir()
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.jsonl")):
        lines = _iter_lines(p)
        out.append(
            {
                "channel_id": p.stem,
                "memory_path": rel_path(p.stem),
                "lines": len(lines),
                "bytes": p.stat().st_size,
            }
        )
    return out
