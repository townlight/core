"""Tests for townlight_core.agent_ready covering all four pre-audit gates."""

from __future__ import annotations

import http.client
import json
import os
import posixpath
import random
import re
import socket
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.testclient import TestClient

from townlight_core.agent_ready import (
    AgentAccessPolicy,
    AgentAccessStore,
    BearerAuthFailure,
    assert_human_only_route,
    build_public_openapi,
    env_flag,
    mount_agent_ready,
)


def _make_app(tmp_path: Path, *, default_policy: AgentAccessPolicy | None = None) -> tuple[FastAPI, AgentAccessStore]:
    app = FastAPI(title="Demo Townlight Module", version="1.0.0")
    store = AgentAccessStore(
        tmp_path / "agent-access.json",
        valid_scopes=("read", "schedule_read"),
        default_policy=default_policy,
    )

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401, detail="Operator session required.")
        return x_operator

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "demo"}

    @app.get("/api/v1/public/catalog")
    def public_catalog() -> dict[str, Any]:
        return {"items": ["agenda-1"]}

    @app.get("/api/staff/secret")
    def staff_secret(request: Request, operator: str = Depends(require_operator)) -> dict[str, Any]:
        assert_human_only_route(request)
        return {"secret": operator}

    @app.get("/healthcare/patients")
    def healthcare_patients() -> dict[str, Any]:
        return {"patients": []}

    @app.post("/api/staff/release")
    def staff_release(request: Request, operator: str = Depends(require_operator)) -> dict[str, Any]:
        assert_human_only_route(request)
        return {"released_by": operator}

    mount_agent_ready(
        app,
        product_name="Demo Module",
        version="1.0.0",
        summary="Test module mounting townlight_core.agent_ready.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/api/v1/public/catalog"),
        mcp_tools={
            "module_health": ("read", "Return health.", lambda: {"ok": True}),
            "list_schedules": ("schedule_read", "List schedules.", lambda: {"schedules": []}),
            "boom_tool": ("read", "Always crashes.", lambda: 1 / 0),
        },
    )
    return app, store


def test_env_flag_typos_fail_closed(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("TEST_FLAG", "flase")
    assert env_flag("TEST_FLAG", default=True) is False
    assert "failing closed" in caplog.text.lower()
    monkeypatch.setenv("TEST_FLAG", "yes")
    assert env_flag("TEST_FLAG", default=False) is True
    monkeypatch.setenv("TEST_FLAG", "0")
    assert env_flag("TEST_FLAG", default=True) is False
    monkeypatch.delenv("TEST_FLAG")
    assert env_flag("TEST_FLAG", default=True) is True


def test_discovery_openapi_isolation_and_route_truth(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    client = TestClient(app)

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Content-Signal: search=yes, ai-input=yes, ai-train=no" in robots.text
    assert robots.text.index("Allow: /api/v1/public/") < robots.text.index("Disallow: /api/v1/agent/")

    llms = client.get("/llms.txt")
    assert llms.status_code == 200
    assert "/api/v1/public/openapi.json" in llms.text
    assert "DELETE /api/v1/agent/tokens/{id}" in llms.text

    pub_spec = client.get("/api/v1/public/openapi.json").json()
    assert "/health" in pub_spec["paths"]
    assert "/api/v1/public/catalog" in pub_spec["paths"]
    assert "/healthcare/patients" not in pub_spec["paths"]
    assert not any(p.startswith(("/api/staff", "/api/v1/agent")) for p in pub_spec["paths"])
    assert "securitySchemes" not in pub_spec.get("components", {})

    # Full app schema must remain untouched.
    full_spec = app.openapi()
    assert "/api/staff/secret" in full_spec["paths"]
    assert "/healthcare/patients" in full_spec["paths"]

    # Route-truth check: every path mentioned in runtime /llms.txt and static docs/llms.txt exists.
    registered = {route.path for route in app.routes if hasattr(route, "path")}
    repo_root = Path(__file__).resolve().parents[1]
    for text in (llms.text, (repo_root / "docs" / "llms.txt").read_text(encoding="utf-8")):
        for match in re.findall(r"`(/[A-Za-z0-9_./{}-]+)`", text):
            assert match in registered, f"Undocumented or missing route: {match}"

    # Verify build_public_openapi does not mutate input.
    spec2 = build_public_openapi(app)
    assert spec2["paths"] == pub_spec["paths"]


def test_corrupt_sidecar_quarantines_and_persists_closed_across_restarts(tmp_path: Path) -> None:
    sidecar = tmp_path / "agent-access.json"
    sidecar.write_text("{corrupt json", encoding="utf-8")

    # Boot 1: quarantines file and persists closed defaults.
    app1, _ = _make_app(tmp_path)
    c1 = TestClient(app1)
    backups = list(tmp_path.glob("agent-access.json.corrupt.*"))
    assert len(backups) == 1
    r1 = c1.get("/robots.txt").text
    assert "search=no, ai-input=no, ai-train=no" in r1
    assert "Disallow: /" in r1
    assert c1.post("/api/v1/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403

    # Boot 2: MUST stay closed without operator reset.
    app2, _ = _make_app(tmp_path)
    c2 = TestClient(app2)
    r2 = c2.get("/robots.txt").text
    assert "search=no, ai-input=no, ai-train=no" in r2
    assert "Disallow: /" in r2


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"schema_version": 1, "policy": {"public_agents_enabled": "false", "ai_training_allowed": "false", "delegated_agents_enabled": "false"}},
        {"schema_version": 1, "policy": []},
        {"schema_version": 1, "policy": False},
        {"schema_version": 1, "policy": {}, "tokens": {}},
        {"schema_version": 1, "policy": {}, "tokens": False},
        {"schema_version": 1, "policy": {}, "tokens": [{"id": "t1", "name": "n", "scopes": "read", "secret_sha256": "x", "created_at_unix_ms": 1}]},
    ],
)
def test_corrupt_typed_fields_fail_closed_and_quarantine(tmp_path: Path, bad_payload: dict[str, Any]) -> None:
    sidecar = tmp_path / "agent-access.json"
    sidecar.write_text(json.dumps(bad_payload), encoding="utf-8")
    app, _ = _make_app(tmp_path)
    c = TestClient(app)
    backups = list(tmp_path.glob("agent-access.json.corrupt.*"))
    assert len(backups) == 1
    assert "search=no, ai-input=no, ai-train=no" in c.get("/robots.txt").text
    assert "Disallow: /" in c.get("/robots.txt").text
    assert c.post("/api/v1/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403


def test_tokens_scopes_non_lockout_throttle_ping_and_human_only_gate(tmp_path: Path) -> None:
    app, store = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    # GET /mcp -> 405 Allow: POST
    wrong = client.get("/api/v1/agent/mcp")
    assert wrong.status_code == 405
    assert wrong.headers.get("allow") == "POST"

    # Default off -> 403
    assert client.post("/api/v1/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 403

    # Enable delegated agents with limit 300/min (enough for scope/tool checks + ping flood test).
    pol = client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"delegated_agents_enabled": True, "rate_limit_per_minute": 300},
    )
    assert pol.status_code == 200

    # Mint read-only token.
    created = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "reader", "scopes": ["read"]},
    )
    assert created.status_code == 201
    tok_id = created.json()["token"]["id"]
    bearer = created.json()["bearer_token"]
    agent_h = {"Authorization": f"Bearer {bearer}"}

    # Agent Bearer token rejected on human-only routes even if caller also sends operator header
    # or uses extra whitespace after Bearer.
    double_space_h = {"Authorization": f"Bearer  {bearer}"}
    assert client.post("/api/staff/release", headers={**op, **agent_h}).status_code == 403
    assert client.put("/api/v1/agent/policy", headers={**op, **agent_h}, json={"ai_training_allowed": True}).status_code == 403
    assert client.put("/api/v1/agent/policy", headers={**op, **double_space_h}, json={"ai_training_allowed": True}).status_code == 403
    assert client.get("/api/v1/agent/policy", headers=double_space_h).status_code == 403
    assert client.get("/api/v1/agent/tokens", headers=agent_h).status_code == 403
    assert client.get("/api/v1/agent/audit", headers=agent_h).status_code == 403

    # Missing auth does not burn invalid-auth throttle.
    for _ in range(35):
        assert client.post("/api/v1/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401

    # Invalid bearer flood hits 429 + Retry-After.
    got_429 = False
    for _ in range(35):
        resp = client.post(
            "/api/v1/agent/mcp",
            headers={"Authorization": "Bearer tl_agent_deadbeef.bad"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        if resp.status_code == 429:
            got_429 = True
            assert "retry-after" in resp.headers
            break
    assert got_429

    # Valid token MUST still succeed.
    assert client.post("/api/v1/agent/mcp", headers=agent_h, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200

    # Tool call allowed for read scope, denied for schedule_read scope.
    ok_call = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "module_health"}},
    )
    assert ok_call.json()["result"]["isError"] is False
    deny_call = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_schedules"}},
    )
    assert deny_call.json()["result"]["isError"] is True

    # Tool crash, invalid JSON, and unknown method are audited without crashing server.
    crash_call = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "boom_tool"}},
    )
    assert crash_call.status_code == 200
    assert crash_call.json()["result"]["isError"] is True
    bad_json = client.post(
        "/api/v1/agent/mcp",
        headers={**agent_h, "Content-Type": "application/json"},
        content=b"{not-json",
    )
    assert bad_json.status_code == 400
    unknown_method = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 11, "method": "bogus/method"},
    )
    assert unknown_method.status_code == 200
    assert unknown_method.json()["error"]["code"] == -32601

    # Ping flood never evicts tool-read records.
    for i in range(260):
        assert client.post("/api/v1/agent/mcp", headers=agent_h, json={"jsonrpc": "2.0", "id": i, "method": "ping"}).status_code == 200
    audit = client.get("/api/v1/agent/audit", headers=op).json()
    targets = [e["path_or_tool"] for e in audit["entries"]]
    assert "mcp:tool:module_health" in targets
    assert "mcp:tool:boom_tool" in targets
    assert any(t == "mcp:invalid_json" or "invalid" in t for t in targets)
    assert any("bogus/method" in t or t == "mcp:unknown_method" for t in targets)
    assert audit["ping_count"] == 261
    assert audit["rejected_summary"]["total"] >= 36

    # Revoke token -> immediate 401 and persists across restart.
    assert client.delete(f"/api/v1/agent/tokens/{tok_id}", headers=op).status_code == 200
    assert client.post("/api/v1/agent/mcp", headers=agent_h, json={"jsonrpc": "2.0", "id": 4, "method": "ping"}).status_code == 401
    reloaded = AgentAccessStore(tmp_path / "agent-access.json")
    revoked_res = reloaded.authenticate_bearer(f"Bearer {bearer}")
    assert isinstance(revoked_res, BearerAuthFailure)
    assert revoked_res.code == "agent_token_revoked"
    assert store.list_tokens()[0].revoked_at_unix_ms is not None


