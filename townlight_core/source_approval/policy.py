# SPDX-License-Identifier: Apache-2.0
"""Self-approval setting for the shared source-approval store.

Self-approval is PROHIBITED by default: the actor who authored a revision may not approve
that same revision unless the deployment explicitly opts in with ``allow``. The check is a
pure function so products and tests can exercise the policy without a database.
"""

from __future__ import annotations

from enum import StrEnum

from townlight_core.source_approval.errors import SelfApprovalProhibited


class SelfApprovalPolicy(StrEnum):
    """Whether an author may approve their own revision."""

    PROHIBIT = "prohibit"
    ALLOW = "allow"


def ensure_approval_allowed(
    policy: SelfApprovalPolicy | str,
    *,
    author_id: str,
    actor_id: str,
    scope_id: str,
    identifier: str,
    revision: int,
) -> None:
    """Raise ``SelfApprovalProhibited`` when the policy forbids this actor.

    Anything other than an explicit ``allow`` is treated as ``prohibit``, so a
    misconfigured or unknown setting fails closed.
    """
    try:
        parsed = SelfApprovalPolicy(policy)
    except ValueError as exc:
        raise ValueError(
            f"unknown self-approval policy {policy!r}; expected 'prohibit' or 'allow'"
        ) from exc
    if parsed is SelfApprovalPolicy.ALLOW:
        return
    if actor_id == author_id:
        raise SelfApprovalProhibited(
            "self-approval is prohibited by policy: "
            f"{actor_id!r} authored {scope_id!r}/{identifier!r} revision {revision}"
        )


__all__ = ["SelfApprovalPolicy", "ensure_approval_allowed"]
