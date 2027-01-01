# Townlight Core — Agent-Ready Standard v1.0 API Reference

Townlight Core `v1.3.0.dev7` ships `townlight_core.agent_ready`, a reusable single-process Level 0–3 library (stdlib + FastAPI/Pydantic, no running database or Docker needed) implementing the [ForkCommons Agent-Ready Standard v1.0](https://github.com/forkcommons/.github/blob/main/docs/AGENT-READY-STANDARD.md).

The `v1.3.0.dev7` wheel is a library package (`agent_readiness_level: 1` in `install-manifest.json`): it ships reusable Level 0–3 building blocks rather than a standalone hosted service. Host Townlight modules mount `mount_agent_ready(...)` once, supply `/health`, and supply operator web UI controls.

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
| `public_routes` | `("/health",)` | Drives `/llms.txt`, the filtered public OpenAPI allowlist, and the public policy/rate-limit middleware. Non-slash entries match exact paths or `{param}` templates only (`/m/{id}` matches `/m/5`, not `/m/5/edit`); slash-ending entries match prefixes (`/public/` matches `/public` and `/public/x`). |
| `enforce_public_policy` | `True` | Controls whether the middleware blocks matched public routes (`public_routes`, `openapi_allowed_exact`, `openapi_allowed_prefixes`) with `403 public_agents_disabled` when `public_agents_enabled` is `false`. `/llms.txt` and `/api/v1/public/openapi.json` always check `public_agents_enabled` directly and return `403 public_agents_disabled` when off, regardless of this flag. `/health` stays exempt. |
| `public_rate_limit` | `True` | Applies a per-client sliding-window limit (`rate_limit_per_minute`, default `60`) to discovery endpoints and matched public routes, returning `429 public_rate_limited` with `Retry-After`. Keyed by the direct client IP (`request.client.host`); behind a reverse proxy, configure proxy-level rate limiting or ASGI client-IP forwarding. `/health` stays exempt. |
| `openapi_allowed_exact` / `openapi_allowed_prefixes` | `None` | Additional exact/template paths or prefixes included in `/api/v1/public/openapi.json` and protected by the same public policy/rate-limit middleware. |
| `openapi_denied_prefixes` | `None` | Additional private prefixes excluded from `/api/v1/public/openapi.json` and from public policy/rate-limit matching (staff/admin/agent prefixes are always denied; a candidate matching a denied prefix is skipped, except that paths escaping a static directory or containing `..`, drive-colon, or Windows short-name segments are treated as fail-closed public). |

Public OpenAPI filtering uses `_matches_openapi_path` (literal route-template matching, normalizing FastAPI `{name:path}` converters to OpenAPI's `{name}` form, so a template such as `/m/{id}` never expands to a private route name like `/m/settings`). The public policy/rate-limit middleware uses `matches_public_path`, which checks raw paths literally (without stripping whitespace or rewriting backslashes) and decoded/normalized forms (percent-decoding, POSIX `normpath` on raw and decoded paths, backslash collapsing, duplicate-slash collapsing, `;` parameter stripping, Windows drive-stripped `ntpath` normalization, and fail-closed Windows-style lowercase/ADS/trailing-dot/space spellings compared against lowercase route entries) against allowed public entries, skipping any candidate that matches a denied prefix. A private-looking prefix that normalizes to a public file (for example `/api/staff/../../public/x`) is therefore still enforced by the OFF switch and rate limit, while genuinely private paths remain denied. Paths that escape a static directory mounted at `/` or another mount address (for example `/../static/public/x`, `/files/../static/public/x`, `/files/%2e%2e/static/public/x`, `/files/..%5Cstatic/public/x`, `/files/z/../../static/public/x`, Windows drive-colon spellings such as `/files/c:public/x`, or Windows 8.3 short-name segments such as `/files/PUBLIC~1/x` and `/files/ADOPTE~1.TXT`) are checked before candidate matching and treated as fail-closed public so the OFF switch and rate limit still apply. Because that check runs first, a path with such a segment is treated as public even if it also carries a denied prefix (for example `/api/staff/a/../b` or `/api/staff/docs/C:/x`); this never exposes a private route and only keeps the OFF switch and rate limit in force. It treats `"/"` as an exact root route. `strip_root_prefix()` strips trailing CR/LF, collapses leading duplicate slashes, and handles trailing-slash `root_path` values, so `%0A`-suffixed and mounted/path-prefixed public paths still enforce the OFF switch and rate limit while `/health` stays exempt. The Windows-style colon rule is deliberately fail-closed: if `/items` is a public route, a path such as `/items:purge` is also treated as public and blocked when public agents are off (it never opens a private route). Settings are read from the `AgentAccessStore` sidecar via Starlette's threadpool so blocking file I/O does not stall the async event loop.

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

Public discovery endpoints and configured `public_routes` share a per-client sliding-window rate limiter (`rate_limit_per_minute`, default `60`) and return `429 public_rate_limited` with `Retry-After` when exceeded. The limiter is keyed by direct client IP (`request.client.host`) with a bounded LRU table (1024 keys) that evicts stale or least-recently-used non-blocked clients first so an actively blocked client is not reset under key pressure. `/health` is exempt.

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

Every authenticated call (except `ping`) is persisted to the bounded audit log using the Standard field name `path_or_tool`, including `mcp:notifications/*` (`202`). Rate-limited MCP calls persist at most one `mcp:rate_limited` (`429`) audit entry per token per 60-second window; additional 429s increment `rejected_summary.rate_limited_429` in memory so rate-limited floods cannot evict tool-read records from the 250-entry audit log. Blocking store I/O in the async MCP handler runs in Starlette's threadpool. Legacy sidecar files that stored audit entries under `target` are still read. Malformed JSON (including deeply nested payloads) returns a JSON-RPC parse error (`400` / `-32700`), and non-finite, non-scalar, or non-UTF-8 JSON-RPC `id` values return `-32600` instead of HTTP 500; audit/tool labels are UTF-8 sanitized and bounded.

## Human-Only Gate Helper

Call `assert_human_only_route(request)` on municipal publication windows, policy updates, and token administration routes so delegated `tl_agent_...` Bearer tokens are refused with `403`. The gate inspects every `Authorization` header (including duplicate or comma-combined values) and splits `Bearer` from the token on any whitespace, so tab-separated or multi-header `tl_agent_...` tokens are also refused.

## Additional Exports

- `SlidingWindowRateLimiter` — bounded in-memory per-client sliding-window limiter (`check(key, limit_per_minute=...) -> (allowed, retry_after_seconds)`) with LRU eviction that prefers non-blocked clients.
- `matches_public_path(path, *, allowed_exact, allowed_prefixes, denied_prefixes, root_path=None)` — public path matcher used by the public OFF switch and rate-limit middleware (public OpenAPI filtering uses `_matches_openapi_path` for literal route-template matching).
- `assert_public_agents_enabled(store)` — raises `403 public_agents_disabled` when public agents are off.