def test_two_store_instances_sync_revocation_and_policy(tmp_path: Path) -> None:
    sidecar = tmp_path / "agent-access.json"
    store_a = AgentAccessStore(sidecar, valid_scopes=("read",))
    store_a.update_policy(delegated_agents_enabled=True)
    summary, bearer = store_a.create_token(name="shared-worker", scopes=["read"])

    # Second store instance (simulates a second server process sharing the sidecar).
    store_b = AgentAccessStore(sidecar, valid_scopes=("read",))
    ok = store_b.authenticate_bearer(f"Bearer {bearer}")
    assert not isinstance(ok, BearerAuthFailure)

    # Revoke via store_a and disable public agents; store_b MUST observe both immediately.
    store_a.revoke_token(summary.id)
    store_a.update_policy(public_agents_enabled=False)

    after_revoke = store_b.authenticate_bearer(f"Bearer {bearer}")
    assert isinstance(after_revoke, BearerAuthFailure)
    assert after_revoke.code == "agent_token_revoked"
    assert store_b.policy().public_agents_enabled is False


def test_two_real_processes_never_wipe_or_resurrect_tokens(tmp_path: Path) -> None:
    import subprocess
    import sys

    sidecar = tmp_path / "agent-access.json"
    store = AgentAccessStore(sidecar, valid_scopes=("read",))
    store.update_policy(delegated_agents_enabled=True)
    seed_summary, seed_bearer = store.create_token(name="seed", scopes=["read"])
    repo_root = str(Path(__file__).resolve().parents[1])

    worker = f"""
import sys
sys.path.insert(0, {repo_root!r})
from pathlib import Path
from townlight_core.agent_ready import AgentAccessStore, BearerAuthFailure
s = AgentAccessStore(Path({str(sidecar)!r}), valid_scopes=("read",))
mode = sys.argv[1]
for i in range(25):
    if mode == "writer":
        tok, br = s.create_token(name=f"w-{{i}}", scopes=["read"])
        s.revoke_token(tok.id)
        res = s.authenticate_bearer(f"Bearer {{br}}")
        assert isinstance(res, BearerAuthFailure) and res.code == "agent_token_revoked", res
    else:
        s.list_tokens()
        s.audit_snapshot()
        s.authenticate_bearer("Bearer {seed_bearer}")
"""
    p1 = subprocess.Popen([sys.executable, "-c", worker, "writer"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", worker, "reader"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, f"writer failed: {out1} {err1}"
    assert p2.returncode == 0, f"reader failed: {out2} {err2}"
    assert list(tmp_path.glob("agent-access.json.corrupt.*")) == [], "Busy file was falsely quarantined!"
    reloaded = AgentAccessStore(sidecar, valid_scopes=("read",))
    ids = {t.id for t in reloaded.list_tokens()}
    assert seed_summary.id in ids, "Seed token was wiped under concurrent access!"
    assert len(ids) == 26, f"Expected 26 tokens, got {len(ids)}"


def test_transient_read_error_does_not_wipe_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sidecar = tmp_path / "agent-access.json"
    store = AgentAccessStore(sidecar, valid_scopes=("read",))
    store.update_policy(delegated_agents_enabled=True)
    summary, _ = store.create_token(name="keep-me", scopes=["read"])

    def _boom(_self: Path) -> bytes:
        raise PermissionError("busy file")

    monkeypatch.setattr(Path, "read_bytes", _boom)
    # Read sync ignores transient PermissionError instead of quarantining/wiping.
    assert any(t.id == summary.id for t in store.list_tokens())
    assert list(tmp_path.glob("agent-access.json.corrupt.*")) == []


def test_record_audit_transient_read_error_does_not_wipe_or_resurrect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar = tmp_path / "agent-access.json"
    store_a = AgentAccessStore(sidecar, valid_scopes=("read",))
    store_a.update_policy(delegated_agents_enabled=True)
    tok_a, _ = store_a.create_token(name="orig", scopes=["read"])

    # Second process creates and revokes a new token while store_a holds stale state.
    store_b = AgentAccessStore(sidecar, valid_scopes=("read",))
    tok_b, bearer_b = store_b.create_token(name="newer", scopes=["read"])
    store_b.revoke_token(tok_a.id)

    orig_read_bytes = Path.read_bytes

    def _boom(self: Path) -> bytes:
        if self == sidecar:
            raise PermissionError("busy file")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _boom)
    store_a.record_audit(
        token_id=tok_a.id,
        token_name="orig",
        method="POST",
        path_or_tool="mcp:tool:test",
        outcome="ok",
        status_code=200,
    )
    assert store_a.audit_snapshot()["audit_persist_failures"] == 1

    # Restore disk reads: tok_a MUST stay revoked and tok_b MUST NOT be wiped.
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    reloaded = AgentAccessStore(sidecar, valid_scopes=("read",))
    ids = {t.id for t in reloaded.list_tokens()}
    assert tok_a.id in ids and tok_b.id in ids
    by_id = {t.id: t for t in reloaded.list_tokens()}
    assert by_id[tok_a.id].revoked_at_unix_ms is not None
    assert not isinstance(reloaded.authenticate_bearer(f"Bearer {bearer_b}"), BearerAuthFailure)
    assert list(tmp_path.glob("agent-access.json.corrupt.*")) == []


def test_non_json_tool_result_audited_as_tool_error(tmp_path: Path) -> None:
    from townlight_core.agent_ready import mount_agent_ready

    store2 = AgentAccessStore(tmp_path / "nonjson.json", valid_scopes=("read",))
    app2 = FastAPI()

    def req_op(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    mount_agent_ready(
        app2,
        product_name="Demo",
        version="1.0.0",
        summary="Test",
        store=store2,
        require_operator=req_op,
        public_routes=(),
        mcp_tools={"bad_json_tool": ("read", "Returns unserializable object.", lambda: object())},
    )
    c = TestClient(app2)
    op = {"X-Operator": "clerk-1"}
    c.put("/api/v1/agent/policy", headers=op, json={"delegated_agents_enabled": True})
    bearer = c.post("/api/v1/agent/tokens", headers=op, json={"name": "t", "scopes": ["read"]}).json()["bearer_token"]
    r = c.post(
        "/api/v1/agent/mcp",
        headers={"Authorization": f"Bearer {bearer}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bad_json_tool"}},
    )
    assert r.status_code == 200
    assert r.json()["result"]["isError"] is True
    audit = c.get("/api/v1/agent/audit", headers=op).json()
    entry = next(e for e in audit["entries"] if e["path_or_tool"] == "mcp:tool:bad_json_tool")
    assert entry["outcome"] == "tool_error"


def test_public_agents_off_blocks_discovery_and_public_routes_but_keeps_health_and_operator(
    tmp_path: Path,
) -> None:
    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    assert client.get("/llms.txt").status_code == 200
    assert client.get("/api/v1/public/openapi.json").status_code == 200
    assert client.get("/api/v1/public/catalog").status_code == 200
    assert client.get("/health").status_code == 200

    off = client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False})
    assert off.status_code == 200

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /" in robots.text
    assert "Content-Signal: search=no, ai-input=no, ai-train=no" in robots.text

    llms_off = client.get("/llms.txt")
    assert llms_off.status_code == 403
    assert llms_off.json()["error"]["code"] == "public_agents_disabled"
    openapi_off = client.get("/api/v1/public/openapi.json")
    assert openapi_off.status_code == 403
    assert openapi_off.json()["error"]["code"] == "public_agents_disabled"
    public_off = client.get("/api/v1/public/catalog")
    assert public_off.status_code == 403
    assert public_off.json()["error"]["code"] == "public_agents_disabled"

    # Health stays available and operator controls keep working while public agents are off.
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/agent/policy", headers=op).json()["public_agents_enabled"] is False

    on = client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": True})
    assert on.status_code == 200
    assert client.get("/llms.txt").status_code == 200
    assert client.get("/api/v1/public/catalog").status_code == 200


