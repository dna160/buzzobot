"""Tempo Chat MCP gate — tests (PRD MCP extension).

The `ask_tempo`/`list_clients` handlers are tested directly against a
`FakeBackend` (FakeChatData + a scripted `LmStudioClient` on an
`httpx.MockTransport`), the bearer gate as a pure-ASGI app, and the server's
advertised tool list. The Streamable-HTTP wire is covered by the live curl
smoke in the plan, not here.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date

import httpx

from engine.api import mcp_server as M
from engine.api.mcp_server import BearerGate, ask_tempo, list_clients
from engine.chat.data import FakeChatData
from engine.chat.scope import ChatScope
from engine.chat.tools import ToolContext
from engine.llm import client as llm_client
from engine.llm.client import LmStudioClient, LmStudioConfig
from engine.ports.tempo_read import RollupRow


def shop_scope(slug: str = "acme", name: str = "Acme") -> ChatScope:
    return ChatScope(
        client_slug=slug, tenant_id="t-acme", agency_id="ag-1", client_name=name,
        north_star="shop", currency="IDR", timezone="UTC",
    )


def _window(end: date, n: int) -> list[date]:
    return [date.fromordinal(end.toordinal() - i) for i in range(n - 1, -1, -1)]


def _rows(days: list[date]) -> list[RollupRow]:
    return [
        RollupRow(day=d, campaign_id="c1", campaign_name="Kampanye A", adgroup_id=None,
                  adgroup_name=None, spend=100_000.0, impressions=10_000, clicks=200,
                  conversions=10, conversion_value=500_000.0)
        for d in days
    ]


def ads_fake() -> FakeChatData:
    end = date(2026, 10, 10)
    return FakeChatData(dates=_window(end, 40), rollup=_rows(_window(end, 10)))


def _mk_client(monkeypatch, handler) -> LmStudioClient:
    client = LmStudioClient(LmStudioConfig(model="qwen-test", base_url="http://local/v1", reasoning_effort="low"))
    shared = llm_client._LoopShared(
        semaphore=asyncio.Semaphore(1),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(llm_client, "_shared", lambda config: shared)
    return client


def _assistant(message: dict) -> httpx.Response:
    finish = message.pop("finish_reason", "stop")
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}],
                                     "usage": {"prompt_tokens": 5, "completion_tokens": 5}})


def _tool_call(name: str, args: dict, cid: str = "c1") -> dict:
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class FakeBackend:
    def __init__(self, scope, data, client, *, ready: bool = True, clients=None):
        self._scope = scope
        self._data = data
        self._client = client
        self._ready = ready
        self._clients = clients if clients is not None else [("acme", "Acme", "shop")]
        self.recorded: list[dict] = []

    def chat_ready(self) -> bool:
        return self._ready

    async def resolve(self, slug: str):
        return self._scope if (self._scope and slug == self._scope.client_slug) else None

    def context(self, scope) -> ToolContext:
        return ToolContext(scope=scope, data=self._data)

    def client(self) -> LmStudioClient:
        return self._client

    async def record(self, **kw) -> None:
        self.recorded.append(kw)

    async def clients(self):
        return list(self._clients)


# ─── ask_tempo ───────────────────────────────────────────────────────────────


async def test_ask_tempo_returns_verified_structured_reply(monkeypatch):
    responses = [
        _tool_call("ads_performance", {"end_date": "2026-10-10"}),
        {"content": "Belanja minggu ini Rp700.000."},
    ]
    client = _mk_client(monkeypatch, lambda req: _assistant(dict(responses.pop(0))))
    backend = FakeBackend(shop_scope(), ads_fake(), client)
    M.install_backend(backend)

    res = await ask_tempo(client_slug="acme", question="Bagaimana belanja minggu ini?")
    assert res.is_error is False
    sc = res.structured_content
    assert sc["verified"] is True and sc["unverified_numerals"] == []
    assert sc["client"] == {"slug": "acme", "name": "Acme", "north_star": "shop"}
    assert sc["tool_calls"][0]["name"] == "ads_performance"
    assert sc["conversation_id"] and len(backend.recorded) == 1
    assert "Rp700.000" in res.content[0].text


async def test_ask_tempo_flags_unverified_but_does_not_error(monkeypatch):
    responses = [
        _tool_call("ads_performance", {"end_date": "2026-10-10"}),
        {"content": "GMV Rp41.000.000.000."},   # invented
        {"content": "GMV Rp42.000.000.000."},   # still invented after the retry
    ]
    client = _mk_client(monkeypatch, lambda req: _assistant(dict(responses.pop(0))))
    M.install_backend(FakeBackend(shop_scope(), ads_fake(), client))

    res = await ask_tempo(client_slug="acme", question="Berapa GMV?")
    assert res.is_error is False  # a flagged answer is returned, not errored
    assert res.structured_content["verified"] is False
    assert res.structured_content["unverified_numerals"] == ["42.000.000.000"]
    assert "belum terverifikasi" in res.content[0].text.lower()


async def test_ask_tempo_unknown_client_is_error(monkeypatch):
    client = _mk_client(monkeypatch, lambda req: _assistant({"content": "x"}))
    M.install_backend(FakeBackend(shop_scope("acme"), ads_fake(), client))
    res = await ask_tempo(client_slug="ghost", question="hi")
    assert res.is_error is True and "ghost" in res.content[0].text


async def test_ask_tempo_chat_not_configured_is_error(monkeypatch):
    client = _mk_client(monkeypatch, lambda req: _assistant({"content": "x"}))
    M.install_backend(FakeBackend(shop_scope(), ads_fake(), client, ready=False))
    res = await ask_tempo(client_slug="acme", question="hi")
    assert res.is_error is True and "LM_STUDIO_CHAT_MODEL" in res.content[0].text


# ─── list_clients ────────────────────────────────────────────────────────────


async def test_list_clients_returns_rows(monkeypatch):
    client = _mk_client(monkeypatch, lambda req: _assistant({"content": "x"}))
    M.install_backend(FakeBackend(shop_scope(), ads_fake(), client,
                                  clients=[("acme", "Acme", "shop"), ("bardi", "BARDI", "shop")]))
    res = await list_clients()
    assert res.is_error in (False, None)
    slugs = [c["slug"] for c in res.structured_content["clients"]]
    assert slugs == ["acme", "bardi"]
    assert "bardi" in res.content[0].text


# ─── Bearer gate ─────────────────────────────────────────────────────────────


async def test_bearer_gate_rejects_missing_and_wrong_token():
    async def inner(scope, receive, send):
        inner.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    inner.called = False
    gate = BearerGate(inner, ("secret",))
    sent = {"status": 0}

    async def send(msg):
        if msg["type"] == "http.response.start":
            sent["status"] = msg["status"]

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    # no header
    await gate({"type": "http", "headers": []}, receive, send)
    assert sent["status"] == 401 and inner.called is False
    # wrong token
    await gate({"type": "http", "headers": [(b"authorization", b"Bearer nope")]}, receive, send)
    assert sent["status"] == 401 and inner.called is False
    # right token
    await gate({"type": "http", "headers": [(b"authorization", b"Bearer secret")]}, receive, send)
    assert sent["status"] == 200 and inner.called is True


# ─── Server wiring ───────────────────────────────────────────────────────────


async def test_server_exposes_the_two_tools():
    names = {t.name for t in await M.mcp.list_tools()}
    assert names == {"ask_tempo", "list_clients"}


def test_mcp_disabled_by_default(monkeypatch):
    monkeypatch.delenv("TEMPO_MCP_API_KEYS", raising=False)
    assert M.mcp_enabled() is False
    monkeypatch.setenv("TEMPO_MCP_API_KEYS", "a,b")
    assert M.mcp_enabled() is True and M.mcp_api_keys() == ("a", "b")


def test_transport_security_wildcard_disables_host_check(monkeypatch):
    monkeypatch.setenv("TEMPO_MCP_ALLOWED_HOSTS", "*")
    ts = M.mcp_transport_security()
    assert ts.enable_dns_rebinding_protection is False

    monkeypatch.setenv("TEMPO_MCP_ALLOWED_HOSTS", "tempo.example.com")
    ts2 = M.mcp_transport_security()
    assert ts2.allowed_hosts == ["tempo.example.com"]


def test_mcp_endpoint_over_http_gates_then_handshakes():
    """The whole stack over real HTTP: the bearer gate 401s an unauthenticated
    request, and a valid key + MCP `initialize` reaches the server (200). Proves
    the mount, the session manager and the gate wiring — no DB needed."""
    from contextlib import asynccontextmanager

    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    @asynccontextmanager
    async def lifespan(app):
        async with M.mcp.session_manager.run():
            yield

    asgi = M.mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(allowed_hosts=["testserver", "testserver:*"]),
    )
    root = Starlette(lifespan=lifespan)
    root.mount("/mcp", BearerGate(asgi, ("smoke-key",)))

    with TestClient(root) as client:
        no_auth = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert no_auth.status_code == 401
        handshake = client.post(
            "/mcp/",
            headers={
                "Authorization": "Bearer smoke-key",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}},
            },
        )
        assert handshake.status_code == 200
