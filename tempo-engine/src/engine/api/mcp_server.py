"""Tempo Chat MCP gate — a remote Streamable-HTTP MCP server mounted on the
engine (Tempo Chat PRD, MCP extension).

It exposes ONE checked tool, `ask_tempo`, plus a read-only `list_clients` for
discovery. `ask_tempo` runs exactly the `/v1/chat` loop (`run_chat`), so every
C1 guarantee holds over MCP too: the client is bound server-side (the caller
names a slug, the answering model never chooses), every number is checked, and
the turn is logged with a `kind="mcp"` principal. The raw per-tool reads are
deliberately NOT exposed — a connected model could otherwise state an
unverified number.

Mounting (official `mcp` SDK v2, `mcp.server.MCPServer`): `app.mount("/mcp",
BearerGate(mcp.streamable_http_app(streamable_http_path="/"), keys))` serves the
endpoint at `/mcp/`. A mounted sub-app's lifespan never runs, so `app.py`'s own
lifespan enters `mcp.session_manager.run()`. Auth is a static bearer key
(`TEMPO_MCP_API_KEYS`); unset ⇒ the endpoint is never mounted.
"""

from __future__ import annotations

import hmac
import os
import uuid
from dataclasses import dataclass
from typing import Protocol

import asyncpg
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from engine.chat.agent import ChatResult, run_chat
from engine.chat.data import PgChatData, resolve_scope
from engine.chat.log import record_turn
from engine.chat.scope import ChatScope, Principal, allowed_tools
from engine.chat.tools import ToolContext
from engine.llm.client import LmStudioClient, LmStudioConfig, LmStudioError, LmStudioUnreachable

# ─── Backend (so the tool handlers are testable without Postgres) ────────────


class Backend(Protocol):
    def chat_ready(self) -> bool: ...
    async def resolve(self, slug: str) -> ChatScope | None: ...
    def context(self, scope: ChatScope) -> ToolContext: ...
    def client(self) -> LmStudioClient: ...
    async def record(
        self, *, conversation_id: str, scope: ChatScope, principal: Principal, question: str, result: ChatResult
    ) -> None: ...
    async def clients(self) -> list[tuple[str, str, str]]: ...


@dataclass
class PgBackend:
    """Production backend over the engine's read-only pool and chat config."""

    pool: asyncpg.Pool
    config: LmStudioConfig

    def chat_ready(self) -> bool:
        return bool(self.config.model)

    async def resolve(self, slug: str) -> ChatScope | None:
        return await resolve_scope(self.pool, slug)

    def context(self, scope: ChatScope) -> ToolContext:
        return ToolContext(scope=scope, data=PgChatData(self.pool))

    def client(self) -> LmStudioClient:
        return LmStudioClient(self.config)

    async def record(
        self, *, conversation_id: str, scope: ChatScope, principal: Principal, question: str, result: ChatResult
    ) -> None:
        await record_turn(
            self.pool,
            conversation_id=conversation_id,
            scope=scope,
            principal=principal,
            question=question,
            result=result,
        )

    async def clients(self) -> list[tuple[str, str, str]]:
        rows = await self.pool.fetch("SELECT slug, name, north_star FROM clients ORDER BY name")
        return [(r["slug"], r["name"], r["north_star"]) for r in rows]


_backend: Backend | None = None


def install_backend(backend: Backend) -> None:
    """Set the process backend (`app.py` on start-up; tests inject a fake)."""
    global _backend
    _backend = backend


def get_backend() -> Backend:
    if _backend is None:
        raise RuntimeError("MCP backend not initialised — call install_backend() in the API lifespan")
    return _backend


# ─── The server and its two tools ────────────────────────────────────────────

mcp = MCPServer(
    "Tempo Chat",
    instructions=(
        "Tanya analis Tempo tentang satu klien Buzzohero. Panggil list_clients untuk melihat slug yang "
        "tersedia, lalu ask_tempo(client_slug, question). Jawaban berasal dari data klien melalui alat "
        "baca-saja, dan setiap angka diperiksa terhadap data sebelum dikembalikan."
    ),
)