def test_custom_public_routes_openapi_and_public_rate_limit(tmp_path: Path) -> None:
    app = FastAPI(title="Custom Routes Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401, detail="Operator session required.")
        return x_operator

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/public/meetings")
    def public_meetings() -> dict[str, Any]:
        return {"meetings": []}

    @app.get("/public/meetings/{record_id}")
    def public_meeting(record_id: str) -> dict[str, Any]:
        return {"id": record_id}

    @app.get("/api/v1/townlight_code/search")
    def code_search() -> dict[str, Any]:
        return {"results": []}

    @app.get("/api/v1/townlight_code/staff/secret")
    def code_staff() -> dict[str, Any]:
        return {"secret": True}

    @app.get("/feeds/agenda")
    def agenda_feed() -> dict[str, Any]:
        return {"items": []}

    mount_agent_ready(
        app,
        product_name="Custom Module",
        version="1.0.0",
        summary="Custom public routes test.",
        store=store,
        require_operator=require_operator,
        public_routes=(
            "/health",
            "/public/meetings/",
            "/api/v1/townlight_code/search",
            "/feeds/agenda",
        ),
    )
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    # Public rate limit applies to public_routes and discovery endpoints; /health stays exempt.
    assert client.put("/api/v1/agent/policy", headers=op, json={"rate_limit_per_minute": 3}).status_code == 200
    spec = client.get("/api/v1/public/openapi.json").json()
    paths = spec["paths"]
    assert "/health" in paths
    assert "/public/meetings" in paths
    assert "/public/meetings/{record_id}" in paths
    assert "/api/v1/townlight_code/search" in paths
    assert "/feeds/agenda" in paths
    assert "/api/v1/townlight_code/staff/secret" not in paths

    assert client.get("/api/v1/public/openapi.json").status_code == 200
    assert client.get("/api/v1/public/openapi.json").status_code == 200
    limited = client.get("/api/v1/public/openapi.json")
    assert limited.status_code == 429
    assert "retry-after" in limited.headers
    assert limited.json()["error"]["code"] == "public_rate_limited"
    assert client.get("/feeds/agenda").status_code == 429
    assert client.get("/health").status_code == 200


def test_mcp_rate_limited_and_notifications_audited_with_path_or_tool(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    assert (
        client.put(
            "/api/v1/agent/policy",
            headers=op,
            json={"delegated_agents_enabled": True, "rate_limit_per_minute": 2},
        ).status_code
        == 200
    )
    created = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "notifier", "scopes": ["read"]},
    )
    assert created.status_code == 201
    bearer = created.json()["bearer_token"]
    agent_h = {"Authorization": f"Bearer {bearer}"}

    note = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert note.status_code == 202
    assert (
        client.post(
            "/api/v1/agent/mcp",
            headers=agent_h,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        ).status_code
        == 200
    )
    limited = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
    )
    assert limited.status_code == 429
    assert "retry-after" in limited.headers
    assert limited.json()["error"]["code"] == "agent_rate_limited"

    audit = client.get("/api/v1/agent/audit", headers=op).json()
    entries = audit["entries"]
    note_entry = next(e for e in entries if e["path_or_tool"] == "mcp:notifications/initialized")
    assert note_entry["status_code"] == 202
    assert note_entry["outcome"] == "ok"
    limited_entry = next(e for e in entries if e["path_or_tool"] == "mcp:rate_limited")
    assert limited_entry["status_code"] == 429
    assert limited_entry["outcome"] == "rate_limited"
    assert audit["rejected_summary"]["rate_limited_429"] == 1


def test_rate_limited_pings_cannot_evict_tool_audit_records(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    assert (
        client.put(
            "/api/v1/agent/policy",
            headers=op,
            json={"delegated_agents_enabled": True, "rate_limit_per_minute": 2},
        ).status_code
        == 200
    )
    created = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "flooder", "scopes": ["read"]},
    )
    assert created.status_code == 201
    bearer = created.json()["bearer_token"]
    agent_h = {"Authorization": f"Bearer {bearer}"}

    # First call consumes 1 of 2 allowed requests and records a tool-read audit entry.
    tool_resp = client.post(
        "/api/v1/agent/mcp",
        headers=agent_h,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "module_health"}},
    )
    assert tool_resp.status_code == 200
    assert tool_resp.json()["result"]["isError"] is False

    # Next ping consumes the 2nd allowed request; the remaining 319 pings are rate-limited.
    pings_200 = 0
    pings_429 = 0
    for i in range(320):
        resp = client.post(
            "/api/v1/agent/mcp",
            headers=agent_h,
            json={"jsonrpc": "2.0", "id": 100 + i, "method": "ping"},
        )
        if resp.status_code == 200:
            pings_200 += 1
        elif resp.status_code == 429:
            assert "retry-after" in resp.headers
            assert resp.json()["error"]["code"] == "agent_rate_limited"
            pings_429 += 1
        else:
            raise AssertionError(f"Unexpected status {resp.status_code}")
    assert pings_200 == 1
    assert pings_429 == 319

    audit = client.get("/api/v1/agent/audit", headers=op).json()
    entries = audit["entries"]
    targets = [e["path_or_tool"] for e in entries]
    assert "mcp:tool:module_health" in targets
    # Rate-limited calls are deduped to at most one persisted entry per token per 60s window.
    assert targets.count("mcp:rate_limited") == 1
    assert len(entries) == 2
    assert audit["ping_count"] == 1
    assert audit["rejected_summary"]["rate_limited_429"] == 319

    # A second token gets its own single deduped mcp:rate_limited entry.
    created2 = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "flooder-2", "scopes": ["read"]},
    )
    assert created2.status_code == 201
    agent_h2 = {"Authorization": f"Bearer {created2.json()['bearer_token']}"}
    for i in range(3):
        resp = client.post(
            "/api/v1/agent/mcp",
            headers=agent_h2,
            json={"jsonrpc": "2.0", "id": i, "method": "ping"},
        )
        assert resp.status_code in (200, 429)
    audit2 = client.get("/api/v1/agent/audit", headers=op).json()
    targets2 = [e["path_or_tool"] for e in audit2["entries"]]
    assert "mcp:tool:module_health" in targets2
    assert targets2.count("mcp:rate_limited") == 2
    assert audit2["rejected_summary"]["rate_limited_429"] == 320


