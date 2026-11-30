# Tempo Chat MCP gate — running it on the GPU box

The engine exposes Tempo Chat as a remote **MCP server** at `<engine-url>/mcp/`.
Because the answers come from a **local Qwen in LM Studio** and from the local
Postgres, the engine runs **where LM Studio and the data already are** (the GPU
box), and only the MCP endpoint is exposed to the internet through a tunnel.

A connecting MCP client (Claude, Claude Code, any agent) calls one checked tool,
`ask_tempo(client_slug, question)`, and gets a number-checked answer; the raw
per-tool reads are not exposed, so nothing bypasses the gate.

## Prerequisites (on the GPU box)

- The engine's Postgres is up and its read-only role is bootstrapped
  (`scripts/bootstrap_engine_role.py`), and `insight.*` migrations applied.
- LM Studio is running with the chat model loaded (`lms ls` shows its id).
- Engine deps installed: `cd tempo-engine && uv sync`.

## 1. Configure (env, e.g. `tempo-engine/.env`)

```bash
# Database the engine reads (read-only role) + writes insight.* to
TEMPO_ENGINE_DATABASE_URL=postgres://tempo_engine:...@localhost:5432/tempo

# The local chat model (answers need this). URL defaults to localhost:1234.
LM_STUDIO_CHAT_MODEL=qwen/qwen3-27b        # exact id from `lms ls`
# LM_STUDIO_CHAT_URL=http://localhost:1234/v1

# MCP gate: a STRONG bearer key (comma-separated to allow several / rotation).
# Generate one: `openssl rand -hex 32`  (or `python -c "import secrets;print(secrets.token_hex(32))"`)
TEMPO_MCP_API_KEYS=<paste-a-strong-key-here>

# Host check: your tunnel hostname(s), or `*` to turn the host check off for a
# quick tunnel whose hostname changes (the bearer key is still the protection).
TEMPO_MCP_ALLOWED_HOSTS=*
```

With `TEMPO_MCP_API_KEYS` unset the engine mounts **no** MCP endpoint at all.

## 2. Run the engine

```bash
cd tempo-engine
# macOS/Linux:
uv run python scripts/run_api.py --host 0.0.0.0 --port 8001
# Windows: .venv\Scripts\python.exe scripts\run_api.py --host 0.0.0.0 --port 8001
```

`--host 0.0.0.0` so the tunnel can reach it. Check it is armed:

```bash
curl -s http://localhost:8001/healthz | python -m json.tool | grep -A2 '"mcp"'
# -> "mcp": { "enabled": true, "path": "/mcp/" }  and "chat".model set
```

## 3. Expose it through a tunnel

A quick Cloudflare tunnel (no account needed) gives an HTTPS URL:

```bash
cloudflared tunnel --url http://localhost:8001
# -> https://<random>.trycloudflare.com   (your MCP endpoint is .../mcp/)
```

The MCP endpoint is then `https://<random>.trycloudflare.com/mcp/`. For a
**stable** hostname use a named cloudflared tunnel (or ngrok/tailscale) and set
`TEMPO_MCP_ALLOWED_HOSTS` to that host instead of `*`.

## 4. Point an MCP client at it

Claude Code:

```bash
claude mcp add --transport http tempo https://<host>/mcp/ \
  --header "Authorization: Bearer <your-key>"
```

Any client: Streamable-HTTP transport, URL `https://<host>/mcp/`, header
`Authorization: Bearer <your-key>`. Then call `list_clients`, then
`ask_tempo(client_slug, question)`.

## 5. Verify end to end

```bash
# No key -> 401 (the bearer gate)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<host>/mcp/ \
  -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'

# Valid key + MCP initialize -> 200
curl -s -X POST https://<host>/mcp/ \
  -H "Authorization: Bearer <your-key>" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

## Security

- The bearer key + the tunnel's TLS are the protection. Keep the key secret;
  **never commit it**. Rotate by listing several keys and removing old ones.
- Every turn is logged to `insight.chat_turns` with a `kind:"mcp"` principal.
- This is C1: no per-user scoping yet — anyone with the key can ask about any
  client (like an AM in the dashboard). Per-role scoping is C2.
