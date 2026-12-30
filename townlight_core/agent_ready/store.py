"""Atomic, fail-closed AgentAccessStore for scoped Bearer tokens, policy, and audit."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from townlight_core.agent_ready.policy import (
    DEFAULT_RATE_LIMIT_PER_MINUTE,
    MAX_RATE_LIMIT_PER_MINUTE,
    AgentAccessPolicy,
)

LOGGER = logging.getLogger("townlight_core.agent_ready")

TOKEN_PREFIX = "tl_agent_"
MAX_AUDIT_ENTRIES = 250
MAX_ACTIVE_TOKENS = 64
MAX_RETAINED_INACTIVE_TOKENS = 128
INVALID_AUTH_LIMIT_PER_MINUTE = 30
WINDOW_MS = 60_000


class AgentStoreError(Exception):
    """Validation or storage error raised by AgentAccessStore."""

    def __init__(self, message: str, *, kind: str = "validation") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class BearerAuthFailure:
    status: int
    code: str
    message: str
    retry_after_secs: int | None = None


@dataclass(frozen=True)
class VerifiedAgentPrincipal:
    token_id: str
    token_name: str
    scopes: frozenset[str]


@dataclass
class AgentTokenSummary:
    id: str
    name: str
    scopes: list[str]
    created_at_unix_ms: int
    expires_at_unix_ms: int | None
    revoked_at_unix_ms: int | None
    created_by: str


@dataclass
class _StoredToken:
    id: str
    name: str
    scopes: list[str]
    secret_sha256: str
    created_at_unix_ms: int
    expires_at_unix_ms: int | None
    revoked_at_unix_ms: int | None
    created_by: str

    def summary(self) -> AgentTokenSummary:
        return AgentTokenSummary(
            id=self.id,
            name=self.name,
            scopes=list(self.scopes),
            created_at_unix_ms=self.created_at_unix_ms,
            expires_at_unix_ms=self.expires_at_unix_ms,
            revoked_at_unix_ms=self.revoked_at_unix_ms,
            created_by=self.created_by,
        )


@dataclass
class AgentAuditEntry:
    timestamp_unix_ms: int
    token_id: str | None
    token_name: str | None
    method: str
    target: str
    outcome: str
    status_code: int


@dataclass
class RejectedCallSummary:
    total: int = 0
    disabled_403: int = 0
    auth_failed_401: int = 0
    revoked_401: int = 0
    expired_401: int = 0
    rate_limited_429: int = 0
    last_rejected_unix_ms: int | None = None


@dataclass
class _PersistedState:
    policy: AgentAccessPolicy = field(default_factory=AgentAccessPolicy)
    tokens: list[_StoredToken] = field(default_factory=list)
    audit: list[AgentAuditEntry] = field(default_factory=list)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    try:
        with open(tmp, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        if os.name != "nt":
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _state_to_dict(state: _PersistedState) -> dict[str, Any]:
    return {
        "policy": asdict(state.policy),
        "tokens": [asdict(t) for t in state.tokens],
        "audit": [asdict(a) for a in state.audit],
    }


def _state_from_dict(raw: Any) -> _PersistedState:
    if not isinstance(raw, dict):
        raise ValueError("Agent access state root must be a JSON object.")
    pol_raw = raw.get("policy") or {}
    if not isinstance(pol_raw, dict):
        raise ValueError("Agent access policy must be a JSON object.")
    policy = AgentAccessPolicy(
        public_agents_enabled=bool(pol_raw.get("public_agents_enabled", True)),
        ai_training_allowed=bool(pol_raw.get("ai_training_allowed", False)),
        delegated_agents_enabled=bool(pol_raw.get("delegated_agents_enabled", False)),
        rate_limit_per_minute=pol_raw.get("rate_limit_per_minute", DEFAULT_RATE_LIMIT_PER_MINUTE),
    ).clamped()

    tokens_raw = raw.get("tokens") or []
    if not isinstance(tokens_raw, list):
        raise ValueError("Agent access tokens must be a JSON list.")
    tokens: list[_StoredToken] = []
    for item in tokens_raw:
        if not isinstance(item, dict):
            raise ValueError("Agent token entry must be a JSON object.")
        tokens.append(
            _StoredToken(
                id=str(item["id"]),
                name=str(item["name"]),
                scopes=[str(s) for s in item.get("scopes", [])],
                secret_sha256=str(item["secret_sha256"]),
                created_at_unix_ms=int(item["created_at_unix_ms"]),
                expires_at_unix_ms=int(item["expires_at_unix_ms"])
                if item.get("expires_at_unix_ms") is not None
                else None,
                revoked_at_unix_ms=int(item["revoked_at_unix_ms"])
                if item.get("revoked_at_unix_ms") is not None
                else None,
                created_by=str(item.get("created_by", "")),
            )
        )

    audit_raw = raw.get("audit") or []
    if not isinstance(audit_raw, list):
        raise ValueError("Agent access audit must be a JSON list.")
    audit: list[AgentAuditEntry] = []
    for item in audit_raw[-MAX_AUDIT_ENTRIES:]:
        if not isinstance(item, dict):
            raise ValueError("Agent audit entry must be a JSON object.")
        audit.append(
            AgentAuditEntry(
                timestamp_unix_ms=int(item["timestamp_unix_ms"]),
                token_id=str(item["token_id"]) if item.get("token_id") is not None else None,
                token_name=str(item["token_name"]) if item.get("token_name") is not None else None,
                method=str(item["method"]),
                target=str(item["target"]),
                outcome=str(item["outcome"]),
                status_code=int(item["status_code"]),
            )
        )
    return _PersistedState(policy=policy, tokens=tokens, audit=audit)


def _prune_inactive_tokens(tokens: list[_StoredToken], now_ms: int) -> list[_StoredToken]:
    inactive: list[tuple[int, int]] = []
    for idx, tok in enumerate(tokens):
        is_inactive = tok.revoked_at_unix_ms is not None or (
            tok.expires_at_unix_ms is not None and now_ms >= tok.expires_at_unix_ms
        )
        if is_inactive:
            ts = tok.revoked_at_unix_ms if tok.revoked_at_unix_ms is not None else (tok.expires_at_unix_ms or 0)
            inactive.append((idx, ts))
    if len(inactive) <= MAX_RETAINED_INACTIVE_TOKENS:
        return tokens
    inactive.sort(key=lambda pair: pair[1])
    drop = {idx for idx, _ in inactive[: len(inactive) - MAX_RETAINED_INACTIVE_TOKENS]}
    return [tok for idx, tok in enumerate(tokens) if idx not in drop]


class AgentAccessStore:
    """Thread-safe, fail-closed store for agent policy, Bearer tokens, and audit logs."""

    def __init__(
        self,
        state_path: Path,
        *,
        valid_scopes: Sequence[str] = ("read", "schedule_read"),
        default_policy: AgentAccessPolicy | None = None,
    ) -> None:
        self._path = Path(state_path)
        self._valid_scopes = frozenset(valid_scopes)
        self._lock = threading.Lock()
        self._rate_windows: dict[str, deque[int]] = {}
        self._invalid_auth_window: deque[int] = deque()
        self._rejected = RejectedCallSummary()
        self._ping_count = 0
        self._last_ping_unix_ms: int | None = None
        self._audit_persist_failures = 0
        self._state = self._load_initial(default_policy or AgentAccessPolicy())

    def _load_initial(self, default_policy: AgentAccessPolicy) -> _PersistedState:
        if not self._path.exists():
            return _PersistedState(policy=default_policy.clamped())
        try:
            parsed = json.loads(self._path.read_text(encoding="utf-8"))
            return _state_from_dict(parsed)
        except Exception as exc:
            stamp = _now_ms()
            backup = self._path.with_name(f"{self._path.name}.corrupt.{stamp}")
            renamed = False
            try:
                self._path.rename(backup)
                renamed = True
                LOGGER.warning("Quarantined corrupt agent access sidecar to %s", backup)
            except OSError as rename_exc:
                LOGGER.warning(
                    "Failed to quarantine corrupt agent access sidecar %s -> %s: %s",
                    self._path,
                    backup,
                    rename_exc,
                )
            LOGGER.warning(
                "Corrupt agent access state (%s) at %s; failing closed across restarts.",
                exc,
                self._path,
            )
            closed = _PersistedState(
                policy=AgentAccessPolicy(
                    public_agents_enabled=False,
                    ai_training_allowed=False,
                    delegated_agents_enabled=False,
                    rate_limit_per_minute=DEFAULT_RATE_LIMIT_PER_MINUTE,
                ),
                tokens=[],
                audit=[],
            )
            if renamed:
                try:
                    _atomic_write_json(self._path, _state_to_dict(closed))
                except Exception as write_exc:
                    LOGGER.warning(
                        "Failed to persist closed fallback state to %s: %s",
                        self._path,
                        write_exc,
                    )
            return closed

    def policy(self) -> AgentAccessPolicy:
        with self._lock:
            return self._state.policy

    def update_policy(
        self,
        *,
        public_agents_enabled: bool | None = None,
        ai_training_allowed: bool | None = None,
        delegated_agents_enabled: bool | None = None,
        rate_limit_per_minute: int | None = None,
    ) -> AgentAccessPolicy:
        with self._lock:
            cur = self._state.policy
            limit = cur.rate_limit_per_minute if rate_limit_per_minute is None else rate_limit_per_minute
            if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_RATE_LIMIT_PER_MINUTE):
                raise AgentStoreError(
                    f"rate_limit_per_minute must be between 1 and {MAX_RATE_LIMIT_PER_MINUTE}.",
                    kind="validation",
                )
            nxt_policy = AgentAccessPolicy(
                public_agents_enabled=cur.public_agents_enabled if public_agents_enabled is None else bool(public_agents_enabled),
                ai_training_allowed=cur.ai_training_allowed if ai_training_allowed is None else bool(ai_training_allowed),
                delegated_agents_enabled=cur.delegated_agents_enabled if delegated_agents_enabled is None else bool(delegated_agents_enabled),
                rate_limit_per_minute=limit,
            )
            nxt_state = _PersistedState(
                policy=nxt_policy,
                tokens=list(self._state.tokens),
                audit=list(self._state.audit),
            )
            try:
                _atomic_write_json(self._path, _state_to_dict(nxt_state))
            except Exception as exc:
                raise AgentStoreError(f"Failed to persist policy: {exc}", kind="storage") from exc
            self._state = nxt_state
            return nxt_policy

    def list_tokens(self) -> list[AgentTokenSummary]:
        with self._lock:
            return [t.summary() for t in self._state.tokens]

    def create_token(
        self,
        *,
        name: str,
        scopes: Sequence[str] = (),
        ttl_seconds: int | None = None,
        created_by: str = "operator",
        now_ms: int | None = None,
    ) -> tuple[AgentTokenSummary, str]:
        ts = _now_ms() if now_ms is None else now_ms
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 80:
            raise AgentStoreError("Token name must be 1..=80 characters.", kind="validation")
        if not scopes:
            norm_scopes = ["read"] if "read" in self._valid_scopes else sorted(self._valid_scopes)[:1]
        else:
            seen: set[str] = set()
            for raw_scope in scopes:
                s = raw_scope.strip()
                if s not in self._valid_scopes:
                    raise AgentStoreError(
                        f"Unsupported scope '{s}'. Allowed: {', '.join(sorted(self._valid_scopes))}",
                        kind="validation",
                    )
                seen.add(s)
            norm_scopes = sorted(seen)
        expires_at: int | None = None
        if ttl_seconds is not None:
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
                raise AgentStoreError("ttl_seconds must be a positive integer.", kind="validation")
            expires_at = ts + ttl_seconds * 1000

        token_id = secrets.token_hex(8)
        secret_part = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode("ascii").rstrip("=")
        bearer = f"{TOKEN_PREFIX}{token_id}.{secret_part}"
        stored = _StoredToken(
            id=token_id,
            name=clean_name,
            scopes=norm_scopes,
            secret_sha256=_sha256_hex(secret_part),
            created_at_unix_ms=ts,
            expires_at_unix_ms=expires_at,
            revoked_at_unix_ms=None,
            created_by=created_by,
        )
        with self._lock:
            active_count = sum(
                1
                for t in self._state.tokens
                if t.revoked_at_unix_ms is None and (t.expires_at_unix_ms is None or ts < t.expires_at_unix_ms)
            )
            if active_count >= MAX_ACTIVE_TOKENS:
                raise AgentStoreError(f"Maximum of {MAX_ACTIVE_TOKENS} active agent tokens reached.", kind="validation")
            tokens = _prune_inactive_tokens([*self._state.tokens, stored], ts)
            nxt_state = _PersistedState(policy=self._state.policy, tokens=tokens, audit=list(self._state.audit))
            try:
                _atomic_write_json(self._path, _state_to_dict(nxt_state))
            except Exception as exc:
                raise AgentStoreError(f"Failed to persist token: {exc}", kind="storage") from exc
            self._state = nxt_state
            return stored.summary(), bearer

    def revoke_token(self, token_id: str, *, now_ms: int | None = None) -> AgentTokenSummary | None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            idx = next((i for i, t in enumerate(self._state.tokens) if t.id == token_id), None)
            if idx is None:
                return None
            tokens = list(self._state.tokens)
            cur = tokens[idx]
            if cur.revoked_at_unix_ms is None:
                cur = _StoredToken(
                    id=cur.id,
                    name=cur.name,
                    scopes=list(cur.scopes),
                    secret_sha256=cur.secret_sha256,
                    created_at_unix_ms=cur.created_at_unix_ms,
                    expires_at_unix_ms=cur.expires_at_unix_ms,
                    revoked_at_unix_ms=ts,
                    created_by=cur.created_by,
                )
                tokens[idx] = cur
                tokens = _prune_inactive_tokens(tokens, ts)
                nxt_state = _PersistedState(policy=self._state.policy, tokens=tokens, audit=list(self._state.audit))
                try:
                    _atomic_write_json(self._path, _state_to_dict(nxt_state))
                except Exception as exc:
                    raise AgentStoreError(f"Failed to persist revocation: {exc}", kind="storage") from exc
                self._state = nxt_state
            return cur.summary()

    def _invalid_auth_failure(self, now_ms: int, code: str, message: str) -> BearerAuthFailure:
        cutoff = now_ms - WINDOW_MS
        while self._invalid_auth_window and self._invalid_auth_window[0] <= cutoff:
            self._invalid_auth_window.popleft()
        if len(self._invalid_auth_window) >= INVALID_AUTH_LIMIT_PER_MINUTE:
            oldest = self._invalid_auth_window[0]
            retry_after = max(1, (oldest + WINDOW_MS - now_ms + 999) // 1000)
            return BearerAuthFailure(
                status=429,
                code="agent_auth_rate_limited",
                message="Too many invalid agent authentication attempts.",
                retry_after_secs=retry_after,
            )
        self._invalid_auth_window.append(now_ms)
        return BearerAuthFailure(status=401, code=code, message=message)

    def authenticate_bearer(
        self,
        auth_header: str | None,
        *,
        now_ms: int | None = None,
    ) -> VerifiedAgentPrincipal | BearerAuthFailure:
        """Verify Authorization: Bearer tl_agent_... without locking out valid tokens."""
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            if not self._state.policy.delegated_agents_enabled:
                return BearerAuthFailure(
                    status=403,
                    code="delegated_agents_disabled",
                    message="Delegated agent access is disabled by the operator.",
                )
            # Missing Authorization header does NOT consume invalid-auth throttle.
            if not auth_header or not auth_header.strip():
                return BearerAuthFailure(
                    status=401,
                    code="agent_token_required",
                    message="Missing Authorization: Bearer <agent-token> header.",
                )
            raw = auth_header.strip()
            if len(raw) < 7 or raw[:7].lower() != "bearer ":
                return self._invalid_auth_failure(
                    ts, "invalid_agent_token", "Authorization header must use Bearer <agent-token>."
                )
            token_str = raw[7:].strip()
            if not token_str.startswith(TOKEN_PREFIX):
                return self._invalid_auth_failure(ts, "invalid_agent_token", "Invalid agent token format.")
            rest = token_str[len(TOKEN_PREFIX) :]
            if "." not in rest:
                return self._invalid_auth_failure(ts, "invalid_agent_token", "Invalid agent token format.")
            token_id, secret_part = rest.split(".", 1)
            if not token_id or not secret_part:
                return self._invalid_auth_failure(ts, "invalid_agent_token", "Invalid agent token format.")

            matched = next((t for t in self._state.tokens if t.id == token_id), None)
            if matched is None:
                return self._invalid_auth_failure(ts, "invalid_agent_token", "Unknown or invalid agent token.")
            candidate_hash = _sha256_hex(secret_part)
            if not hmac.compare_digest(matched.secret_sha256, candidate_hash):
                return self._invalid_auth_failure(ts, "invalid_agent_token", "Unknown or invalid agent token.")
            if matched.revoked_at_unix_ms is not None:
                return BearerAuthFailure(
                    status=401, code="agent_token_revoked", message="Agent token has been revoked."
                )
            if matched.expires_at_unix_ms is not None and ts >= matched.expires_at_unix_ms:
                return BearerAuthFailure(
                    status=401, code="agent_token_expired", message="Agent token has expired."
                )
            return VerifiedAgentPrincipal(
                token_id=matched.id,
                token_name=matched.name,
                scopes=frozenset(matched.scopes),
            )

    def check_rate_limit(self, token_id: str, *, now_ms: int | None = None) -> int | None:
        """Return Retry-After seconds if rate-limited, else None."""
        ts = _now_ms() if now_ms is None else now_ms
        cutoff = ts - WINDOW_MS
        with self._lock:
            limit = self._state.policy.rate_limit_per_minute
            stale = [k for k, dq in self._rate_windows.items() if not dq or dq[-1] <= cutoff]
            for k in stale:
                del self._rate_windows[k]
            dq = self._rate_windows.setdefault(token_id, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return max(1, (dq[0] + WINDOW_MS - ts + 999) // 1000)
            dq.append(ts)
            return None

    def record_ping(self, *, now_ms: int | None = None) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            self._ping_count += 1
            self._last_ping_unix_ms = ts

    def record_rejected(self, code: str, *, now_ms: int | None = None) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            self._rejected.total += 1
            if code == "delegated_agents_disabled":
                self._rejected.disabled_403 += 1
            elif code == "agent_token_revoked":
                self._rejected.revoked_401 += 1
            elif code == "agent_token_expired":
                self._rejected.expired_401 += 1
            elif code in {"agent_rate_limited", "agent_auth_rate_limited"}:
                self._rejected.rate_limited_429 += 1
            else:
                self._rejected.auth_failed_401 += 1
            self._rejected.last_rejected_unix_ms = ts

    def record_audit(
        self,
        *,
        token_id: str | None,
        token_name: str | None,
        method: str,
        target: str,
        outcome: str,
        status_code: int,
        now_ms: int | None = None,
    ) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        entry = AgentAuditEntry(
            timestamp_unix_ms=ts,
            token_id=token_id,
            token_name=token_name,
            method=method,
            target=_truncate(target, 256),
            outcome=_truncate(outcome, 64),
            status_code=status_code,
        )
        with self._lock:
            audit = [*self._state.audit, entry][-MAX_AUDIT_ENTRIES:]
            nxt_state = _PersistedState(policy=self._state.policy, tokens=list(self._state.tokens), audit=audit)
            try:
                _atomic_write_json(self._path, _state_to_dict(nxt_state))
            except Exception as exc:
                self._audit_persist_failures += 1
                LOGGER.warning("Failed to persist agent audit entry to %s: %s", self._path, exc)
            else:
                self._state = nxt_state

    def audit_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "entries": [asdict(e) for e in reversed(self._state.audit)],
                "rejected_summary": asdict(self._rejected),
                "ping_count": self._ping_count,
                "last_ping_unix_ms": self._last_ping_unix_ms,
                "audit_persist_failures": self._audit_persist_failures,
            }