def test_public_off_switch_matches_openapi_allowlist_including_templates_prefixes_and_root_path(
    tmp_path: Path,
) -> None:
    from townlight_core.agent_ready.openapi import matches_public_path

    app = FastAPI(title="Leak Guard Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401, detail="Operator session required.")
        return x_operator

    routes = (
        "/health",
        "/health/live",
        "/api/public/x",
        "/api/v1/public",
        "/m/{id}",
        "/records",
        "/records/staff/edit",
        "/custom-exact",
        "/custom-prefix",
        "/custom-prefix/x",
        "/custom-prefix-other",
    )
    for route in routes:
        if "{" in route:
            app.add_api_route(route, lambda id: {"id": id}, methods=["GET"])
        else:
            app.add_api_route(route, lambda: {"ok": True}, methods=["GET"])

    mount_agent_ready(
        app,
        product_name="Leak Guard",
        version="1.0.0",
        summary="Public OFF switch parity test.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/m/{id}", "/records"),
        openapi_allowed_exact=("/custom-exact",),
        openapi_allowed_prefixes=("/custom-prefix/",),
    )
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    # Sanity: all routes are reachable while public agents are enabled.
    for route in ("/health", "/health/live", "/api/public/x", "/api/v1/public", "/m/5", "/records", "/records/staff/edit", "/custom-exact", "/custom-prefix", "/custom-prefix/x", "/custom-prefix-other"):
        assert client.get(route).status_code == 200, route

    # Turn public live-agent access OFF.
    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200

    # Every route in the public OpenAPI allowlist (including default prefixes, templates,
    # openapi_allowed_exact/prefixes, and bare base of slash-ending prefixes) is blocked.
    for blocked in (
        "/llms.txt",
        "/api/v1/public/openapi.json",
        "/api/public/x",
        "/api/v1/public",
        "/m/5",
        "/records",
        "/custom-exact",
        "/custom-prefix",
        "/custom-prefix/x",
    ):
        resp = client.get(blocked)
        assert resp.status_code == 403, f"{blocked} returned {resp.status_code}"
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    # Non-slash exact entries do NOT block subpaths; prefix boundary does not over-match;
    # /health stays available.
    for allowed in ("/health", "/health/live", "/records/staff/edit", "/custom-prefix-other"):
        assert client.get(allowed).status_code == 200, allowed

    # Operator controls remain reachable while public agents are off.
    assert client.get("/api/v1/agent/policy", headers=op).json()["public_agents_enabled"] is False

    # Mounted app / path-prefixed deployment with root_path="/core" cannot bypass the OFF switch.
    mounted = TestClient(app, root_path="/core")
    for blocked in ("/core/api/v1/public/x", "/core/api/v1/public", "/core/m/5", "/core/custom-exact", "/core/custom-prefix/x", "/core/records"):
        resp = mounted.get(blocked)
        assert resp.status_code == 403, f"{blocked} returned {resp.status_code}"
        assert resp.json()["error"]["code"] == "public_agents_disabled"
    assert mounted.get("/core/health").status_code == 200
    assert mounted.get("/core/health/live").status_code == 200
    assert mounted.get("/core/records/staff/edit").status_code == 200

    # Direct matcher checks for normalization edge cases (double slash, percent-encoding, backslash).
    kw = {
        "allowed_exact": ("/health", "/m/{id}", "/records"),
        "allowed_prefixes": ("/api/v1/public/", "/api/public/", "/custom-prefix/"),
        "denied_prefixes": ("/api/staff", "/api/admin", "/api/installer", "/api/v1/agent"),
    }
    assert matches_public_path("//api/v1/public/x", **kw) is True
    assert matches_public_path("/%61pi/v1/public/x", **kw) is True
    assert matches_public_path("/api\\v1\\public\\x", **kw) is True
    assert matches_public_path("/core/api/v1/public/x", root_path="/core", **kw) is True
    assert matches_public_path("/core/health", root_path="/core", **kw) is True
    assert matches_public_path("/m/5", **kw) is True
    assert matches_public_path("/m/5/edit", **kw) is False
    assert matches_public_path("/records/staff/edit", **kw) is False
    assert matches_public_path("/api/v1/agent/policy", **kw) is False
    # Denied prefixes are evaluated only against the original request path (minus root_path),
    # so a normalized candidate containing a private segment cannot disable enforcement for a
    # raw path beginning with a public prefix (which downstream static mounts may still serve).
    assert matches_public_path("/api/v1/public/../agent/policy", **kw) is True
    assert matches_public_path("/api/v1/public/%2e%2e%2fapi%2fstaff%2fx/../file.txt", **kw) is True
    assert matches_public_path("/core/api/v1/public/../agent/policy", root_path="/core", **kw) is True
    assert matches_public_path("/core/api/v1/agent/policy", root_path="/core", **kw) is False
    # Denied prefixes are skipped per candidate, so a private-looking prefix that
    # normalizes to a public path still enforces policy while private paths stay denied.
    assert matches_public_path("/api/staff/../../api/v1/public/x", **kw) is True
    assert matches_public_path("/api/v1/agent/../../../api/v1/public/x", **kw) is True
    assert matches_public_path("/api/admin/%2e%2e/%2e%2e/api/v1/public/x", **kw) is True
    assert matches_public_path("/api/staff/secret", **kw) is False
    # Windows-style spellings are matched fail-closed.
    assert matches_public_path("/API/V1/PUBLIC/x", **kw) is True
    assert matches_public_path("/api/v1/public./x", **kw) is True
    assert matches_public_path("/api/v1/public%20/x", **kw) is True
    # Windows-style comparison also applies when the route entry itself has mixed case.
    cap_kw = {
        "allowed_exact": ("/health",),
        "allowed_prefixes": ("/Public/",),
        "denied_prefixes": ("/api/staff",),
    }
    assert matches_public_path("/public/x", **cap_kw) is True
    assert matches_public_path("/PUBLIC/x", **cap_kw) is True
    assert matches_public_path("/public::$INDEX_ALLOCATION/x", **cap_kw) is True
    assert matches_public_path("/%20/public/x", **cap_kw) is True


def test_rate_limiter_does_not_reset_blocked_client_under_key_pressure() -> None:
    from townlight_core.agent_ready.policy import SlidingWindowRateLimiter

    limiter = SlidingWindowRateLimiter(limit_per_minute=2, max_keys=2)
    assert limiter.check("blocked", limit_per_minute=2) == (True, 0)
    assert limiter.check("blocked", limit_per_minute=2) == (True, 0)
    allowed, retry_after = limiter.check("blocked", limit_per_minute=2)
    assert allowed is False
    assert retry_after >= 1

    # Fill the second slot with a client still under its limit.
    assert limiter.check("other", limit_per_minute=2) == (True, 0)

    # Key table is full; checking "blocked" again must NOT evict "blocked" and reset it.
    assert limiter.check("blocked", limit_per_minute=2)[0] is False

    # Inserting a third client evicts the least-recently-used non-blocked client ("other"),
    # while "blocked" remains rate-limited.
    assert limiter.check("third", limit_per_minute=2) == (True, 0)
    assert limiter.check("blocked", limit_per_minute=2)[0] is False


def test_enforce_public_policy_false_still_blocks_llms_and_openapi_when_off(tmp_path: Path) -> None:
    app = FastAPI(title="Policy Flag Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/v1/public/catalog")
    def catalog() -> dict[str, Any]:
        return {"items": []}

    mount_agent_ready(
        app,
        product_name="Policy Flag",
        version="1.0.0",
        summary="Test enforce_public_policy=False.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/api/v1/public/catalog"),
        enforce_public_policy=False,
        public_rate_limit=False,
    )
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}
    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200

    assert client.get("/llms.txt").status_code == 403
    assert client.get("/api/v1/public/openapi.json").status_code == 403
    # Middleware public-route enforcement is disabled, so the configured public route still serves.
    assert client.get("/api/v1/public/catalog").status_code == 200
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /" in robots.text
    assert client.get("/health").status_code == 200


def test_enforce_public_policy_false_with_rate_limit_still_checks_off_switch(tmp_path: Path) -> None:
    app = FastAPI(title="Policy Flag Rate Limit", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/v1/public/catalog")
    def catalog() -> dict[str, Any]:
        return {"items": []}

    mount_agent_ready(
        app,
        product_name="Policy Flag Rate Limit",
        version="1.0.0",
        summary="Test enforce_public_policy=False with public_rate_limit=True.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/api/v1/public/catalog"),
        enforce_public_policy=False,
        public_rate_limit=True,
    )
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}
    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200
    assert client.get("/llms.txt").status_code == 403
    assert client.get("/api/v1/public/openapi.json").status_code == 403
    assert client.get("/api/v1/public/catalog").status_code == 200

    assert client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    limited = TestClient(app, client=("198.51.100.61", 50000))
    assert limited.get("/llms.txt").status_code == 200
    second = limited.get("/api/v1/public/openapi.json")
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "public_rate_limited"

    # Non-canonical discovery path is rate-limited once by the middleware, not twice.
    limited_nl = TestClient(app, client=("198.51.100.62", 50000))
    first_nl = limited_nl.get("/llms.txt%0A")
    assert first_nl.status_code in {200, 404}, first_nl.text
    assert limited_nl.get("/llms.txt%0A").status_code == 429


