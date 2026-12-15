"""标准通道 v0（模块 `channels`）测试。

★ 状态码口径（全项目一致）：校验类 422、找不到 404、未鉴权 401、冲突 409、
  未接入/停用 503、上游报错 502。
★ 数据库隔离：临时库 ./data/tmp_channels_v0.db，绝不碰主库。
★ 会话层隔离：CHANNELS_MEMORY_DIR 指向 tmp 目录，测试**不往 data/memory 写东西**。
★ 上游隔离：A/B 路线的真 HTTP 调用一律经 `open_client` 换成 httpx.MockTransport ——
  mock 的是**传输层**，请求构造 / 鉴权头 / 响应解析这些真代码全部被跑到。
"""
from __future__ import annotations

import os

# ★ 必须在 import 任何内核/模块之前设临时库（init_engine 只认第一次）。
os.environ["DB_PATH"] = "./data/tmp_channels_v0.db"

import json  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, SQLModel, select  # noqa: E402

from core.app import create_app  # noqa: E402
from core.db_scope import declare_scope  # noqa: E402
from core.security import create_access_token  # noqa: E402
from db.engine import get_engine, init_engine  # noqa: E402
from modules.channels import memory, route_a, route_b  # noqa: E402
from modules.channels.models import ChannelRow  # noqa: E402

BASE = "/api/v1/channels"

#: 契约 §2 冻结的信封字段集 —— 改动它 = 改契约，必须走 RFC，这条测试就是那扇门
ENVELOPE_KEYS = {
    "channel_id", "type", "route", "message", "memory_path", "seq", "direction", "ok", "error"
}
MESSAGE_KEYS = {"from", "ts", "kind", "payload", "mid"}


@pytest.fixture(scope="module")
def client():
    init_engine()
    engine = get_engine()
    ChannelRow.__table__.create(bind=engine, checkfirst=True)
    # ★ 顺带把内核表（plugin_state / app_setting…）建起来：
    #   build_tool_map() 要读插件启停态才能算出 MCP 工具表，
    #   本测试要证的是「多一行 provides 就自动多一个工具」这条机械映射，缺表就测不了。
    SQLModel.metadata.create_all(bind=engine, checkfirst=True)
    app = create_app()
    yield TestClient(app)
    engine.dispose()


