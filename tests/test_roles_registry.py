"""Tests for the single staff role registry."""

from __future__ import annotations

import json

import pytest

from townlight_core.auth.roles import (
    ALL_MODULES,
    STAFF_ROLES,
    StaffRole,
    get_role,
    registry_as_json,
    role_allows_module,
    role_ids,
)

# Expected module sets for the five legacy roles, copied from
# desktop/src-tauri/src/auth.rs:551 (role_module_ids).
EXPECTED_LEGACY_MODULES: dict[str, tuple[str, ...]] = {
    "local-admin": (ALL_MODULES,),
    "city-staff": (ALL_MODULES,),
    "clerk": (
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
    "records-staff": ("townlight_records",),
    "code-staff": ("townlight_code",),
}

NEW_ROLE_IDS = (
    "finance",
    "cashier",
    "utility",
    "hr",
    "attorney",
    "court",
    "planner",
    "inspector",
    "public-works",
    "librarian",
    "parks",
    "elections",
    "read-only-auditor",
    "dispatcher",
    "police-records-clerk",
    "probation-officer",
    "payroll-administrator",
    "risk-manager",
    "pension-administrator",
    "housing-specialist",
    "fleet-manager",
)


def test_registry_has_26_unique_roles() -> None:
    assert len(STAFF_ROLES) == 26
    ids = role_ids()
    assert len(ids) == 26
    assert len(set(ids)) == len(ids)


def test_legacy_roles_keep_the_auth_rs_module_sets() -> None:
    for role_id, expected_modules in EXPECTED_LEGACY_MODULES.items():
        assert get_role(role_id).modules == expected_modules


def test_legacy_wildcard_roles_allow_any_module() -> None:
    assert role_allows_module("local-admin", "townlight_code")
    assert role_allows_module("city-staff", "townlight_records")
    assert role_allows_module("clerk", "townlight_meetings")
    assert not role_allows_module("clerk", "townlight_code")
    assert role_allows_module("records-staff", "townlight_records")
    assert not role_allows_module("records-staff", "townlight_code")


def test_get_role_raises_for_unknown_id() -> None:
    with pytest.raises(KeyError):
        get_role("nope")


def test_registry_as_json_is_stable_across_two_calls() -> None:
    first = registry_as_json()
    second = registry_as_json()
    assert first == second
    # Also stable when the dict is rebuilt from parsed JSON.
    assert json.dumps(json.loads(first), sort_keys=True, separators=(",", ":")) == first


def test_every_new_role_id_is_registered_as_empty_staff_role() -> None:
    for role_id in NEW_ROLE_IDS:
        role = get_role(role_id)
        assert isinstance(role, StaffRole)
        assert role.modules == ()
        if role_id == "read-only-auditor":
            assert role.kind == "auditor"
        else:
            assert role.kind == "staff"