def test_parent_app_cannot_disable_child_app_public_checks(tmp_path: Path) -> None:
    parent = FastAPI(title="Parent", version="1.0.0")
    parent_store = AgentAccessStore(tmp_path / "parent-access.json", valid_scopes=("read",))
    child = FastAPI(title="Child", version="1.0.0")
    child_store = AgentAccessStore(tmp_path / "child-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @parent.get("/health")
    def parent_health() -> dict[str, Any]:
        return {"ok": True}

    @parent.get("/portal/status")
    def portal_status() -> dict[str, Any]:
        return {"ok": True}

    @child.get("/health")
    def child_health() -> dict[str, Any]:
        return {"ok": True}

    mount_agent_ready(
        parent,
        product_name="Parent",
        version="1.0.0",
        summary="Parent app.",
        store=parent_store,
        require_operator=require_operator,
        public_routes=("/health", "/portal/"),
    )
    mount_agent_ready(
        child,
        product_name="Child",
        version="1.0.0",
        summary="Child app.",
        store=child_store,
        require_operator=require_operator,
        public_routes=("/health",),
    )
    parent.mount("/portal", child)
    client = TestClient(parent)
    op = {"X-Operator": "clerk-1"}

    # Parent stays ON while the child app is OFF with its own store.
    assert client.put(
        "/api/v1/agent/policy", headers=op, json={"public_agents_enabled": True}
    ).status_code == 200
    assert client.put(
        "/portal/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}
    ).status_code == 200
    resp = client.get("/portal/llms.txt")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "public_agents_disabled"

    # Child rate limit is enforced even though the parent already checked its own limiter.
    assert client.put(
        "/portal/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    limited = TestClient(parent, client=("198.51.100.63", 50000))
    assert limited.get("/portal/llms.txt").status_code == 200
    assert limited.get("/portal/llms.txt").status_code == 429
    assert limited.get("/portal/llms.txt").status_code == 429


def test_legacy_sidecar_target_field_is_still_read(tmp_path: Path) -> None:
    sidecar = tmp_path / "agent-access.json"
    legacy = {
        "schema_version": 1,
        "policy": {
            "public_agents_enabled": True,
            "ai_training_allowed": False,
            "delegated_agents_enabled": True,
            "rate_limit_per_minute": 60,
        },
        "tokens": [],
        "audit": [
            {
                "timestamp_unix_ms": 1700000000000,
                "token_id": "t-legacy",
                "token_name": "legacy-agent",
                "method": "POST",
                "target": "mcp:tool:legacy_read",
                "outcome": "ok",
                "status_code": 200,
            }
        ],
    }
    sidecar.write_text(json.dumps(legacy), encoding="utf-8")
    store = AgentAccessStore(sidecar, valid_scopes=("read",))
    snapshot = store.audit_snapshot()
    assert snapshot["entries"][0]["path_or_tool"] == "mcp:tool:legacy_read"
    assert "target" not in snapshot["entries"][0]


def test_windows_socket_reuse_50_loops(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        import httpx

        while time.time() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0).status_code == 200:
                    break
            except (httpx.HTTPError, OSError):
                time.sleep(0.05)
        for _ in range(50):
            r = httpx.get(f"http://127.0.0.1:{port}/robots.txt", timeout=5.0)
            assert r.status_code == 200
            assert "Content-Signal:" in r.text
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _start_uvicorn(app: FastAPI) -> tuple[uvicorn.Server, threading.Thread, int]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
                break
        except OSError:
            time.sleep(0.05)
    return server, thread, port


def _raw_get(port: int, path: str) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


def test_public_off_switch_blocks_semicolon_and_double_encoded_static_paths(tmp_path: Path) -> None:
    from fastapi.staticfiles import StaticFiles

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "file.txt").write_text("public file\n", encoding="utf-8")
    (static_dir / "budget.txt").write_text("public budget\n", encoding="utf-8")
    (static_dir / "public").mkdir()
    (static_dir / "public" / "budget.txt").write_text("public budget\n", encoding="utf-8")
    root_dir = tmp_path / "root-static"
    (root_dir / "public").mkdir(parents=True)
    (root_dir / "public" / "budget.txt").write_text("public budget\n", encoding="utf-8")

    app = FastAPI(title="Static Bypass Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    app.mount("/public", StaticFiles(directory=str(static_dir)), name="public-static")
    app.mount("/api/v1/public", StaticFiles(directory=str(static_dir)), name="api-public-static")
    app.mount("/files-static", StaticFiles(directory=str(static_dir)), name="files-static")
    app.mount("/api/v1/public/files", StaticFiles(directory=str(static_dir)), name="api-public-files-static")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/files/{p:path}")
    def files(p: str) -> dict[str, Any]:
        return {"path": p}

    @app.get("/m/{item_id}")
    def item(item_id: str) -> dict[str, Any]:
        return {"id": item_id}

    @app.get("/w/1/{item_id}")
    def w1(item_id: str) -> dict[str, Any]:
        return {"id": item_id}

    mount_agent_ready(
        app,
        product_name="Static Bypass",
        version="1.0.0",
        summary="Static path bypass regression test.",
        store=store,
        require_operator=require_operator,
        public_routes=(
            "/health",
            "/public/",
            "/api/v1/public/",
            "/files/{p:path}",
            "/files-static/public/",
            "/m/{item_id}",
            "/w/1/{item_id}",
        ),
    )
    # A root static mount catches unmatched paths and resolves ``..`` segments like a
    # host app serving a built frontend at ``/``.
    app.mount("/", StaticFiles(directory=str(root_dir)), name="root-static")
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    # Send raw paths over a real HTTP socket because TestClient/httpx normalizes trick paths
    # before they reach ASGI middleware.
    server, thread, port = _start_uvicorn(app)
    try:
        assert _raw_get(port, "/public/file.txt")[0] == 200
        assert _raw_get(port, "/public/budget.txt")[0] == 200
        assert _raw_get(port, "/files-static/public/budget.txt")[0] == 200
        assert _raw_get(port, "/api/staff/../../public/budget.txt")[0] == 200
        assert _raw_get(port, "/api/v1/agent/../../../public/budget.txt")[0] == 200
        assert _raw_get(port, "/api/admin/%2e%2e/%2e%2e/public/budget.txt")[0] == 200
        assert _raw_get(port, "/z/../public/;a/../budget.txt")[0] == 200
        assert _raw_get(port, "/z/../public/%252e%252e/../budget.txt")[0] == 200
        assert _raw_get(port, "/api/staff/../../public/;a/../budget.txt")[0] == 200
        assert _raw_get(port, "/./public/;/../budget.txt")[0] == 200
        assert _raw_get(port, "/m/5")[0] == 200
        assert _raw_get(port, "/m/a%5Cb")[0] == 200
        assert _raw_get(port, "/m/%0A")[0] == 200
        assert _raw_get(port, "/m/%20")[0] == 200
        assert _raw_get(port, "/w/1/a%0Ab")[0] == 200
        assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200

        bypass_paths = (
            "/public/file.txt",
            "/public/..;/../file.txt",
            "/public/%252e%252e/../file.txt",
            "/%70ublic/..;/../file.txt",
            "/api/v1/public/file.txt",
            "/api/v1/public/..;/../file.txt",
            "/api/v1/public/%252e%252e/../file.txt",
            "/public/%252e%252e%252fapi%252fstaff%252fx/../file.txt",
            "/api/v1/public/files/%252e%252e%252f%252e%252e%252fagent%252fx/../file.txt",
            "/files/..;/health",
            "/files/a%0Ab",
            "/api/staff/../../public/budget.txt",
            "/api/v1/agent/../../../public/budget.txt",
            "/api/admin/%2e%2e/%2e%2e/public/budget.txt",
            "/z/../public/;a/../budget.txt",
            "/z/../public/%252e%252e/../budget.txt",
            "/api/staff/../../public/;a/../budget.txt",
            "/./public/;/../budget.txt",
            "/%20/public/budget.txt",
            "/public::$INDEX_ALLOCATION/budget.txt",
            "/PUBLIC/budget.txt",
            "/public./budget.txt",
            "/public%20/budget.txt",
            "/z/../public/%5C/../budget.txt",
            "/api/staff/../../public/%5C/../budget.txt",
            "/c:public/budget.txt",
            "/z/C:/public/budget.txt",
            "/../root-static/public/budget.txt",
            "/%2e%2e/root-static/public/budget.txt",
            "/..%5Croot-static/public/budget.txt",
            "/z/../../root-static/public/budget.txt",
            "/files-static/../static/public/budget.txt",
            "/files-static/%2e%2e/static/public/budget.txt",
            "/files-static/..%5Cstatic/public/budget.txt",
            "/files-static/z/../../static/public/budget.txt",
            "/files-static/c:public/budget.txt",
            "/files-static/C:/public/budget.txt",
            "/files-static/z/C:/public/budget.txt",
            "/files/PUBLIC~1/budget.txt",
            "/files/ADOPTE~1.TXT",
            "/files-static/PUBLIC~1/budget.txt",
            "/files-static/ADOPTE~1.TXT",
            "/m/a%5Cb",
            "/m/%0A",
            "/m/%20",
            "/w/1/a%0Ab",
        )
        for path in bypass_paths:
            status, _, body = _raw_get(port, path)
            assert status == 403, f"{path} returned {status} ({body[:120]})"
            assert json.loads(body)["error"]["code"] == "public_agents_disabled"
        assert _raw_get(port, "/health")[0] == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    kw = {
        "allowed_exact": ("/health", "/m/{item_id}", "/w/1/{item_id}"),
        "allowed_prefixes": ("/public/", "/api/v1/public/", "/files/{p:path}", "/files-static/public/"),
        "denied_prefixes": ("/api/staff", "/api/admin", "/api/v1/agent"),
    }
    from townlight_core.agent_ready.openapi import matches_public_path

    for path in bypass_paths:
        assert matches_public_path(path, **kw) is True, path
    assert matches_public_path("/core/public/..;/../file.txt", root_path="/core", **kw) is True
    assert matches_public_path("/public/%2e%2e%2fapi%2fstaff%2fx/../file.txt", **kw) is True
    assert matches_public_path("/core/public/%2e%2e%2fapi%2fstaff%2fx/../file.txt", root_path="/core", **kw) is True
    assert matches_public_path("/api/v1/agent/policy", **kw) is False


def test_public_rate_limit_cannot_be_bypassed_with_encoded_static_paths(tmp_path: Path) -> None:
    from fastapi.staticfiles import StaticFiles

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "file.txt").write_text("public file\n", encoding="utf-8")
    (static_dir / "budget.txt").write_text("public budget\n", encoding="utf-8")
    (static_dir / "public").mkdir()
    (static_dir / "public" / "file.txt").write_text("public file\n", encoding="utf-8")
    root_dir = tmp_path / "root-static"
    (root_dir / "public").mkdir(parents=True)
    (root_dir / "public" / "file.txt").write_text("public file\n", encoding="utf-8")

    app = FastAPI(title="Static Rate Limit Module", version="1.0.0")
    store = AgentAccessStore(
        tmp_path / "agent-access.json",
        valid_scopes=("read",),
        default_policy=AgentAccessPolicy(rate_limit_per_minute=1),
    )

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    app.mount("/public", StaticFiles(directory=str(static_dir)), name="public-static")
    app.mount("/api/v1/public", StaticFiles(directory=str(static_dir)), name="api-public-static")
    app.mount("/files-static", StaticFiles(directory=str(static_dir)), name="files-static")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/files/{p:path}")
    def files(p: str) -> dict[str, Any]:
        return {"path": p}

    @app.get("/m/{item_id}")
    def item(item_id: str) -> dict[str, Any]:
        return {"id": item_id}

    mount_agent_ready(
        app,
        product_name="Static Rate Limit",
        version="1.0.0",
        summary="Static path rate limit regression test.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/public/", "/api/v1/public/", "/files/{p:path}", "/files-static/public/", "/m/{item_id}"),
    )
    app.mount("/", StaticFiles(directory=str(root_dir)), name="root-static")
    server, thread, port = _start_uvicorn(app)
    try:
        # First raw trick request is allowed while under the 1/minute limit.
        assert _raw_get(port, "/public/%252e%252e%252fapi%252fstaff%252fx/../file.txt")[0] == 200
        # Second trick request is rate limited with Retry-After.
        status, headers, body = _raw_get(port, "/api/v1/public/files/%252e%252e%252f%252e%252e%252fagent%252fx/../file.txt")
        assert status == 429
        assert int(headers["retry-after"]) >= 1
        assert json.loads(body)["error"]["code"] == "public_rate_limited"
        # Private-looking prefixes that normalize to public files, Windows spellings,
        # and odd characters in param routes are all still rate limited.
        for path in (
            "/files/..;/health",
            "/api/staff/../../public/file.txt",
            "/api/v1/agent/../../../public/file.txt",
            "/api/admin/%2e%2e/%2e%2e/public/file.txt",
            "/z/../public/;a/../file.txt",
            "/./public/;/../file.txt",
            "/%20/public/file.txt",
            "/public::$INDEX_ALLOCATION/file.txt",
            "/PUBLIC/file.txt",
            "/public./file.txt",
            "/public%20/file.txt",
            "/z/../public/%5C/../file.txt",
            "/api/staff/../../public/%5C/../file.txt",
            "/c:public/file.txt",
            "/z/C:/public/file.txt",
            "/../root-static/public/file.txt",
            "/%2e%2e/root-static/public/file.txt",
            "/..%5Croot-static/public/file.txt",
            "/z/../../root-static/public/file.txt",
            "/files-static/../static/public/file.txt",
            "/files-static/%2e%2e/static/public/file.txt",
            "/files-static/..%5Cstatic/public/file.txt",
            "/files-static/z/../../static/public/file.txt",
            "/files-static/c:public/file.txt",
            "/files-static/C:/public/file.txt",
            "/files-static/z/C:/public/file.txt",
            "/files/PUBLIC~1/file.txt",
            "/files/ADOPTE~1.TXT",
            "/files-static/PUBLIC~1/file.txt",
            "/files-static/ADOPTE~1.TXT",
            "/m/a%5Cb",
            "/m/%0A",
            "/m/%20",
        ):
            assert _raw_get(port, path)[0] == 429, path
        # /health stays exempt.
        assert _raw_get(port, "/health")[0] == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_public_matcher_blocks_paths_staticfiles_resolves_to_public_file(tmp_path: Path) -> None:
    from fastapi.staticfiles import StaticFiles

    from townlight_core.agent_ready.openapi import matches_public_path

    root_dir = tmp_path / "root-static"
    (root_dir / "public").mkdir(parents=True)
    target = root_dir / "public" / "budget.txt"
    target.write_text("public budget\n", encoding="utf-8")
    sf = StaticFiles(directory=str(root_dir))
    kw = {
        "allowed_exact": ("/health",),
        "allowed_prefixes": ("/public/",),
        "denied_prefixes": ("/api/staff", "/api/admin", "/api/v1/agent"),
    }
    explicit = [
        "/public/budget.txt",
        "/z/../public/;a/../budget.txt",
        "/z/../public/%252e%252e/../budget.txt",
        "/api/staff/../../public/;a/../budget.txt",
        "/./public/;/../budget.txt",
        "/%20/public/budget.txt",
        "/PUBLIC/budget.txt",
        "/public./budget.txt",
        "/public%20/budget.txt",
        "/public::$INDEX_ALLOCATION/budget.txt",
        "/z/../public/.. /budget.txt",
        "/z/../public/%5C/../budget.txt",
        "/api/staff/../../public/%5C/../budget.txt",
        "/c:public/budget.txt",
        "/z/C:/public/budget.txt",
        "/../root-static/public/budget.txt",
        "/%2e%2e/root-static/public/budget.txt",
        "/..%5Croot-static/public/budget.txt",
        "/z/../../root-static/public/budget.txt",
        "/files-static/../static/public/budget.txt",
        "/files-static/%2e%2e/static/public/budget.txt",
        "/files-static/..%5Cstatic/public/budget.txt",
        "/files-static/z/../../static/public/budget.txt",
        "/files-static/c:public/budget.txt",
        "/files-static/C:/public/budget.txt",
        "/files-static/z/C:/public/budget.txt",
        "/%5C/../../static/public/b",
    ]
    pool = [
        "z", "..", ".. ", ".", "public", "PUBLIC", "Public", "public.", "public ",
        "public::$INDEX_ALLOCATION", ";a", ";", "%2e%2e", "%252e%252e", "%20",
        "api", "staff", "admin", "\\", "C:", "c:public", "root-static", "..%5Croot-static",
    ]
    rng = random.Random(20261231)
    generated = [
        "/" + "/".join(rng.choice(pool) for _ in range(rng.randint(1, 6))) + "/budget.txt"
        for _ in range(1500)
    ]

    def _linux_static_target(raw: str) -> bool:
        decoded = urllib.parse.unquote(raw)
        rel = posixpath.normpath(posixpath.join(*decoded.split("/")))
        if rel.startswith(("/", "\\")):
            return False
        full = posixpath.normpath(posixpath.join(root_dir.as_posix(), rel))
        root = root_dir.as_posix()
        if full != root and not full.startswith(root + "/"):
            return False
        return os.path.normcase(os.path.realpath(full)) == os.path.normcase(os.path.realpath(target))

    # Linux can also resolve an escaping path back into the root-mounted site
    # folder (for example /../root-static/public/budget.txt), because Starlette
    # joins the relative path onto the static directory.
    def _linux_escape_target(raw: str) -> bool:
        decoded = urllib.parse.unquote(raw)
        rel = posixpath.normpath(posixpath.join(*decoded.split("/")))
        if rel.startswith(("/", "\\")):
            return False
        full = posixpath.normpath(posixpath.join(root_dir.as_posix(), rel))
        return os.path.normcase(os.path.realpath(full)) == os.path.normcase(os.path.realpath(target))

    def _windows_static_target(raw: str) -> bool:
        decoded = urllib.parse.unquote(raw)
        rel = sf.get_path({"path": decoded, "root_path": ""})
        try:
            full, stat = sf.lookup_path(rel)
        except (OSError, ValueError):
            return False
        if stat is None:
            return False
        return os.path.normcase(os.path.realpath(full)) == os.path.normcase(os.path.realpath(target))

    explicit_checked = 0
    random_win_hits = 0
    random_linux_hits = 0
    for raw in explicit:
        assert matches_public_path(urllib.parse.unquote(raw), **kw) is True, f"explicit decoded {raw!r}"
        assert matches_public_path(raw, **kw) is True, f"explicit raw {raw!r}"
    for idx, raw in enumerate([*explicit, *generated]):
        decoded = urllib.parse.unquote(raw)
        is_random = idx >= len(explicit)
        win_hit = _windows_static_target(raw)
        linux_hit = _linux_static_target(raw) or _linux_escape_target(raw)
        if not (win_hit or linux_hit):
            continue
        if not is_random:
            explicit_checked += 1
        else:
            if win_hit:
                random_win_hits += 1
            if linux_hit:
                random_linux_hits += 1
        assert matches_public_path(decoded, **kw) is True, f"StaticFiles resolved {raw!r} -> {target}"
        assert matches_public_path(raw, **kw) is True, f"raw {raw!r}"
    assert explicit_checked >= 5
    # Case-sensitive Linux filesystems match fewer generated spellings than
    # Windows (which ignores case and trailing dots), so require a lower bound
    # that both platforms reliably exceed.
    assert random_win_hits >= 10
    assert random_linux_hits >= 10