def _err(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


@mcp.tool(
    description=(
        "Tanyakan sesuatu tentang satu klien dan dapatkan jawaban yang sudah diperiksa angkanya. "
        "Argumen: client_slug (dari list_clients), question (Bahasa/English), conversation_id opsional. "
        "Mengembalikan teks jawaban dan structured_content {reply, verified, unverified_numerals, "
        "tool_calls, conversation_id, client, duration_s}. verified=false berarti ada angka yang belum "
        "terverifikasi — periksa sebelum dibagikan ke klien."
    )
)
async def ask_tempo(client_slug: str, question: str, conversation_id: str | None = None) -> CallToolResult:
    backend = get_backend()
    scope = await backend.resolve(client_slug)
    if scope is None:
        return _err(f"Tidak ada klien dengan slug '{client_slug}'. Panggil list_clients untuk melihat yang tersedia.")
    if not backend.chat_ready():
        return _err("Chat belum dikonfigurasi di server (LM_STUDIO_CHAT_MODEL belum di-set).")

    principal = Principal(kind="mcp")
    try:
        result = await run_chat(
            client=backend.client(),
            ctx=backend.context(scope),
            allowed=allowed_tools(principal, scope),
            history=[{"role": "user", "content": question}],
        )
    except LmStudioUnreachable as exc:
        return _err(f"Model chat tidak dapat dihubungi: {exc}")
    except LmStudioError as exc:
        return _err(f"Model chat mengembalikan galat: {exc}")

    conversation_id = conversation_id or uuid.uuid4().hex
    await backend.record(
        conversation_id=conversation_id, scope=scope, principal=principal, question=question, result=result
    )

    text = result.reply
    if not result.verified:
        text += (
            "\n\n[Peringatan] Angka belum terverifikasi: "
            f"{', '.join(result.unverified_numerals)}. Periksa sebelum dibagikan ke klien."
        )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "reply": result.reply,
            "verified": result.verified,
            "unverified_numerals": result.unverified_numerals,
            "tool_calls": result.tool_calls,
            "conversation_id": conversation_id,
            "client": {"slug": scope.client_slug, "name": scope.client_name, "north_star": scope.north_star},
            "duration_s": result.duration_s,
        },
        is_error=False,
    )


@mcp.tool(
    description=(
        "Daftar klien yang tersedia (slug, nama, bintang utara) untuk dipakai sebagai client_slug di "
        "ask_tempo. Hanya untuk penemuan — tidak mengembalikan metrik apa pun."
    )
)
async def list_clients() -> CallToolResult:
    rows = await get_backend().clients()
    lines = [f"- {slug}: {name} (bintang utara {ns})" for slug, name, ns in rows] or ["(belum ada klien)"]
    return CallToolResult(
        content=[TextContent(type="text", text="\n".join(lines))],
        structured_content={"clients": [{"slug": s, "name": n, "north_star": ns} for s, n, ns in rows]},
    )


# ─── Auth gate and config ────────────────────────────────────────────────────


class BearerGate:
    """Pure-ASGI wrapper: rejects any request to the mount that does not carry
    `Authorization: Bearer <key>` matching one of the configured keys. The MCP
    SDK's own auth is OAuth-oriented and `ctx.headers` is never identity, so the
    gate sits in front of the whole mount (PRD MCP extension, §9.3)."""

    def __init__(self, app: object, keys: tuple[str, ...]) -> None:
        self.app = app
        self._keys = tuple(k.encode() for k in keys)

    async def __call__(self, scope: dict, receive: object, send: object) -> None:  # type: ignore[override]
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # type: ignore[operator]
            return
        header = dict(scope.get("headers") or {}).get(b"authorization", b"").decode("latin-1")
        token = header[7:].encode() if header.startswith("Bearer ") else b""
        ok = bool(token) and any(hmac.compare_digest(token, k) for k in self._keys)
        if not ok:
            body = b'{"error":"unauthorized"}'
            await send(  # type: ignore[operator]
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})  # type: ignore[operator]
            return
        await self.app(scope, receive, send)  # type: ignore[operator]


def mcp_api_keys() -> tuple[str, ...]:
    return tuple(k.strip() for k in os.environ.get("TEMPO_MCP_API_KEYS", "").split(",") if k.strip())


def mcp_enabled() -> bool:
    """The MCP gate is mounted only when at least one key is configured."""
    return bool(mcp_api_keys())


def mcp_allowed_hosts() -> list[str]:
    """Host allowlist for the SDK's transport security (it 421s behind a
    hostname otherwise). Defaults to localhost for local dev. The single value
    `*` turns the host check off entirely (see `mcp_transport_security`)."""
    hosts = [h.strip() for h in os.environ.get("TEMPO_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return hosts or ["127.0.0.1", "localhost"]


def mcp_transport_security() -> TransportSecuritySettings:
    """The transport security for the mount. `TEMPO_MCP_ALLOWED_HOSTS=*` disables
    the DNS-rebinding host check — handy when the engine runs on a GPU box behind
    a tunnel whose hostname changes (e.g. a quick cloudflared URL). The bearer
    gate is still the real protection; the host check only guards browsers
    against DNS rebinding, which a non-browser MCP client is not subject to."""
    hosts = mcp_allowed_hosts()
    if hosts == ["*"]:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(allowed_hosts=hosts)
