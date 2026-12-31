"""Shared ForkCommons Agent-Ready Standard v1.0 helpers for Townlight modules.

Pure stdlib + FastAPI/Pydantic contracts with no running database or Docker
dependency so every Townlight module can expose consistent Level 0-3 agent
discovery, policy toggles, filtered public OpenAPI, scoped Bearer MCP, and
human-only gates.
"""

from townlight_core.agent_ready.openapi import build_public_openapi, matches_public_path
from townlight_core.agent_ready.policy import (
    DEFAULT_RATE_LIMIT_PER_MINUTE,
    MAX_RATE_LIMIT_PER_MINUTE,
    AgentAccessPolicy,
    SlidingWindowRateLimiter,
    env_flag,
    load_policy_from_env,
    render_content_signal,
    render_llms_txt,
    render_robots_txt,
)
from townlight_core.agent_ready.router import (
    HumanOnlyAccessError,
    assert_human_only_route,
    assert_public_agents_enabled,
    mount_agent_ready,
)
from townlight_core.agent_ready.store import (
    MAX_ACTIVE_TOKENS,
    MAX_AUDIT_ENTRIES,
    MAX_RETAINED_INACTIVE_TOKENS,
    TOKEN_PREFIX,
    AgentAccessStore,
    AgentAuditEntry,
    AgentStoreError,
    AgentTokenSummary,
    BearerAuthFailure,
    RejectedCallSummary,
    VerifiedAgentPrincipal,
)

__all__ = [
    "DEFAULT_RATE_LIMIT_PER_MINUTE",
    "MAX_ACTIVE_TOKENS",
    "MAX_AUDIT_ENTRIES",
    "MAX_RATE_LIMIT_PER_MINUTE",
    "MAX_RETAINED_INACTIVE_TOKENS",
    "TOKEN_PREFIX",
    "AgentAccessPolicy",
    "AgentAccessStore",
    "AgentAuditEntry",
    "AgentStoreError",
    "AgentTokenSummary",
    "BearerAuthFailure",
    "HumanOnlyAccessError",
    "RejectedCallSummary",
    "SlidingWindowRateLimiter",
    "VerifiedAgentPrincipal",
    "assert_human_only_route",
    "assert_public_agents_enabled",
    "build_public_openapi",
    "env_flag",
    "load_policy_from_env",
    "matches_public_path",
    "mount_agent_ready",
    "render_content_signal",
    "render_llms_txt",
    "render_robots_txt",
]