def test_public_matcher_blocks_paths_escaping_non_root_static_mount(tmp_path: Path) -> None:
    from fastapi.staticfiles import StaticFiles

    from townlight_core.agent_ready.openapi import matches_public_path

    static_dir = tmp_path / "static"
    (static_dir / "public").mkdir(parents=True)
    target = static_dir / "public" / "budget.txt"
    target.write_text("public budget\n", encoding="utf-8")
    sf = StaticFiles(directory=str(static_dir))
    kw = {
        "allowed_exact": ("/health",),
        "allowed_prefixes": ("/files/public/",),
        "denied_prefixes": ("/api/staff", "/api/admin", "/api/v1/agent"),
    }
    explicit = [
        "/files/public/budget.txt",
        "/files/../static/public/budget.txt",
        "/files/%2e%2e/static/public/budget.txt",
        "/files/..%5Cstatic/public/budget.txt",
        "/files/z/../../static/public/budget.txt",
        "/files/c:public/budget.txt",
        "/files/C:/public/budget.txt",
        "/files/z/C:/public/budget.txt",
        "/files/PUBLIC~1/budget.txt",
        "/files/ADOPTE~1.TXT",
        "/files-static/PUBLIC~1/budget.txt",
        "/files-static/ADOPTE~1.TXT",
        "/%5C/../../static/public/b",
    ]
    resolved_hits = 0
    for raw in explicit:
        decoded = urllib.parse.unquote(raw)
        assert matches_public_path(decoded, **kw) is True, f"decoded {raw!r}"
        assert matches_public_path(raw, **kw) is True, f"raw {raw!r}"
        # Confirm the static handler itself resolves the escaping paths to the
        # public file (the mount prefix is stripped before StaticFiles sees it).
        rel_scope = decoded[len("/files") :] if decoded.startswith("/files/") else decoded
        rel = sf.get_path({"path": rel_scope, "root_path": ""})
        try:
            full, stat = sf.lookup_path(rel)
        except (OSError, ValueError):
            continue
        if stat is not None and os.path.normcase(os.path.realpath(full)) == os.path.normcase(
            os.path.realpath(target)
        ):
            resolved_hits += 1
            assert matches_public_path(decoded, **kw) is True
    assert resolved_hits >= 2


