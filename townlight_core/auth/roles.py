"""One machine-readable registry of every Townlight staff role.

This module is the single source of truth for staff role ids, their display
names, their kind, and the modules each role may open. Nothing in Core reads it
yet; later work switches the Rust and Python services to this list.

Department scope is *not* encoded here. New department roles start with an
empty ``modules`` tuple and receive scope from the existing department grant
ledger (``townlight_core.auth.department_scope``).

The module sets for the five legacy roles mirror ``role_module_ids`` in
``desktop/src-tauri/src/auth.rs`` (and ``_ROLE_MODULES`` in the records
backend). ``ALL_MODULES`` is the explicit marker for roles that may open every
module, rather than a copied list that would drift.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

ALL_MODULES = "*"

ROLE_KIND_ADMIN = "admin"
ROLE_KIND_STAFF = "staff"
ROLE_KIND_AUDITOR = "auditor"


@dataclass(frozen=True, slots=True)
class StaffRole:
    """A staff role: stable id, human label, kind and allowed modules."""

    id: str
    display_name: str
    kind: str
    modules: tuple[str, ...]


# The five legacy roles keep exactly the module sets of auth.rs:551.
_LEGACY_ROLES: tuple[StaffRole, ...] = (
    StaffRole("local-admin", "Local Admin", ROLE_KIND_ADMIN, (ALL_MODULES,)),
    StaffRole("city-staff", "City Staff", ROLE_KIND_STAFF, (ALL_MODULES,)),
    StaffRole(
        "clerk",
        "City Clerk",
        ROLE_KIND_STAFF,
        (
            "townlight_meetings",
            "townlight_notice",
            "townlight_access",
            "townlight_comms",
            "townlight_parks",
            "townlight_utilities",
            "townlight_library",
            "townlight_elections",
            "townlight_311",
        ),
    ),
    StaffRole("records-staff", "Records Staff", ROLE_KIND_STAFF, ("townlight_records",)),
    StaffRole("code-staff", "Code Staff", ROLE_KIND_STAFF, ("townlight_code",)),
)

# New flat staff roles. Empty module sets until their department grants exist;
# ``read-only-auditor`` is the one auditor.
_NEW_ROLES: tuple[StaffRole, ...] = (
    StaffRole("finance", "Finance", ROLE_KIND_STAFF, ()),
    StaffRole("cashier", "Cashier", ROLE_KIND_STAFF, ()),
    StaffRole("utility", "Utility", ROLE_KIND_STAFF, ()),
    StaffRole("hr", "Human Resources", ROLE_KIND_STAFF, ()),
    StaffRole("attorney", "City Attorney", ROLE_KIND_STAFF, ()),
    StaffRole("court", "Court", ROLE_KIND_STAFF, ()),
    StaffRole("planner", "Planner", ROLE_KIND_STAFF, ()),
    StaffRole("inspector", "Inspector", ROLE_KIND_STAFF, ()),
    StaffRole("public-works", "Public Works", ROLE_KIND_STAFF, ()),
    StaffRole("librarian", "Librarian", ROLE_KIND_STAFF, ()),
    StaffRole("parks", "Parks", ROLE_KIND_STAFF, ()),
    StaffRole("elections", "Elections", ROLE_KIND_STAFF, ()),
    StaffRole("read-only-auditor", "Read-Only Auditor", ROLE_KIND_AUDITOR, ()),
    StaffRole("dispatcher", "Dispatcher", ROLE_KIND_STAFF, ()),
    StaffRole("police-records-clerk", "Police Records Clerk", ROLE_KIND_STAFF, ()),
    StaffRole("probation-officer", "Probation Officer", ROLE_KIND_STAFF, ()),
    StaffRole("payroll-administrator", "Payroll Administrator", ROLE_KIND_STAFF, ()),
    StaffRole("risk-manager", "Risk Manager", ROLE_KIND_STAFF, ()),
    StaffRole("pension-administrator", "Pension Administrator", ROLE_KIND_STAFF, ()),
    StaffRole("housing-specialist", "Housing Specialist", ROLE_KIND_STAFF, ()),
    StaffRole("fleet-manager", "Fleet Manager", ROLE_KIND_STAFF, ()),
)

STAFF_ROLES: tuple[StaffRole, ...] = _LEGACY_ROLES + _NEW_ROLES

_BY_ID: dict[str, StaffRole] = {role.id: role for role in STAFF_ROLES}


def role_ids() -> tuple[str, ...]:
    """Return every registered role id in registry order."""

    return tuple(role.id for role in STAFF_ROLES)


def get_role(role_id: str) -> StaffRole:
    """Return the role for ``role_id``; raise ``KeyError`` when unknown."""

    try:
        return _BY_ID[role_id]
    except KeyError:
        raise KeyError(f"unknown staff role: {role_id!r}") from None


def role_allows_module(role_id: str, module_id: str) -> bool:
    """Return whether ``role_id`` may open ``module_id``.

    Raises ``KeyError`` for an unknown role id, matching :func:`get_role`.
    """

    role = get_role(role_id)
    if ALL_MODULES in role.modules:
        return True
    return module_id in role.modules


def registry_as_json() -> str:
    """Return the registry as stable JSON (sorted keys) for other runtimes."""

    payload = {
        role.id: {
            "id": role.id,
            "display_name": role.display_name,
            "kind": role.kind,
            "modules": list(role.modules),
        }
        for role in STAFF_ROLES
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


__all__ = [
    "ALL_MODULES",
    "ROLE_KIND_ADMIN",
    "ROLE_KIND_AUDITOR",
    "ROLE_KIND_STAFF",
    "STAFF_ROLES",
    "StaffRole",
    "get_role",
    "registry_as_json",
    "role_allows_module",
    "role_ids",
]