@pytest.fixture(autouse=True)
def _memory_tmpdir(tmp_path, monkeypatch):
    """把文件层记忆挪到 pytest 的临时目录（autouse：没有一条测试能碰到真 data/）。"""
    monkeypatch.setenv("CHANNELS_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setenv("CHANNELS_NET_ALLOW_HOSTS", "127.0.0.1,localhost")
    yield


@pytest.fixture(autouse=True)
def _clean():
    engine = get_engine()
    with declare_scope(Session(engine), "channels") as s:
        for row in s.exec(select(ChannelRow)).all():
            s.delete(row)
        s.commit()
    yield


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {create_access_token('admin')}"}


def _mk(client, auth, **kw):
    """建通道。★ api_style 只对 A/local 路线默认成 echo —— B 路线的合法值是 a2a/mcp/agui，
    给个跨路线的默认值会把「路线配对」这条判据测歪。"""
    body = {"name": "测试通道", "type": "provider"}
    if str(kw.get("type", "provider")) in ("provider", "local"):
        body["api_style"] = "echo"
    body.update(kw)
    r = client.post(BASE, json=body, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _transport(handler):
    """把一个函数装成 httpx 的传输层，返回可以替换 `open_client` 的工厂。"""
    mock = httpx.MockTransport(handler)

    def factory(timeout):
        return httpx.Client(transport=mock, timeout=timeout)

    return factory


# ═════════════════════════ 1. 自检与鉴权 ═════════════════════════


def test_health_reports_layers(client):
    r = client.get(f"{BASE}/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["memory_writable"] is True
    assert body["api_styles"] == {"A": ["openai", "echo", "stub"], "B": ["a2a", "mcp", "agui"]}
    assert "127.0.0.1" in body["net_allow_hosts"]
    assert "echo" in body["dev_only_styles"]


def test_endpoints_require_auth(client):
    assert client.get(BASE).status_code == 401
    assert client.get(f"{BASE}/files").status_code == 401
    assert client.get(f"{BASE}/probe").status_code == 401


def test_manifest_declares_provides_and_emits(client):
    r = client.get(f"{BASE}/manifest")
    assert r.status_code == 200
    mf = r.json()
    assert mf["id"] == "channels"
    assert mf["api"]["base"] == BASE
    assert "channels.message.send" in mf["provides"]
    assert "channels.message.received" in mf["emits"]


# ═════════════════════════ 2. 注册表（身份层） ═════════════════════════


def test_create_provider_channel_shape(client, auth):
    out = _mk(client, auth, name="Claude 外部", channel_id="ch_claude_ext_01",
              endpoint="http://127.0.0.1:3000/v1", model="claude-sonnet", auth_ref="env:FAKE_KEY")
    assert out["channel_id"] == "ch_claude_ext_01"
    assert out["route"] == "A" and out["route_impl"] == "provider_gateway"
    assert out["memory_path"] == "data/memory/ch_claude_ext_01.jsonl"
    assert out["unread"] == 0 and out["last_seq"] == 0 and out["memory_exists"] is False
    # ★ 密钥只进不出：出参只有引用与「配没配上」
    assert out["auth_ref"] == "env:FAKE_KEY"
    assert out["auth_ready"] is False
    assert "api_key" not in json.dumps(out)


def test_auto_channel_id_from_name_and_duplicate(client, auth):
    out = _mk(client, auth, name="DeepSeek API")
    assert out["channel_id"].startswith("ch_deepseek_api")
    r = client.post(BASE, json={"name": "另一个", "channel_id": out[
        "channel_id"], "api_style": "echo"}, headers=auth
    )
    assert r.status_code == 409


def test_illegal_channel_id_is_rejected(client, auth):
    for bad in ("../etc/passwd", "CH-UPPER", "-lead", "有中文", "a" * 70):
        r = client.post(BASE, json={
            "name": "x", "channel_id": bad, "api_style": "echo"}, headers=auth
        )
        assert r.status_code == 422, (bad, r.text)


def test_type_route_pairing_is_enforced(client, auth):
    r = client.post(BASE, json={"name": "怪", "type": "provider", "route": "local"}, headers=auth)
    assert r.status_code == 422 and "local" in r.text
    r = client.post(BASE, json={"name": "怪2", "type": "local", "route": "B"}, headers=auth)
    assert r.status_code == 422
    r = client.post(BASE, json={
        "name": "怪3", "type": "provider", "api_style": "nope"}, headers=auth
    )
    assert r.status_code == 422


def test_unknown_config_key_is_rejected(client, auth):
    r = client.post(BASE, json={"name": "脏配置", "api_style": "echo", "config": {
        "temprature": 0.9}}, headers=auth
    )
    assert r.status_code == 422 and "temprature" in r.text


def test_endpoint_outside_allowlist_is_rejected(client, auth):
    r = client.post(
        BASE,
        json={
            "name": "直连",
            "type": "provider",
            "endpoint": "https://api.openai.com/v1",
            "model": "gpt"
        },
        headers=auth,
    )
    assert r.status_code == 422
    assert "CHANNELS_NET_ALLOW_HOSTS" in r.text  # ★ 拒绝必须带上怎么放开


def test_local_channel_defaults_to_archive_only(client, auth):
    out = _mk(client, auth, name="本地云昔", channel_id="ch_lo", type="local")
    assert out["route"] == "local" and out["route_impl"] == "local_loop"
    r = client.post(f"{BASE}/ch_lo/messages", json={"text": "记一条"}, headers=auth)
    # 本地路线 send 默认只存档不投递（对话循环在 /api/v1/ai-chat）
    assert r.status_code == 201, r.text
    assert r.json()["delivered"] is False
    assert client.get(f"{BASE}/ch_lo/memory", headers=auth).json()["good_lines"] == 1


def test_list_sorts_and_counts(client, auth):
    _mk(client, auth, name="静默通道")  # 没说过话 → 垫后
    talk = _mk(client, auth, name="活跃通道", channel_id="ch_talk", api_style="echo")
    client.post(f"{BASE}/{talk['channel_id']}/messages/inbound", json={
        "text": "有人说话"}, headers=auth
    )
    r = client.get(BASE, headers=auth)
    assert r.status_code == 200
    body = r.json()
    ids = [c["channel_id"] for c in body["items"]]
    assert ids[0] == "ch_talk", ids
    assert body["total"] == 2
    assert body["counts"]["unread_total"] == 1
    assert body["counts"]["by_route"]["A"] == 2


def test_patch_disable_and_clear_refs(client, auth):
    out = _mk(client, auth, name="开关", auth_ref="env:FAKE_KEY")
    cid = out["channel_id"]
    r = client.patch(f"{BASE}/{cid}", json={"enabled": False, "auth_ref": ""}, headers=auth)
    assert r.status_code == 200
    assert r.json()["enabled"] is False and r.json()["auth_ref"] is None
    r = client.post(f"{BASE}/{cid}/messages", json={"text": "喂"}, headers=auth)
    assert r.status_code == 503


# ═════════════════════════ 3. 消息层（echo 路线，不出网） ═════════════════════════


def test_send_echo_writes_two_line_jsonl(client, auth):
    _mk(client, auth, name="回声", channel_id="ch_echo")
    r = client.post(f"{BASE}/ch_echo/messages", json={"text": "你好"}, headers=auth)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["delivered"] is True
    assert body["sent"]["message"]["payload"]["text"] == "你好"
    assert body["replies"][0]["message"]["payload"]["text"] == "echo:你好"
    assert body["sent"]["seq"] == 1 and body["replies"][0]["seq"] == 2
    assert body["last_seq"] == 2
    assert memory.read_page("ch_echo")["count"] == 2
    # ★ 落盘字段名必须是契约的（`from` 而不是 `from_`）
    lines = (memory.memory_dir() / "ch_echo.jsonl").read_text(encoding="utf-8").splitlines()
    assert set(json.loads(lines[0]).keys()) == ENVELOPE_KEYS
    assert set(json.loads(lines[0])["message"].keys()) == MESSAGE_KEYS


def test_history_paging_and_contract_shape(client, auth):
    _mk(client, auth, name="翻页", channel_id="ch_page")
    for i in range(5):
        client.post(f"{BASE}/ch_page/messages", json={"text": f"第{i}句"}, headers=auth)
    r = client.get(f"{BASE}/ch_page/messages", headers=auth).json()
    assert r["count"] == 10 and r["bad_lines"] == 0
    assert [e["seq"] for e in r["items"]] == list(range(1, 11))
    for env in r["items"]:
        assert set(env.keys()) == ENVELOPE_KEYS
        assert set(env["message"].keys()) == MESSAGE_KEYS
    r2 = client.get(f"{BASE}/ch_page/messages?after=6&limit=3", headers=auth).json()
    assert [e["seq"] for e in r2["items"]] == [7, 8, 9]
    assert r2["next_after"] == 9
    r3 = client.get(f"{BASE}/ch_page/messages?before=4", headers=auth).json()
    assert [e["seq"] for e in r3["items"]] == [1, 2, 3]
    r4 = client.get(f"{BASE}/ch_page/messages?limit=2&order=desc", headers=auth).json()
    assert [e["seq"] for e in r4["items"]] == [10, 9]


def test_bad_line_is_reported_not_fatal(client, auth):
    _mk(client, auth, name="坏行", channel_id="ch_bad")
    client.post(f"{BASE}/ch_bad/messages", json={"text": "正常"}, headers=auth)
    path = memory.memory_dir() / "ch_bad.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write("{这不是 JSON}\n")
    r = client.get(f"{BASE}/ch_bad/messages", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2 and body["bad_lines"] == 1


def test_send_to_local_route_stores_without_delivery(client, auth):
    _mk(client, auth, name="本进程", channel_id="ch_lo", type="local")
    r = client.post(f"{BASE}/ch_lo/messages", json={"text": "记一条"}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["delivered"] is False
    assert r.json()["replies"] == []
    assert client.get(f"{BASE}/ch_lo/messages", headers=auth).json()["count"] == 1


def test_stub_channel_send_is_honest_503(client, auth):
    _mk(client, auth, name="占位", channel_id="ch_stub", api_style="stub")
    r = client.post(f"{BASE}/ch_stub/messages", json={"text": "在吗"}, headers=auth)
    assert r.status_code == 503
    body = r.json()
    assert "尚未接入" in (body.get("detail") or "")
    # 失败也要留在历史里：1 条发出 + 1 条 ok=false
    hist = client.get(f"{BASE}/ch_stub/messages", headers=auth).json()
    assert hist["count"] == 2
    assert hist["items"][-1]["ok"] is False


def test_broadcast_channel_refuses_outbound(client, auth):
    _mk(client, auth, name="广播站", channel_id="ch_bc", channel_class="broadcast")
    r = client.post(f"{BASE}/ch_bc/messages", json={"text": "喊话"}, headers=auth)
    assert r.status_code == 409
    r2 = client.post(f"{BASE}/ch_bc/messages/inbound", json={"text": "广播内容"}, headers=auth)
    assert r2.status_code == 201


# ═════════════════════════ 4. 入站与未读 ═════════════════════════


def test_inbound_unread_and_mark_read(client, auth):
    _mk(client, auth, name="邻居", channel_id="ch_nb", type="a2a", endpoint="a2a://127.0.0.1:9999/")
    for i in range(3):
        r = client.post(f"{BASE}/ch_nb/messages/inbound", json={"text": f"消息{i}"}, headers=auth)
        assert r.status_code == 201
    assert client.get(f"{BASE}/ch_nb", headers=auth).json()["unread"] == 3
    r = client.post(f"{BASE}/ch_nb/read", headers=auth)
    assert r.json()["unread"] == 0
    r2 = client.post(
        f"{BASE}/ch_nb/messages/inbound", json={"text": "补录", "notify": False}, headers=auth
    )
    assert r2.json()["unread"] == 0
    assert client.get(f"{BASE}/ch_nb", headers=auth).json()["last_seq"] == 4


def test_inbound_error_envelope_keeps_reason(client, auth):
    _mk(client, auth, name="报错邻居", channel_id="ch_err", type="a2a", endpoint="a2a://127.0.0.1:9999/")
    r = client.post(
        f"{BASE}/ch_err/messages/inbound",
        json={"text": "", "ok": False, "error": "对端 500", "sender": "汐瑶"},
        headers=auth,
    )
    assert r.status_code == 201
    env = r.json()["envelope"]
    assert env["ok"] is False and env["error"] == "对端 500"
    assert env["message"]["from"] == "汐瑶"


def test_unknown_channel_404(client, auth):
    assert client.get(f"{BASE}/ch_none", headers=auth).status_code == 404
    assert client.post(f"{BASE}/ch_none/messages", json={"text": "x"}, headers=auth).status_code == 404
    assert client.post(f"{BASE}/ch_none/read", headers=auth).status_code == 404


# ═════════════════════════ 5. A 路线真打上游（mock 传输层） ═════════════════════════


def _openai_ok(request: httpx.Request) -> httpx.Response:
    global LAST_REQUEST
    LAST_REQUEST = {
        "url": str(request.url),
        "auth": request.headers.get("authorization"),
        "body": json.loads(request.content.decode("utf-8")),
    }
    return httpx.Response(
        200,
        json={
            "model": "deepseek-chat",
            "choices": [{"message": {
                "role": "assistant", "content": "收到"}, "finish_reason": "stop"}
            ],
            "usage": {"total_tokens": 21},
        },
    )


def test_route_a_openai_builds_request_and_parses(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "sk-super-secret-1234")
    monkeypatch.setattr(route_a, "open_client", _transport(_openai_ok))
    _mk(client, auth, name="网关", channel_id="ch_gw",
        endpoint="http://127.0.0.1:3000/v1", model="deepseek-chat",
        auth_ref="env:FAKE_KEY", system_prompt="你是一个测试助手", api_style="openai")
    r = client.post(f"{BASE}/ch_gw/messages", json={"text": "第一条"}, headers=auth)
    assert r.status_code == 201, r.text
    reply = r.json()["replies"][0]
    assert reply["message"]["payload"]["text"] == "收到"
    assert reply["message"]["payload"]["meta"]["usage"]["total_tokens"] == 21
    # 请求构造是真代码：URL 拼接、Bearer 头、system + user 两条消息
    assert LAST_REQUEST["url"] == "http://127.0.0.1:3000/v1/chat/completions"
    assert LAST_REQUEST["auth"] == "Bearer sk-super-secret-1234"
    msgs = LAST_REQUEST["body"]["messages"]
    assert msgs[0] == {"role": "system", "content": "你是一个测试助手"}
    assert msgs[-1] == {"role": "user", "content": "第一条"}
    assert LAST_REQUEST["body"]["model"] == "deepseek-chat"
    # 第二轮：历史里应有上一轮问答，且按 user/assistant 交替
    r2 = client.post(f"{BASE}/ch_gw/messages", json={"text": "第二条"}, headers=auth)
    assert r2.status_code == 201
    roles = [m["role"] for m in LAST_REQUEST["body"]["messages"]]
    assert roles == ["system", "user", "assistant", "user"], roles


def test_route_a_secret_never_leaves(client, auth, monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "sk-leave-me-alone-9999")
    _mk(client, auth, name="掩码", channel_id="ch_mask", endpoint="http://127.0.0.1:3000/v1",
        model="m", auth_ref="env:FAKE_KEY", api_style="openai")
    blob = json.dumps(client.get(f"{BASE}/ch_mask", headers=auth).json(), ensure_ascii=False)
    assert "sk-leave-me-alone-9999" not in blob
    assert "••••" in blob  # 只给末四位


def test_route_a_upstream_500_becomes_502_and_is_recorded(client, auth, monkeypatch):
    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream exploded")

    monkeypatch.setattr(route_a, "open_client", _transport(boom))
    _mk(client, auth, name="炸上游", channel_id="test_boom", endpoint="http://127.0.0.1:3000/v1",
        model="m", api_style="openai")
    r = client.post(f"{BASE}/test_boom/messages", json={"text": "喂"}, headers=auth)
    assert r.status_code == 502, r.text
    assert "500" in r.text or "upstream" in r.text
    hist = client.get(f"{BASE}/test_boom/messages", headers=auth).json()
    assert hist["count"] == 2
    assert hist["items"][0]["direction"] == "out" and hist["items"][0]["ok"] is True
    assert hist["items"][1]["direction"] == "in" and hist["items"][1]["ok"] is False
    assert "500" in (hist["items"][1]["error"] or "")


def test_route_a_unreachable_upstream_is_502(client, auth, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(route_a, "open_client", _transport(refuse))
    _mk(client, auth, name="连不上", channel_id="ch_refuse", endpoint="http://127.0.0.1:3000/v1",
        model="m", api_style="openai")
    r = client.post(f"{BASE}/ch_refuse/messages", json={"text": "喂"}, headers=auth)
    assert r.status_code == 502
    assert "连不上" in r.text


def test_route_a_probe_lists_models(client, auth, monkeypatch):
    def models(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "deepseek-chat"}, {"id": "gpt-4o-mini"}]})

    monkeypatch.setattr(route_a, "open_client", _transport(models))
    _mk(client, auth, name="探网关", channel_id="ch_probe", endpoint="http://127.0.0.1:3000/v1",
        model="m", api_style="openai")
    body = client.get(f"{BASE}/ch_probe/probe", headers=auth).json()
    assert body["reachable"] is True
    assert body["detail"]["models"] == ["deepseek-chat", "gpt-4o-mini"]
    allp = client.get(f"{BASE}/probe", headers=auth).json()
    assert allp["ok_count"] == 1 and allp["fail_count"] == 0


# ═════════════════════════ 6. B 路线（A2A / MCP / AG-UI） ═════════════════════════


def test_route_b_a2a_send_and_parse_artifacts(client, auth, monkeypatch):
    seen = {}

    def a2a(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "1",
                "result": {
                    "task": {
                        "id": "t1",
                        "status": {"state": "completed"},
                        "artifacts": [{"parts": [{
                            "text": "邻居答完了", "mediaType": "text/plain"}]}
                        ],
                    }
                },
            },
        )

    monkeypatch.setattr(route_b, "open_client", _transport(a2a))
    out = _mk(client, auth, name="bidiu", channel_id="ch_bidiu", type="a2a",
              endpoint="http://127.0.0.1:9902/")
    assert out["route"] == "B" and out["route_impl"] == "mcp_a2a_agui" and out["api_style"] == "a2a"
    r = client.post(f"{BASE}/ch_bidiu/messages", json={"text": "在吗"}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["replies"][0]["message"]["payload"]["text"] == "邻居答完了"
    # ★ 会话连续性靠 contextId=channel_id（不带就等于每次都是陌生人）
    assert seen["body"]["method"] == "SendMessage"
    assert seen["body"]["params"]["contextId"] == "ch_bidiu"
    assert seen["body"]["params"]["message"]["parts"][0]["text"] == "在吗"


def test_route_b_a2a_failed_state_marks_error(client, auth, monkeypatch):
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "result": {"task": {
                "status": {"state": "failed", "message": {"parts": [{"text": "我这边炸了"}]}}}}},
        )

    monkeypatch.setattr(route_b, "open_client", _transport(failing))
    _mk(client, auth, name="坏邻居", channel_id="ch_bad_nb", type="a2a", endpoint="http://127.0.0.1:9902/")
    r = client.post(f"{BASE}/ch_bad_nb/messages", json={"text": "hi"}, headers=auth)
    assert r.status_code == 201
    env = r.json()["replies"][0]
    assert env["ok"] is False and "failed" in (env["error"] or "")


def test_route_b_sse_framed_response_is_parsed(client, auth, monkeypatch):
    def sse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='event: message\ndata: {"jsonrpc":"2.0","result":{"task":{"status":{"state":"completed"},'
                 '"artifacts":[{"parts":[{"text":"SSE 帧里的话"}]}]}}}\n\n',
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(route_b, "open_client", _transport(sse))
    _mk(client, auth, name="SSE 邻居", channel_id="ch_sse", type="a2a", endpoint="http://127.0.0.1:9902/")
    r = client.post(f"{BASE}/ch_sse/messages", json={"text": "hi"}, headers=auth)
    assert r.json()["replies"][0]["message"]["payload"]["text"] == "SSE 帧里的话"


def test_route_b_mcp_tools_call(client, auth, monkeypatch):
    seen = {}

    def tools_call(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "result": {"content": [{
                "type": "text", "text": "工具输出"}], "isError": False}
            },
        )

    monkeypatch.setattr(route_b, "open_client", _transport(tools_call))
    out = _mk(client, auth, name="MCP 通道", channel_id="ch_mcp", type="a2a",
              endpoint="mcp://127.0.0.1/mcp/search", config={"tool": "search", "arg_key": "query"})
    assert out["api_style"] == "mcp"
    r = client.post(f"{BASE}/ch_mcp/messages", json={"text": "关键词"}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["replies"][0]["message"]["payload"]["text"] == "工具输出"
    assert seen["body"]["method"] == "tools/call"
    assert seen["body"]["params"] == {"name": "search", "arguments": {"query": "关键词"}}


def test_route_b_mcp_is_error_is_recorded_as_failure(client, auth, monkeypatch):
    def err(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": {
            "isError": True, "content": [{"type": "text", "text": "参数不对"}]}})

    monkeypatch.setattr(route_b, "open_client", _transport(err))
    _mk(client, auth, name="MCP 报错", channel_id="ch_mcp_err", type="a2a",
        endpoint="mcp://127.0.0.1/mcp/x", config={"tool": "x"})
    r = client.post(f"{BASE}/ch_mcp_err/messages", json={"text": "hi"}, headers=auth)
    assert r.status_code == 201
    env = r.json()["replies"][0]
    assert env["ok"] is False and env["message"]["kind"] == "tool_call"