def test_public_openapi_publishes_path_converter_routes(tmp_path: Path) -> None:
    app = FastAPI(title="Path Converter Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @app.get("/files/{p:path}")
    def files(p: str) -> dict[str, Any]:
        return {"path": p}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    mount_agent_ready(
        app,
        product_name="Path Converter",
        version="1.0.0",
        summary="OpenAPI path converter template test.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/files/{p:path}"),
    )
    client = TestClient(app)
    openapi = client.get("/api/v1/public/openapi.json").json()
    assert "/files/{p}" in openapi["paths"]
    assert "/health" in openapi["paths"]


def test_mcp_malformed_jsonrpc_inputs_never_500(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}
    assert client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"delegated_agents_enabled": True},
    ).status_code == 200
    created = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "mcp-hardening", "scopes": ["read"], "ttl_seconds": 3600},
    )
    assert created.status_code == 201
    bearer = created.json()["bearer_token"]
    auth = {"Authorization": f"Bearer {bearer}"}

    # Non-finite JSON-RPC id (Python json accepts NaN) must not 500 in JSONResponse.
    resp = client.post(
        "/api/v1/agent/mcp",
        headers={**auth, "Content-Type": "application/json"},
        content=b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
    )
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32600

    # Lone surrogate in a tool name must not crash audit persistence or JSON-RPC errors.
    resp = client.post(
        "/api/v1/agent/mcp",
        headers={**auth, "Content-Type": "application/json"},
        content=b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"\\ud800"}}',
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"]["code"] == -32602
    assert body["error"]["message"] == "Unknown tool: ?"

    # Lone surrogate in a JSON-RPC id must not crash JSONResponse encoding (500).
    resp = client.post(
        "/api/v1/agent/mcp",
        headers={**auth, "Content-Type": "application/json"},
        content=b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
    )
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32600
    assert resp.json()["id"] is None

    # Deeply nested JSON-RPC id (container) must not be echoed into JSONResponse and 500.
    nested_id = b'{"jsonrpc":"2.0","id":' + b"[" * 2000 + b"]" * 2000 + b',"method":"ping"}'
    resp = client.post(
        "/api/v1/agent/mcp",
        headers={**auth, "Content-Type": "application/json"},
        content=nested_id,
    )
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == -32600
    assert resp.json()["id"] is None

    # Deeply nested JSON body must return a JSON-RPC parse error, not a 500.
    deep = b'{"jsonrpc":"2.0","id":1,"method":"ping","x":' + b"[" * 20000 + b"]" * 20000 + b"}"
    resp = client.post(
        "/api/v1/agent/mcp",
        headers={**auth, "Content-Type": "application/json"},
        content=deep,
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700

    audit = client.get("/api/v1/agent/audit", headers=op)
    assert audit.status_code == 200
    targets = [entry["path_or_tool"] for entry in audit.json()["entries"]]
    assert "mcp:tool:?" in targets
    assert "mcp:invalid_json" in targets
    assert "mcp:invalid_request" in targets


def test_public_root_route_slash_is_enforced_as_exact(tmp_path: Path) -> None:
    app = FastAPI(title="Root Exact Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @app.get("/")
    def root() -> dict[str, Any]:
        return {"home": True}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    mount_agent_ready(
        app,
        product_name="Root Exact",
        version="1.0.0",
        summary="Root route exact matching test.",
        store=store,
        require_operator=require_operator,
        public_routes=("/", "/health"),
    )
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    assert client.get("/").status_code == 200
    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200
    resp = client.get("/")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "public_agents_disabled"

    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": True}).status_code == 200
    openapi = client.get("/api/v1/public/openapi.json").json()
    assert "/" in openapi["paths"]


def test_public_openapi_does_not_expand_template_to_private_route_names(tmp_path: Path) -> None:
    app = FastAPI(title="Template Literal Module", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401)
        return x_operator

    @app.get("/m/{item_id}")
    def item(item_id: str) -> dict[str, Any]:
        return {"item_id": item_id}

    @app.get("/m/{item_id}/history")
    def item_history(item_id: str) -> dict[str, Any]:
        return {"item_id": item_id}

    @app.get("/m/settings")
    def settings() -> dict[str, Any]:
        return {"private": True}

    @app.get("/m/settings/history")
    def settings_history() -> dict[str, Any]:
        return {"private": True}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    mount_agent_ready(
        app,
        product_name="Template Literal",
        version="1.0.0",
        summary="OpenAPI template literal matching test.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/m/{item_id}", "/m/{item_id}/"),
    )
    client = TestClient(app)
    openapi = client.get("/api/v1/public/openapi.json").json()
    paths = set(openapi["paths"])
    assert "/m/{item_id}" in paths
    assert "/m/{item_id}/history" in paths
    assert "/m/settings" not in paths
    assert "/m/settings/history" not in paths


def test_human_only_gate_rejects_tab_and_duplicate_authorization_headers(tmp_path: Path) -> None:
    from starlette.requests import Request

    from townlight_core.agent_ready import HumanOnlyAccessError

    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}
    assert client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"delegated_agents_enabled": True},
    ).status_code == 200
    created = client.post(
        "/api/v1/agent/tokens",
        headers=op,
        json={"name": "tab-agent", "scopes": ["read"]},
    )
    assert created.status_code == 201
    bearer = created.json()["bearer_token"]

    for header_value in (
        f"Bearer\t{bearer}",
        f"BEARER\t{bearer}",
        f"Bearer \t {bearer}",
    ):
        resp = client.get("/api/v1/agent/policy", headers={"Authorization": header_value})
        assert resp.status_code == 403, header_value
        assert client.put(
            "/api/v1/agent/policy",
            headers={**op, "Authorization": header_value},
            json={"ai_training_allowed": True},
        ).status_code == 403
        assert client.post(
            "/api/staff/release",
            headers={**op, "Authorization": header_value},
        ).status_code == 403

    # Duplicate Authorization headers: an agent token in any header is rejected.
    dup_headers = [
        ("Authorization", "Basic dXNlcjpwYXNz"),
        ("Authorization", f"Bearer {bearer}"),
    ]
    assert client.get("/api/v1/agent/policy", headers=dup_headers).status_code == 403
    assert client.get(
        "/api/v1/agent/policy",
        headers=[("Authorization", f"Bearer\t{bearer}"), ("Authorization", "Basic abc")],
    ).status_code == 403

    # Direct Request check with duplicate raw headers (and comma-combined value).
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"authorization", b"Basic dXNlcjpwYXNz"),
            (b"authorization", f"Bearer\t{bearer}".encode()),
        ],
    }
    with pytest.raises(HumanOnlyAccessError):
        assert_human_only_route(Request(scope))
    combined_scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"authorization", f"Basic abc, Bearer {bearer}".encode())],
    }
    with pytest.raises(HumanOnlyAccessError):
        assert_human_only_route(Request(combined_scope))


