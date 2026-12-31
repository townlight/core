# Townlight Core — Agent-Ready Standard v1.0 API Reference

Townlight Core `v1.3.0.dev5` ships `townlight_core.agent_ready`, a reusable single-process Level 0–3 library (stdlib + FastAPI/Pydantic, zero database or Docker dependency) implementing the [ForkCommons Agent-Ready Standard v1.0](https://github.com/forkcommons/.github/blob/main/docs/AGENT-READY-STANDARD.md).

Host Townlight modules mount `mount_agent_ready(...)` once, supply `/health`, and supply operator web UI controls.

## Mounting Helper

```python
from pathlib import Path
from townlight_core.agent_ready import (
    AgentAccessStore,
    load_policy_from_env,
    mount_agent_ready,
)

store = AgentAccessStore(
    Path("/path/to/agent-access.json"),
    valid_scopes=("read", "schedule_read"),
    default_policy=load_policy_from_env("TOWNLIGHT"),
)

mount_agent_ready(
    app,
    product_name="Townlight Module",
    version="1.0.0",
    summary="Short description of public data and operator controls.",
    store=store,
    require_operator=require_operator_dependency,
    public_routes=("/health", "/api/v1/public/catalog"),
    mcp_tools={"module_health": ("read", "Return module health.", lambda: {"ok": True})},
)
```

`require_operator` must be a FastAPI dependency that authenticates a human operator/admin session and enforces CSRF on state-changing routes.

## Environment Policy Defaults

`load_policy_from_env(prefix="TOWNLIGHT")` reads:

| Variable | Default | Notes |
|---|---|---|
| `<PREFIX>_PUBLIC_AGENTS_ENABLED` | `true` | Public discovery and read-only endpoints |
| `<PREFIX>_AI_TRAINING_ALLOWED` | `false` | Emits `ai-train=no` by default |
| `<PREFIX>_DELEGATED_AGENTS_ENABLED` | `false` | Delegated MCP access off until operator enables |
| `<PREFIX>_AGENT_RATE_LIMIT_PER_MINUTE` | `60` | Clamped to `1..=600` |

Unrecognized boolean strings log a warning and fail closed to `false`.

## Public Discovery Endpoints (Level 0 / Level 2)

| Method | Path | Description |
|---|---|---|
| `GET` | `/robots.txt` | Emits `Content-Signal` with `Allow` rules ahead of `Disallow`. |
| `GET` | `/llms.txt` | Machine-readable Markdown summary of public and operator surfaces. |
| `GET` | `/api/v1/public/openapi.json` | Filtered public-only OpenAPI schema (no staff/admin/agent routes, no `securitySchemes`, pruned `$ref`s). |

## Operator Controls (Human Session Only — Level 3)

All operator routes run `assert_human_only_route` and reject `tl_agent_...` Bearer tokens with `403`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/v1/agent/policy` | Read current agent access policy. |
| `PUT` | `/api/v1/agent/policy` | Update `public_agents_enabled`, `ai_training_allowed`, `delegated_agents_enabled`, `rate_limit_per_minute`. |
| `GET` | `/api/v1/agent/tokens` | List token summaries (never raw secrets). |
| `POST` | `/api/v1/agent/tokens` | Mint scoped, expirable `tl_agent_<id>.<secret>` Bearer token (returned once). |
| `DELETE` | `/api/v1/agent/tokens/{token_id}` | Immediately revoke a token. |
| `GET` | `/api/v1/agent/audit` | Persisted authenticated tool-read audit log, in-memory `rejected_summary`, and `ping_count`. |

## Delegated MCP Endpoint (Level 3)

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/agent/mcp` | JSON-RPC 2.0 MCP endpoint (`2025-06-18`). Returns `403 delegated_agents_disabled` until enabled; `405` + `Allow: POST` on non-POST methods. |

Supported JSON-RPC methods: `initialize`, `notifications/*` (`202`), `ping` (in-memory counter, never evicts audit entries), `tools/list`, `tools/call`.

## Human-Only Gate Helper

Call `assert_human_only_route(request)` on municipal publication windows, policy updates, and token administration routes so delegated `tl_agent_...` Bearer tokens are refused with `403`.