def test_route_b_agui_is_inbound_only(client, auth):
    out = _mk(client, auth, name="AGUI 邻居", channel_id="ch_agui", type="a2a",
              endpoint="agui://127.0.0.1/runs")
    assert out["api_style"] == "agui"
    r = client.post(f"{BASE}/ch_agui/messages", json={"text": "hi"}, headers=auth)
    assert r.status_code == 503
    assert "/agui" in r.text  # 错误里直接告诉调用方该走哪个门


def test_agui_inbound_merges_text_deltas(client, auth):
    _mk(client, auth, name="AGUI 入站", channel_id="ch_agui2", type="a2a", endpoint="agui://127.0.0.1/runs")
    events = [
        {"type": "RUN_STARTED", "threadId": "t", "runId": "r"},
        {"type": "TEXT_MESSAGE_START", "messageId": "m1", "role": "assistant"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m1", "delta": "你"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m1", "delta": "好"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m1", "delta": "，主人"},
        {"type": "TEXT_MESSAGE_END", "messageId": "m1"},
        {"type": "TOOL_CALL_START", "toolCallId": "c1", "toolCallName": "search"},
        {"type": "TOOL_CALL_ARGS", "toolCallId": "c1", "delta": '{"q":"x"}'},
        {"type": "TOOL_CALL_END", "toolCallId": "c1"},
        {
            "type": "CUSTOM",
            "name": "channel.card",
            "value": {"ui_component": "ag-ui/action-card", "props": {"k": 1}},
        },
        {"type": "RUN_FINISHED", "threadId": "t", "runId": "r"},
    ]
    r = client.post(f"{BASE}/ch_agui2/agui", json={
        "events": events, "thread_id": "t-1"}, headers=auth
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["accepted"] == len(events)
    stored = body["stored"]
    # 5 个文本帧 → 1 条完整消息；再加 tool_call 与 card 各一条
    assert [e["message"]["kind"] for e in stored] == ["text", "tool_call", "card"], stored
    assert stored[0]["message"]["payload"]["text"] == "你好，主人"
    assert stored[1]["message"]["payload"]["name"] == "search"
    assert stored[2]["message"]["payload"]["ui_component"] == "ag-ui/action-card"
    assert client.get(f"{BASE}/ch_agui2", headers=auth).json()["unread"] == 3

    proj = client.get(f"{BASE}/ch_agui2/agui", headers=auth).json()
    types = [e["type"] for e in proj["events"]]
    assert "TEXT_MESSAGE_CONTENT" in types and "TOOL_CALL_START" in types and "CUSTOM" in types


# ═════════════════════════ 7. 能力层（Component as Tool） ═════════════════════════


def test_component_invoke_requires_declaration(client, auth):
    _mk(client, auth, name="无能力", channel_id="ch_c1", api_style="echo",
        components=[{"ui_component": "ag-ui/slider", "name": "滑块", "invoke": True}])
    lst = client.get(f"{BASE}/ch_c1/components", headers=auth).json()
    assert lst["invokable"] is False
    assert lst["items"][0]["invoke"] is False
    r = client.post(
        f"{BASE}/ch_c1/components/invoke",
        json={"ui_component": "ag-ui/slider", "args": {"v": 3}},
        headers=auth,
    )
    assert r.status_code == 409


def test_component_invoke_round_trip(client, auth):
    _mk(client, auth, name="有能力", channel_id="ch_c2", api_style="echo",
        capabilities=["component.invoke"],
        components=[{"ui_component": "ag-ui/slider", "name": "滑块", "invoke": True}])
    lst = client.get(f"{BASE}/ch_c2/components", headers=auth).json()
    assert lst["invokable"] is True and lst["items"][0]["invoke"] is True
    r = client.post(
        f"{BASE}/ch_c2/components/invoke",
        json={"ui_component": "ag-ui/slider", "args": {"v": 3}},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    kinds = [e["message"]["kind"] for e in body["envelopes"]]
    assert kinds == ["tool_call", "tool_call"]
    assert body["envelopes"][0]["message"]["payload"]["state"] == "pending"
    assert body["envelopes"][1]["message"]["payload"]["state"] == "done"
    assert body["result"]["name"] == "ag-ui/slider"


def test_component_invoke_unknown_component(client, auth):
    _mk(client, auth, name="错组件", channel_id="ch_c3", api_style="echo",
        capabilities=["component.invoke"], components=[{"ui_component": "ag-ui/a", "invoke": True}])
    r = client.post(
        f"{BASE}/ch_c3/components/invoke", json={"ui_component": "ag-ui/nope", "args": {}}, headers=auth
    )
    assert r.status_code == 404


def test_component_declared_false_blocks_invoke(client, auth):
    _mk(client, auth, name="只读组件", channel_id="ch_c4", api_style="echo",
        capabilities=["component.invoke"], components=[{"ui_component": "ag-ui/view", "invoke": False}])
    lst = client.get(f"{BASE}/ch_c4/components", headers=auth).json()
    assert lst["invokable"] is True and lst["items"][0]["invoke"] is False
    r = client.post(
        f"{BASE}/ch_c4/components/invoke", json={"ui_component": "ag-ui/view", "args": {}}, headers=auth
    )
    assert r.status_code == 409, r.text


# ═════════════════════════ 8. 生命周期（三等公民） ═════════════════════════


def test_archive_restore_flow(client, auth):
    _mk(client, auth, name="归档我", channel_id="ch_arch")
    assert client.post(f"{BASE}/ch_arch/archive", headers=auth).json()["archived"] is True
    assert [c["channel_id"] for c in client.get(BASE, headers=auth).json()["items"]] == []
    arc = client.get(BASE, params={"archived": True}, headers=auth).json()["items"]
    assert [c["channel_id"] for c in arc] == ["ch_arch"]
    assert client.post(f"{BASE}/ch_arch/restore", headers=auth).json()["archived"] is False


def test_ephemeral_auto_archive_on_read(client, auth):
    _mk(client, auth, name="临时推演", channel_id="ch_tmp", channel_class="ephemeral",
        config={"ttl_minutes": 60})
    cid = "ch_tmp"
    client.post(f"{BASE}/{cid}/messages/inbound", json={"text": "想过"}, headers=auth)
    engine = get_engine()
    with declare_scope(Session(engine), "channels") as s:
        row = s.get(ChannelRow, cid)
        row.last_message_at = datetime.now(UTC) - timedelta(hours=2)
        s.add(row)
        s.commit()
    body = client.get(BASE, headers=auth).json()
    assert body["total"] == 0, body
    assert client.get(f"{BASE}/{cid}", headers=auth).json()["archived"] is True


def test_ephemeral_keep_flag_blocks_auto_archive(client, auth):
    _mk(client, auth, name="保留的临时", channel_id="ch_keep", channel_class="ephemeral",
        config={"ttl_minutes": 1, "keep": True})
    client.post(f"{BASE}/ch_keep/messages/inbound", json={"text": "留着"}, headers=auth)
    engine = get_engine()
    with declare_scope(Session(engine), "channels") as s:
        row = s.get(ChannelRow, "ch_keep")
        row.last_message_at = datetime.now(UTC) - timedelta(days=3)
        s.add(row)
        s.commit()
    assert client.get(f"{BASE}/ch_keep", headers=auth).json()["archived"] is False
    r = client.post(f"{BASE}/ch_keep/restore", params={"keep": False}, headers=auth)
    assert r.status_code == 200 and r.json()["kept"] is False


# ═════════════════════════ 9. 会话层与删除 ═════════════════════════


def test_memory_files_and_delete_keeps_history(client, auth):
    _mk(client, auth, name="留史", channel_id="ch_hist", api_style="echo")
    client.post(f"{BASE}/ch_hist/messages", json={"text": "说过话"}, headers=auth)
    files = client.get(f"{BASE}/files", headers=auth).json()
    assert files["writable"] is True
    assert [f["channel_id"] for f in files["files"]] == ["ch_hist"]
    assert files["registered"] == 1

    assert client.delete(f"{BASE}/ch_hist", headers=auth).status_code == 204
    # 默认保留文件：成为孤儿，仍能在档案里看到
    after = client.get(f"{BASE}/files", headers=auth).json()
    assert [f["channel_id"] for f in after["files"]] == ["ch_hist"]
    assert after["registered"] == 0

    _mk(client, auth, name="复活", channel_id="ch_hist", api_style="echo")
    hist = client.get(f"{BASE}/ch_hist/messages", headers=auth).json()
    assert hist["count"] == 2  # ★ 同名通道重新注册即接上旧会话（跨模型可携带的那条理由）
    assert client.delete(f"{BASE}/ch_hist", params={"purge": True}, headers=auth).status_code == 204
    assert [f["channel_id"] for f in client.get(f"{BASE}/files", headers=auth).json()["files"]] == []


def test_memory_stats_endpoint(client, auth):
    _mk(client, auth, name="统计", channel_id="ch_stat", api_style="echo")
    client.post(f"{BASE}/ch_stat/messages", json={"text": "一条"}, headers=auth)
    body = client.get(f"{BASE}/ch_stat/memory", headers=auth).json()
    assert body["exists"] is True and body["good_lines"] == 2 and body["bad_lines"] == 0
    assert body["memory_path"] == "data/memory/ch_stat.jsonl"


def test_seeded_channels_are_not_auto_created(client, auth):
    """注册表不预置任何通道：通道必须由人或 AI 显式建（不给前端造「看起来已接入」的假数据）。"""
    assert client.get(BASE, headers=auth).json()["total"] == 0


# ═════════════════════════ 10. 与既有机制的咬合 ═════════════════════════


def test_capabilities_reach_the_registry_and_mcp(client, auth):
    """T18 判据的落地证明：模块多一行 provides → 注册表与 MCP 工具表各自动一条，零登记。

    ★ 为什么不去打 /api/v1/catalog：那需要 catalog 的表，跨模块建表是把耦合种进测试。
      注册表（app.state.modules）才是 catalog 的输入源，MCP 工具表是它的下游投影，
      两端都查到才算「机械映射」真的通了。
    """
    _mk(client, auth, name="目录联动", channel_id="ch_cat")
    mods = {m["id"]: m for m in client.get("/api/v1/modules", headers=auth).json()["modules"]}
    assert "channels" in mods
    provides = set(mods["channels"]["provides"])
    assert "channels.message.send" in provides
    assert "channels.channel.list" in provides

    from modules.mcp.mcp_server import build_tool_map

    names = {t.name for t in build_tool_map()}
    ch_tools = {n for n in names if n.startswith("channels_")}
    assert "channels_message_send" in ch_tools, sorted(ch_tools)


def test_every_provided_capability_maps_to_a_real_route(client):
    """★ 双向不撒谎：provides 的每一条都必须 ① 摊出工具 ② 工具路径真有一条路由。

    两个失败方向都咬过人：
      · 声明了却摊不出（动词表缺词）⇒ AI 看得见能力、调不到（本轮实测踩到 send/invoke）；
      · 摊得出但路径没有对应路由 ⇒ 幽灵工具，调用必 404（countdown 404 的同款根因）。
    """
    from modules.mcp.registry_adapter import derive_tool

    mf = client.get(f"{BASE}/manifest").json()
    base = mf["api"]["base"]
    # ★ 用聚合 OpenAPI 当路由真相，而不是翻 app.routes：
    #   模块路由挂在 _IncludedRouter/Mount 里，`route.path` 不是最终全路径，
    #   直接比对会把 14 条全判成幽灵（假红）。openapi 的 paths 才是对外契约。
    spec = client.app.openapi()
    live = {(p, m.upper()) for p, ops in (spec.get("paths") or {}).items() for m in ops}
    missing_tool, ghost = [], []
    for cap in mf["provides"]:
        tool = derive_tool(cap, base, "channels", mf["api"].get("tools") or {})
        if tool is None:
            missing_tool.append(cap)
            continue
        if (tool.path, tool.method.upper()) not in live:
            ghost.append(f"{cap} → {tool.method} {tool.path}")
    assert not missing_tool, f"这些能力被 derive_tool 静默丢弃（动词表缺词）：{missing_tool}"
    assert not ghost, f"这些工具指向不存在的路由（幽灵工具）：{ghost}"


def test_events_are_published_to_the_bus(client, auth):
    """发进总线的话题必须与 manifest.emits 对得上（前端靠 /events/subscribe 收增量）。

    ★ 判据用真实总线的 `_history`，不 mock、不自建 EventBus：
      全局 `event_bus` 才是 create_app 登记 publishers 的那一个——
      另起一个实例的话，「emits 没声明就该被拒」这条永远测不到。
    """
    from core.events import UndeclaredPublication, event_bus

    _mk(client, auth, name="事件", channel_id="ch_evt", api_style="echo")
    client.post(f"{BASE}/ch_evt/messages", json={"text": "hi"}, headers=auth)
    client.post(f"{BASE}/ch_evt/messages/inbound", json={"text": "push"}, headers=auth)

    seen = [e["topic"] for e in event_bus._history if e["source"] == "channels"]
    assert "channels.channel.created" in seen, seen
    assert "channels.message.sent" in seen, seen
    assert "channels.message.received" in seen, seen

    # ★ 声明是唯一许可：发一个没声明的 topic 必须当场被拒（事件不会流出去）
    with pytest.raises(UndeclaredPublication):
        event_bus.publish("channels.message.not_declared", {}, source="channels")


def test_every_emitted_topic_is_declared_in_manifest(client, auth):
    """运行时发出去的 topic ⊆ manifest.emits（漏声明的那条会静默发不出去，比报错更难查）。"""
    from core.events import event_bus

    declared = set(client.get(f"{BASE}/manifest").json().get("emits") or [])
    assert declared, "manifest.emits 不能为空——事件契约是副屏增量的唯一来源"
    used = {e["topic"] for e in event_bus._history if e["source"] == "channels"}
    assert used <= declared, f"发了未声明的 topic：{sorted(used - declared)}"