def test_trailing_newline_and_root_path_enforce_public_policy_and_rate_limit(tmp_path: Path) -> None:
    from townlight_core.agent_ready.openapi import matches_public_path, strip_root_prefix

    app, _ = _make_app(tmp_path)
    client = TestClient(app)
    op = {"X-Operator": "clerk-1"}

    assert strip_root_prefix("/foo\n", "") == "/foo"
    assert strip_root_prefix("//foo", "") == "/foo"
    assert strip_root_prefix("/core/api/v1/public/x\n", "/core/") == "/api/v1/public/x"
    assert strip_root_prefix("/core//api/v1/public/x", "/core/") == "/api/v1/public/x"
    kw = {
        "allowed_exact": ("/health", "/api/v1/public/catalog"),
        "allowed_prefixes": ("/api/v1/public/",),
        "denied_prefixes": ("/api/v1/agent", "/api/staff"),
    }
    assert matches_public_path("/api/v1/public/catalog\n", **kw) is True
    assert matches_public_path("/core/api/v1/public/catalog\n", root_path="/core/", **kw) is True
    assert matches_public_path("/core/health\n", root_path="/core/", **kw) is True

    # OFF switch applies to trailing-newline and mounted/trailing-slash root_path variants.
    assert client.put(
        "/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}
    ).status_code == 200
    for path in (
        "/api/v1/public/catalog%0A",
        "/llms.txt%0A",
        "/api/v1/public/openapi.json%0A",
    ):
        resp = client.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"
    assert client.get("/health").status_code == 200
    for path in ("/health%0A", "/healthz%0A", "/robots.txt%0A"):
        resp = client.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    mounted = TestClient(app, root_path="/core")
    for path in (
        "/core/api/v1/public/catalog",
        "/core/api/v1/public/catalog%0A",
        "/core/llms.txt%0A",
        "/core/api/v1/public/openapi.json%0A",
    ):
        resp = mounted.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"
    assert mounted.get("/core/health").status_code == 200

    prefixed = TestClient(app, client=("198.51.100.51", 50000), root_path="/core/")
    for path in (
        "/core//api/v1/public/catalog",
        "/core//llms.txt",
        "/core//api/v1/public/openapi.json",
    ):
        resp = prefixed.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    # Rate limit applies to trailing-newline and trailing-slash root_path variants.
    assert client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    limited = TestClient(app, client=("198.51.100.52", 50000))
    first = limited.get("/api/v1/public/catalog%0A")
    assert first.status_code in {200, 404}, first.text
    second = limited.get("/api/v1/public/catalog%0A")
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "public_rate_limited"

    limited_mounted = TestClient(app, client=("198.51.100.53", 50000), root_path="/core/")
    first_m = limited_mounted.get("/core//api/v1/public/catalog")
    assert first_m.status_code in {200, 404}, first_m.text
    second_m = limited_mounted.get("/core//api/v1/public/catalog")
    assert second_m.status_code == 429
    assert second_m.json()["error"]["code"] == "public_rate_limited"

    limited_disc = TestClient(app, client=("198.51.100.54", 50000))
    first_d = limited_disc.get("/llms.txt%0A")
    assert first_d.status_code in {200, 404}, first_d.text
    second_d = limited_disc.get("/llms.txt%0A")
    assert second_d.status_code == 429

    # Trailing-slash root_path with doubled slash counts the discovery request once.
    limited_root = TestClient(app, client=("198.51.100.55", 50000), root_path="/core/")
    first_r = limited_root.get("/core//llms.txt")
    assert first_r.status_code in {200, 404}, first_r.text
    second_r = limited_root.get("/core//llms.txt")
    assert second_r.status_code == 429


def test_health_and_robots_stay_exempt_when_proxy_strips_root_path_prefix(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)
    op = {"X-Operator": "clerk-1"}
    # Proxy sets root_path="/core" but forwards paths without the /core prefix.
    proxied = TestClient(app, root_path="/core")
    assert proxied.get("/health").status_code == 200
    assert proxied.get("/robots.txt").status_code == 200

    client_off = TestClient(app, root_path="/core")
    assert client_off.put(
        "/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}
    ).status_code == 200
    health_off = proxied.get("/health")
    assert health_off.status_code == 200
    robots_off = proxied.get("/robots.txt")
    assert robots_off.status_code == 200
    assert "search=no" in robots_off.text
    # Trailing-newline health/robots are still not exempt even with stripped prefix.
    for path in ("/health%0A", "/robots.txt%0A"):
        resp = proxied.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    assert client_off.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    limited = TestClient(app, client=("198.51.100.61", 50000), root_path="/core")
    for _ in range(4):
        assert limited.get("/health").status_code == 200
        assert limited.get("/robots.txt").status_code == 200


def test_trailing_newline_parameter_route_with_root_path_enforces_public_policy(tmp_path: Path) -> None:
    app = FastAPI(title="Template Demo", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401, detail="Operator session required.")
        return x_operator

    @app.get("/m/{item_id}")
    def item(item_id: str) -> dict[str, Any]:
        return {"id": item_id}

    mount_agent_ready(
        app,
        product_name="Template Demo",
        version="1.0.0",
        summary="Template route with root_path.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/m/{id}"),
    )
    op = {"X-Operator": "clerk-1"}
    plain = TestClient(app)
    mounted = TestClient(app, root_path="/core")
    assert plain.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200
    for client, path in (
        (plain, "/m/%0D"),
        (plain, "/m/%0A"),
        (mounted, "/core/m/%0D"),
        (mounted, "/core/m/%0A"),
    ):
        resp = client.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    assert plain.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    limited = TestClient(app, client=("198.51.100.62", 50000), root_path="/core")
    for path in ("/core/m/%0D", "/core/m/%0A"):
        statuses = [limited.get(path).status_code for _ in range(4)]
        assert statuses[0] == 200, (path, statuses)
        assert statuses[1:] == [429, 429, 429], (path, statuses)
        # Reset the shared limiter bucket between paths by using a fresh client.
        limited = TestClient(app, client=("198.51.100.63", 50000), root_path="/core")


def test_trailing_slash_public_variants_enforce_off_switch_and_rate_limit(tmp_path: Path) -> None:
    app = FastAPI(title="Slash Demo", version="1.0.0")
    store = AgentAccessStore(tmp_path / "agent-access.json", valid_scopes=("read",))

    def require_operator(x_operator: str | None = Header(default=None)) -> str:
        if x_operator != "clerk-1":
            raise HTTPException(status_code=401, detail="Operator session required.")
        return x_operator

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/v1/public/items")
    def items() -> dict[str, Any]:
        return {"items": []}

    @app.get("/api/v1/public/trail/")
    def trail() -> dict[str, Any]:
        return {"trail": []}

    @app.get("/m/{item_id}")
    def item(item_id: str) -> dict[str, Any]:
        return {"id": item_id}

    mount_agent_ready(
        app,
        product_name="Slash Demo",
        version="1.0.0",
        summary="Trailing-slash public policy regression.",
        store=store,
        require_operator=require_operator,
        public_routes=("/health", "/api/v1/public/items", "/api/v1/public/trail/", "/m/{id}"),
    )
    op = {"X-Operator": "clerk-1"}
    client = TestClient(app)
    assert client.put("/api/v1/agent/policy", headers=op, json={"public_agents_enabled": False}).status_code == 200
    for path in (
        "/api/v1/public/items",
        "/api/v1/public/items/",
        "/api/v1/public/trail",
        "/api/v1/public/trail/",
        "/m/abc",
        "/m/abc/",
        "/health/",
        "/robots.txt/",
        "/llms.txt/",
    ):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 403, (path, resp.status_code)
        assert resp.json()["error"]["code"] == "public_agents_disabled"

    assert client.put(
        "/api/v1/agent/policy",
        headers=op,
        json={"public_agents_enabled": True, "rate_limit_per_minute": 1},
    ).status_code == 200
    rl = TestClient(app, client=("198.51.100.70", 50000))
    assert rl.get("/api/v1/public/items/", follow_redirects=False).status_code == 307
    assert rl.get("/api/v1/public/items/", follow_redirects=False).status_code == 429
    rl2 = TestClient(app, client=("198.51.100.71", 50000))
    assert rl2.get("/m/abc/", follow_redirects=False).status_code == 307
    assert rl2.get("/m/abc/", follow_redirects=False).status_code == 429
