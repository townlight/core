# Townlight Core — Agent-Ready Standard v1.0 API Reference

Townlight Core `v1.3.0.dev5` ships `townlight_core.agent_ready`, a reusable single-process Level 0–3 library (stdlib + FastAPI/Pydantic, no running database or Docker needed) implementing the [ForkCommons Agent-Ready Standard v1.0](https://github.com/forkcommons/.github/blob/main/docs/AGENT-READY-STANDARD.md).

The `v1.3.0.dev5` wheel is a library package (`agent_readiness_level: 1` in `install-manifest.json`): it ships reusable Level 0–3 building blocks rather than a standalone hosted service. Host Townlight modules mount `mount_agent_ready(...)` once, supply `/health`, and supply operator web UI controls.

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

### Mounting Options

| Keyword | Default | Behavior |
|---|---|---|
| `public_routes` | `("/health",)` | Drives `/llms.txt`, the filtered public OpenAPI allowlist, and the public policy/rate-limit middleware. Non-slash entries match exact paths; slash-ending entries match prefixes. |
| `enforce_public_policy` | `True` | When `public_agents_enabled` is `false`, returns `403 public_agents_disabled` for `/llms.txt`, `/api/v1/public/openapi.json`, and configured `public_routes` (except `/health`). |
| `public_rate_limit` | `True` | Applies a per-client sliding-window limit (`rate_limit_per_minute`, default `60`) to discovery endpoints and `public_routes`, returning `429 public_rate_limited` with `Retry-After`. `/health` stays exempt. |
| `openapi_allowed_exact` / `openapi_allowed_prefixes` | `None` | Additional exact paths or prefixes included in `/api/v1/public/openapi.json`. |
| `openapi_denied_prefixes` | `None` | Additional private prefixes excluded from `/api/v1/public/openapi.json` (staff/admin/agent prefixes are always denied). |

## Environment Policy Defaults

`load_policy_from_env(prefix="TOWNLIGHT")` reads:

| Variable | Default | Notes |
|---|---|---|
| `<PREFIX>_PUBLIC_AGENTS_ENABLED` | `true` | Public discovery (`/robots.txt`, `/llms.txt`, `/api/v1/public/openapi.json`) and configured `public_routes`. When `false`, `/robots.txt` emits `Disallow: /` and `Content-Signal: search=no, ai-input=no, ai-train=no`; discovery endpoints and `public_routes` return `403 public_agents_disabled`; `/health` stays `200` and operator routes remain available to authenticated human operators. |
| `<PREFIX>_AI_TRAINING_ALLOWED` | `false` | Emits `ai-train=no` by default. |
| `<PREFIX>_DELEGATED_AGENTS_ENABLED` | `false` | Delegated MCP access off until operator enables. |
| `<PREFIX>_AGENT_RATE_LIMIT_PER_MINUTE` | `60` | Valid range `1..=600`; values outside `1..=600` reset to `60` (not clamped). |

Unrecognized boolean strings log a warning and fail closed to `false`.

## Public Discovery Endpoints (Level 0 / Level 2)

| Method | Path | Description |
|---|---|---|
| `GET` | `/robots.txt` | Emits `Content-Signal` with `Allow` rules ahead of `Disallow`; emits `Disallow: /` when public agents are off. |
| `GET` | `/llms.txt` | Machine-readable Markdown summary of public and operator surfaces (includes current `ai-input` / `ai-train` status). Returns `403 public_agents_disabled` when public agents are off. |
| `GET` | `/api/v1/public/openapi.json` | Filtered public-only OpenAPI schema (no staff/admin/agent routes, no `securitySchemes`, pruned `$ref`s). Includes `public_routes` (non-slash exact paths; slash-ending prefixes) and excludes denied prefixes. Returns `403 public_agents_disabled` when public agents are off. |

Public discovery endpoints and configured `public_routes` share a per-client sliding-window rate limiter (`rate_limit_per_minute`, default `60`) and return `429 public_rate_limited` with `Retry-After` when exceeded. `/health` is exempt.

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

Every authenticated call (except `ping`) is persisted to the bounded audit log using the Standard field name `path_or_tool`, including `mcp:rate_limited` (`429`) and `mcp:notifications/*` (`202`). Legacy sidecar files that stored audit entries under `target` are still read.

## Human-Only Gate Helper

Call `assert_human_only_route(request)` on municipal publication windows, policy updates, and token administration routes so delegated `tl_agent_...` Bearer tokens are refused with `403`.

## Additional Exports

- `SlidingWindowRateLimiter` — bounded in-memory per-client sliding-window limiter (`check(key, limit_per_minute=...) -> (allowed, retry_after_seconds)`).
- `assert_public_agents_enabled(store)` — raises `403 public_agents_disabled` when public agents are off.
