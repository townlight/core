"""FastAPI router helpers for mounting Level 0-3 Agent-Ready routes."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, StrictInt
from starlette.concurrency import run_in_threadpool

from townlight_core.agent_ready.openapi import (
    DEFAULT_OPENAPI_EXACT,
    DEFAULT_PRIVATE_PREFIXES,
    DEFAULT_PUBLIC_PREFIXES,
    build_public_openapi,
    matches_public_path,
    strip_root_prefix,
)
from townlight_core.agent_ready.policy import (
    SlidingWindowRateLimiter,
    render_llms_txt,
    render_robots_txt,
)
from townlight_core.agent_ready.store import (
    AgentAccessStore,
    AgentStoreError,
    BearerAuthFailure,
)

MCP_PROTOCOL_VERSION = "2025-06-18"


class HumanOnlyAccessError(HTTPException):
    """Raised when an agent Bearer token attempts to call a human-only gate."""

    def __init__(self, detail: str = "This operation requires a human operator session.") -> None:
        super().__init__(status_code=403, detail=detail)


def assert_human_only_route(request: Request) -> None:
    """Reject delegated agent Bearer tokens on human-only municipal actions."""
    for raw in request.headers.getlist("authorization"):
        for header_part in raw.split(","):
            parts = header_part.strip().split(None, 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                continue
            token_part = parts[1].strip()
            if token_part.lower().startswith("tl_agent_"):
                raise HumanOnlyAccessError()


def assert_public_agents_enabled(store: AgentAccessStore) -> None:
    """Raise 403 when the operator has disabled public live-agent access."""
    if not store.policy().public_agents_enabled:
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "code": "public_agents_disabled",
                    "message": "Public agent access is disabled by the operator.",
                }
            },
        )


def _public_agents_disabled_response() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "error": {
                "code": "public_agents_disabled",
                "message": "Public agent access is disabled by the operator.",
            }
        },
    )


def _client_key(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class _PolicyPatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_agents_enabled: bool | None = None
    ai_training_allowed: bool | None = None
    delegated_agents_enabled: bool | None = None
    rate_limit_per_minute: StrictInt | None = None


class _CreateTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    scopes: list[str] = []
    ttl_seconds: StrictInt | None = None


def _mcp_error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _mcp_ok(rpc_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _sanitize_label(value: Any, limit: int = 80) -> str:
    """Return a UTF-8-safe, bounded label for audit entries and JSON-RPC errors."""
    text = value if isinstance(value, str) else str(value)
    cleaned = text.encode("utf-8", errors="replace").decode("utf-8")
    return cleaned[:limit]


def _valid_rpc_id(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def mount_agent_ready(
    app: FastAPI,
    *,
    product_name: str,
    version: str,
    summary: str,
    store: AgentAccessStore,
    require_operator: Callable[..., Any],
    public_routes: Sequence[str] = ("/health",),
    allow_robot_paths: Sequence[str] = ("/api/v1/public/", "/health", "/llms.txt"),
    disallow_robot_paths: Sequence[str] = ("/api/v1/agent/", "/api/staff/", "/api/admin/"),
    mcp_tools: dict[str, tuple[str, str, Callable[[], Any]]] | None = None,
    sitemap_url: str | None = None,
    docs_url: str | None = None,
    repository_url: str | None = None,
    enforce_public_policy: bool = True,
    public_rate_limit: bool = True,
    openapi_allowed_exact: Sequence[str] | None = None,
    openapi_allowed_prefixes: Sequence[str] | None = None,
    openapi_denied_prefixes: Sequence[str] | None = None,
) -> None:
    """Mount Level 0-3 Agent-Ready endpoints onto a FastAPI app.

    ``require_operator`` must be a FastAPI dependency that authenticates a human
    operator/admin session (and enforces CSRF on state-changing routes).
    ``mcp_tools`` maps ``tool_name -> (required_scope, description, handler)``.
    ``public_routes`` drives both ``/llms.txt`` and the filtered public OpenAPI
    allowlist, and is also protected by the operator's public-agent policy and
    polite per-client rate limit by default.
    """
    tools = mcp_tools or {}
    public_routes_tuple = tuple(public_routes)
    public_limiter = SlidingWindowRateLimiter()
    exact_routes = tuple(p for p in public_routes_tuple if p == "/" or not p.endswith("/"))
    prefix_routes = tuple(p for p in public_routes_tuple if p != "/" and p.endswith("/"))
    allowed_exact = tuple(
        dict.fromkeys(
            [
                *DEFAULT_OPENAPI_EXACT,
                *exact_routes,
                *(openapi_allowed_exact or ()),
            ]
        )
    )
    allowed_prefixes = tuple(
        dict.fromkeys(
            [
                *DEFAULT_PUBLIC_PREFIXES,
                *prefix_routes,
                *(openapi_allowed_prefixes or ()),
            ]
        )
    )
    denied_prefixes = tuple(
        dict.fromkeys(
            [
                *DEFAULT_PRIVATE_PREFIXES,
                *(openapi_denied_prefixes or ()),
            ]
        )
    )

    def _public_rate_limit_response(request: Request, policy_limit: int) -> JSONResponse | None:
        if not public_rate_limit:
            return None
        allowed, retry_after = public_limiter.check(
            _client_key(request),
            limit_per_minute=policy_limit,
        )
        if allowed:
            return None
        return JSONResponse(
            status_code=429,
            content={
                "error": {
                    "code": "public_rate_limited",
                    "message": "Too many public agent requests. Please slow down.",
                }
            },
            headers={"Retry-After": str(retry_after)},
        )

    if enforce_public_policy or public_rate_limit:

        @app.middleware("http")
        async def _agent_public_policy_middleware(request: Request, call_next: Any) -> Any:
            raw_path = request.scope.get("path") or request.url.path
            root_path = request.scope.get("root_path") or ""
            app_path = strip_root_prefix(raw_path, root_path)
            canonical_raw = (
                root_path.replace("\\", "/").rstrip("/") + app_path
                if root_path
                else app_path
            )
            if (
                app_path in ("/robots.txt", "/health", "/healthz")
                and raw_path in (app_path, canonical_raw)
            ):
                return await call_next(request)
            if (
                app_path in ("/llms.txt", "/api/v1/public/openapi.json")
                and raw_path in (app_path, canonical_raw)
            ):
                return await call_next(request)
            if matches_public_path(
                raw_path,
                allowed_exact=allowed_exact,
                allowed_prefixes=allowed_prefixes,
                denied_prefixes=denied_prefixes,
                root_path=root_path,
            ):
                policy = await run_in_threadpool(store.policy)
                if enforce_public_policy and not policy.public_agents_enabled:
                    return _public_agents_disabled_response()
                limited = _public_rate_limit_response(request, policy.rate_limit_per_minute)
                if limited is not None:
                    return limited
                # Store this app's own limiter object (not a bare boolean) so a
                # parent app mounted around this one cannot skip this app's
                # rate-limit check via shared request.state.
                request.state.agent_public_policy_checked = public_limiter
            return await call_next(request)

    @app.get("/robots.txt", include_in_schema=False)
    def _robots() -> PlainTextResponse:
        return PlainTextResponse(
            render_robots_txt(
                store.policy(),
                allow_paths=allow_robot_paths,
                disallow_paths=disallow_robot_paths,
                sitemap_url=sitemap_url,
            )
        )

    @app.get("/llms.txt", include_in_schema=False)
    def _llms(request: Request) -> Response:
        policy = store.policy()
        if not policy.public_agents_enabled:
            return _public_agents_disabled_response()
        if getattr(request.state, "agent_public_policy_checked", None) is not public_limiter:
            limited = _public_rate_limit_response(request, policy.rate_limit_per_minute)
            if limited is not None:
                return limited
        return PlainTextResponse(
            render_llms_txt(
                product_name=product_name,
                version=version,
                summary=summary,
                public_routes=public_routes_tuple,
                docs_url=docs_url,
                repository_url=repository_url,
                policy=policy,
            )
        )

    @app.get("/api/v1/public/openapi.json", include_in_schema=False)
    def _public_openapi(request: Request) -> Response:
        policy = store.policy()
        if not policy.public_agents_enabled:
            return _public_agents_disabled_response()
        if getattr(request.state, "agent_public_policy_checked", None) is not public_limiter:
            limited = _public_rate_limit_response(request, policy.rate_limit_per_minute)
            if limited is not None:
                return limited
        return JSONResponse(
            build_public_openapi(
                app,
                title=f"{product_name} Public API",
                version=version,
                allowed_exact=allowed_exact,
                allowed_prefixes=allowed_prefixes,
                denied_prefixes=denied_prefixes,
            )
        )

    @app.get(
        "/api/v1/agent/policy",
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _get_policy(operator: Any = Depends(require_operator)) -> dict[str, Any]:
        del operator
        return asdict(store.policy())

    @app.put(
        "/api/v1/agent/policy",
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _put_policy(
        body: _PolicyPatchBody,
        operator: Any = Depends(require_operator),
    ) -> dict[str, Any]:
        del operator
        try:
            updated = store.update_policy(
                public_agents_enabled=body.public_agents_enabled,
                ai_training_allowed=body.ai_training_allowed,
                delegated_agents_enabled=body.delegated_agents_enabled,
                rate_limit_per_minute=body.rate_limit_per_minute,
            )
        except AgentStoreError as exc:
            raise HTTPException(status_code=422 if exc.kind == "validation" else 500, detail=str(exc)) from exc
        return asdict(updated)

    @app.get(
        "/api/v1/agent/tokens",
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _list_tokens(operator: Any = Depends(require_operator)) -> dict[str, Any]:
        del operator
        return {"tokens": [asdict(t) for t in store.list_tokens()]}

    @app.post(
        "/api/v1/agent/tokens",
        status_code=201,
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _create_token(
        body: _CreateTokenBody,
        operator: Any = Depends(require_operator),
    ) -> dict[str, Any]:
        actor = str(operator) if operator is not None else "operator"
        try:
            summary_obj, bearer = store.create_token(
                name=body.name,
                scopes=body.scopes,
                ttl_seconds=body.ttl_seconds,
                created_by=actor,
            )
        except AgentStoreError as exc:
            raise HTTPException(status_code=422 if exc.kind == "validation" else 500, detail=str(exc)) from exc
        return {"token": asdict(summary_obj), "bearer_token": bearer}

    @app.delete(
        "/api/v1/agent/tokens/{token_id}",
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _revoke_token(
        token_id: str,
        operator: Any = Depends(require_operator),
    ) -> dict[str, Any]:
        del operator
        try:
            revoked = store.revoke_token(token_id)
        except AgentStoreError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if revoked is None:
            raise HTTPException(status_code=404, detail="Agent token not found.")
        return {"token": asdict(revoked)}

    @app.get(
        "/api/v1/agent/audit",
        dependencies=[Depends(assert_human_only_route)],
        include_in_schema=False,
    )
    def _get_audit(operator: Any = Depends(require_operator)) -> dict[str, Any]:
        del operator
        return store.audit_snapshot()

    @app.api_route(
        "/api/v1/agent/mcp",
        methods=["GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"],
        include_in_schema=False,
    )
    def _mcp_wrong_method() -> JSONResponse:
        return JSONResponse(
            status_code=405,
            content={"error": {"code": "method_not_allowed", "message": "MCP endpoint supports only POST."}},
            headers={"Allow": "POST"},
        )

    @app.post("/api/v1/agent/mcp", include_in_schema=False)
    async def _mcp_post(request: Request) -> Response:
        auth_result = await run_in_threadpool(
            store.authenticate_bearer, request.headers.get("authorization")
        )
        if isinstance(auth_result, BearerAuthFailure):
            await run_in_threadpool(store.record_rejected, auth_result.code)
            headers = {"Retry-After": str(auth_result.retry_after_secs)} if auth_result.retry_after_secs else {}
            return JSONResponse(
                status_code=auth_result.status,
                content={"error": {"code": auth_result.code, "message": auth_result.message}},
                headers=headers,
            )

        async def _audit(path_or_tool: str, outcome: str, status_code: int) -> None:
            await run_in_threadpool(
                store.record_audit,
                token_id=auth_result.token_id,
                token_name=auth_result.token_name,
                method="POST",
                path_or_tool=path_or_tool,
                outcome=outcome,
                status_code=status_code,
            )

        retry_after = await run_in_threadpool(store.check_rate_limit, auth_result.token_id)
        if retry_after is not None:
            await run_in_threadpool(store.record_rejected, "agent_rate_limited")
            await run_in_threadpool(
                store.record_rate_limited_audit,
                token_id=auth_result.token_id,
                token_name=auth_result.token_name,
            )
            return JSONResponse(
                status_code=429,
                content={"error": {"code": "agent_rate_limited", "message": "Agent token rate limit exceeded."}},
                headers={"Retry-After": str(retry_after)},
            )

        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
            await _audit("mcp:invalid_json", "parse_error", 400)
            return JSONResponse(status_code=400, content=_mcp_error(None, -32700, "Invalid JSON."))
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            raw_id = payload.get("id") if isinstance(payload, dict) else None
            safe_id = raw_id if _valid_rpc_id(raw_id) else None
            await _audit("mcp:invalid_request", "invalid_request", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_error(safe_id, -32600, "Invalid JSON-RPC 2.0 request."),
            )

        method = payload.get("method")
        has_id = "id" in payload
        rpc_id = payload.get("id")
        if not _valid_rpc_id(rpc_id):
            await _audit("mcp:invalid_request", "invalid_request", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_error(None, -32600, "Invalid JSON-RPC 2.0 request."),
            )
        safe_method = _sanitize_label(method, 80)
        if isinstance(method, str) and method.startswith("notifications/") and not has_id:
            await _audit(f"mcp:{safe_method}", "ok", 202)
            return Response(status_code=202)
        if method == "initialize":
            await _audit("mcp:initialize", "ok", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_ok(
                    rpc_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": product_name, "version": version},
                    },
                ),
            )
        if method == "ping":
            await run_in_threadpool(store.record_ping)
            return JSONResponse(status_code=200, content=_mcp_ok(rpc_id, {}))
        if method == "tools/list":
            await _audit("mcp:tools/list", "ok", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_ok(
                    rpc_id,
                    {
                        "tools": [
                            {
                                "name": name,
                                "description": desc,
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                            for name, (_, desc, _) in sorted(tools.items())
                        ]
                    },
                ),
            )
        if method == "tools/call":
            params = payload.get("params") or {}
            tool_name = params.get("name") if isinstance(params, dict) else None
            spec = tools.get(tool_name) if isinstance(tool_name, str) else None
            safe_tool_name = _sanitize_label(tool_name, 80)
            if spec is None:
                await _audit(f"mcp:tool:{safe_tool_name}", "unknown_tool", 200)
                return JSONResponse(status_code=200, content=_mcp_error(rpc_id, -32602, f"Unknown tool: {safe_tool_name}"))
            required_scope, _, handler = spec
            if required_scope not in auth_result.scopes:
                await _audit(f"mcp:tool:{safe_tool_name}", "forbidden_scope", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": f"Missing required scope '{required_scope}'."}],
                            "isError": True,
                        },
                    ),
                )
            try:
                data = await run_in_threadpool(handler)
                encoded_data = json.dumps(data)
            except Exception as exc:  # noqa: BLE001 — arbitrary tool callbacks may raise any error
                await _audit(f"mcp:tool:{safe_tool_name}", "tool_error", 200)
                return JSONResponse(
                    status_code=200,
                    content=_mcp_ok(
                        rpc_id,
                        {
                            "content": [{"type": "text", "text": f"Tool execution error: {type(exc).__name__}"}],
                            "isError": True,
                        },
                    ),
                )
            await _audit(f"mcp:tool:{safe_tool_name}", "ok", 200)
            return JSONResponse(
                status_code=200,
                content=_mcp_ok(
                    rpc_id,
                    {
                        "content": [{"type": "text", "text": encoded_data}],
                        "isError": False,
                    },
                ),
            )
        await _audit(f"mcp:{safe_method}", "method_not_found", 200)
        return JSONResponse(status_code=200, content=_mcp_error(rpc_id, -32601, f"Method not found: {safe_method}"))
