# SPDX-License-Identifier: Apache-2.0
"""Contract tests for ``townlight_core.scaffold`` (ADR-0007).

These tests assert the properties the beta plan actually needs, not a framework:
the generated project is a valid module by Core's own manifest contract, its code
imports and runs the shipped auth contract, the generator refuses unsafe names and
existing targets, every planned path stays inside the root, and nothing secret or
global is produced.
"""

from __future__ import annotations

import json
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

import townlight_core.scaffold
from townlight_core.auth.roles import role_ids
from townlight_core.platform import (
    ModuleManifest,
    build_module_registry,
    validate_windows_local_manifest,
)
from townlight_core.scaffold import (
    InvalidModuleSpecError,
    ModuleSpec,
    PathContainmentError,
    ScaffoldOptions,
    TargetExistsError,
    UnsafeTargetError,
    assert_known_staff_roles,
    generate_module_project,
    plan_module_project,
)
from townlight_core.scaffold.slices import SLICE_LINES

CORE_ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_SPEC = {
    "module_id": "civicnotes",
    "name": "CivicNotes (synthetic)",
    "description": "Synthetic module used to prove the generator contract.",
    "version": "0.1.0",
    "townlight_core_min_version": "1.3.0.dev1",
    "staff_roles": ("librarian",),
    "route_path": "/notes",
}


def make_spec(**overrides) -> ModuleSpec:
    payload = {**SYNTHETIC_SPEC, **overrides}
    return ModuleSpec.model_validate(payload)


def test_spec_derives_every_identity_from_module_id() -> None:
    spec = make_spec(module_id="civic-note-book", route_path=None)
    assert spec.package_name == "civic_note_book"
    assert spec.token_roles_env_var == "CIVIC_NOTE_BOOK_TOKEN_ROLES"
    assert spec.permission == "civic-note-book-use"
    assert spec.route == "/civic-note-book"
    assert spec.baseline_revision == "civic_note_book_0001_baseline"


@pytest.mark.parametrize(
    "module_id",
    [
        "../escaped",
        "/absolute",
        "CivicNotes",
        "civic notes",
        "civicnotes;rm -rf",
        "notes.exe",
        "townlight_core",
        "tests",
        "json",
        "import",
        "a",
        "-leading",
        "notes/sub",
    ],
)
def test_unsafe_or_reserved_module_ids_are_refused_not_sanitised(module_id: str) -> None:
    with pytest.raises(ValidationError):
        make_spec(module_id=module_id)

    with pytest.raises(InvalidModuleSpecError):
        townlight_core.scaffold.spec.assert_admissible_module_id(module_id)


def test_plan_is_complete_and_pure(tmp_path: Path) -> None:
    spec = make_spec()
    plan = plan_module_project(spec)

    assert not any(tmp_path.iterdir())
    assert plan.project_root_name == "civicnotes"
    paths = set(plan.relative_paths)
    assert {
        "pyproject.toml",
        "README.md",
        ".gitignore",
        "src/civicnotes/__init__.py",
        "src/civicnotes/app.py",
        "src/civicnotes/manifest.py",
        "src/civicnotes/manifest.json",
        "migrations/env.py",
        "migrations/versions/civicnotes_0001_baseline.py",
        "tests/test_civicnotes_contract.py",
        "docs/module.md",
    } <= paths
    # Planning twice is deterministic; no timestamps, tokens or random ids.
    assert plan_module_project(spec).files == plan.files


def test_generated_manifest_is_valid_under_core_contracts() -> None:
    spec = make_spec()
    plan = plan_module_project(spec)
    payload = json.loads(
        next(item.content for item in plan.files if item.relative_path.endswith("manifest.json"))
    )

    manifest = validate_windows_local_manifest(ModuleManifest.model_validate(payload))
    assert manifest.module_id == "civicnotes"
    assert manifest.package_name == "civicnotes"
    assert manifest.enabled_by_default is False
    assert manifest.routes[0].permission == "civicnotes-use"
    assert manifest.migrations[0].id == "civicnotes_0001_baseline"

    # Off by default; an operator selects it explicitly and then it resolves enabled.
    default_registry = build_module_registry([payload], townlight_core_version="1.3.0.dev1")
    assert default_registry.entries[0].status == "disabled"

    registry = build_module_registry(
        [payload],
        townlight_core_version="1.3.0.dev1",
        selected_module_ids={"civicnotes"},
    )
    entry = registry.entries[0]
    assert entry.status == "enabled"
    assert "civicnotes" in registry.enabled_module_ids


def test_generated_sources_carry_license_spdx_and_no_secrets() -> None:
    plan = plan_module_project(make_spec())

    for item in plan.files:
        if item.relative_path.endswith(".py"):
            assert item.content.startswith("# SPDX-License-Identifier: Apache-2.0"), (
                item.relative_path
            )
        assert "password" not in item.content.lower()
        assert "api_key" not in item.content.lower()
        assert not re.search(r"(?i)\b(secret|token)\s*[:=]\s*['\"][A-Za-z0-9_\-]{8,}['\"]", item.content)

    pyproject = next(item.content for item in plan.files if item.relative_path == "pyproject.toml")
    assert 'license = "Apache-2.0"' in pyproject
    assert "townlight_core>=" in pyproject


def test_generated_health_probe_is_the_only_unauthenticated_route() -> None:
    """The generated module may expose liveness, but never staff data, anonymously."""

    plan = plan_module_project(make_spec())
    app_source = next(
        item.content for item in plan.files if item.relative_path.endswith("app.py")
    )
    decorators = re.findall(r"@app\.get\(\"([^\"]+)\"\)", app_source)

    assert decorators == ["/notes/health", "/notes"]
    health_block = app_source.split('@app.get("/notes/health")')[1].split("@app.get")[0]
    home_block = app_source.split('@app.get("/notes")')[1]
    assert "Depends" not in health_block
    assert "Depends(require_module_staff)" in home_block


def test_generated_project_imports_and_runs_the_auth_contract(tmp_path: Path) -> None:
    """The real proof: import the generated package and exercise its staff app."""

    spec = make_spec()
    result = generate_module_project(spec, tmp_path)
    src = result.project_root / "src"

    script = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from fastapi.testclient import TestClient
from civicnotes.app import TOKEN_ROLES_ENV_VAR, create_app
from civicnotes.manifest import load_manifest

manifest = load_manifest()
app = create_app()
os.environ.pop(TOKEN_ROLES_ENV_VAR, None)
unconfigured = TestClient(app).get("/notes").status_code
os.environ[TOKEN_ROLES_ENV_VAR] = '{"synthetic-runner-token": "librarian"}'
client = TestClient(app)
anonymous = client.get("/notes").status_code
unknown = client.get("/notes", headers={"Authorization": "Bearer nope"}).status_code
admitted = client.get("/notes", headers={"Authorization": "Bearer synthetic-runner-token"})
print(json.dumps({
    "module_id": manifest.module_id,
    "version": manifest.version,
    "unconfigured": unconfigured,
    "anonymous": anonymous,
    "unknown": unknown,
    "admitted_status": admitted.status_code,
    "admitted_body": admitted.json(),
    "health": client.get("/notes/health").json(),
}))
"""
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(src)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONPATH": str(CORE_ROOT)},
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)

    assert payload["module_id"] == "civicnotes"
    assert payload["unconfigured"] == 503
    assert payload["anonymous"] == 401
    assert payload["unknown"] == 401
    assert payload["admitted_status"] == 200
    assert payload["admitted_body"]["roles"] == ["librarian"]
    assert payload["health"] == {"module_id": "civicnotes", "status": "ok"}


def test_generated_migration_owns_only_its_own_schema(tmp_path: Path) -> None:
    result = generate_module_project(make_spec(), tmp_path)
    baseline = (result.project_root / "migrations/versions/civicnotes_0001_baseline.py").read_text(
        encoding="utf-8"
    )
    env_py = (result.project_root / "migrations/env.py").read_text(encoding="utf-8")

    assert 'revision = "civicnotes_0001_baseline"' in baseline
    assert "down_revision = None" in baseline
    assert "CREATE SCHEMA IF NOT EXISTS civicnotes" in baseline
    assert "townlight_core" not in baseline.replace("townlight_core.scaffold", "")
    assert "DROP TABLE" not in baseline.split("def downgrade")[0]
    assert "upgrade_to_head" in env_py
    # Alembic creates its version table in civicnotes before the baseline revision runs,
    # so env.py's online path must create the schema first. Without this, a fresh database
    # fails with psycopg2.errors.InvalidSchemaName (found by the disposable PostgreSQL
    # acceptance fixture under work/beta-foundations/scaffold-01/pg-acceptance).
    online = env_py.split("def run_migrations_online")[1]
    assert 'CREATE SCHEMA IF NOT EXISTS civicnotes' in online
    assert online.index("CREATE SCHEMA IF NOT EXISTS civicnotes") < online.index(
        "context.configure("
    )


def test_generate_writes_project_and_never_overwrites(tmp_path: Path) -> None:
    spec = make_spec()
    first = generate_module_project(spec, tmp_path)

    assert first.dry_run is False
    assert set(first.created) == set(plan_module_project(spec).relative_paths)
    assert (first.project_root / "src/civicnotes/app.py").is_file()

    marker = first.project_root / "src/civicnotes/app.py"
    before = marker.read_text(encoding="utf-8")
    with pytest.raises(TargetExistsError):
        generate_module_project(spec, tmp_path)
    assert marker.read_text(encoding="utf-8") == before


def test_existing_target_directory_is_never_merged(tmp_path: Path) -> None:
    existing = tmp_path / "civicnotes"
    existing.mkdir()
    (existing / "keep.txt").write_text("pre-existing\n", encoding="utf-8")

    with pytest.raises(TargetExistsError):
        generate_module_project(make_spec(), tmp_path)
    assert (existing / "keep.txt").read_text(encoding="utf-8") == "pre-existing\n"
    assert sorted(path.name for path in existing.iterdir()) == ["keep.txt"]


def test_dry_run_plans_without_writing(tmp_path: Path) -> None:
    result = generate_module_project(make_spec(), tmp_path, options=ScaffoldOptions(dry_run=True))

    assert result.dry_run is True
    assert not (tmp_path / "civicnotes").exists()


def test_file_target_is_refused(tmp_path: Path) -> None:
    blocker = tmp_path / "civicnotes"
    blocker.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(UnsafeTargetError):
        generate_module_project(make_spec(), tmp_path)


def test_planned_paths_are_contained_and_parent_traversal_is_refused(monkeypatch) -> None:
    from townlight_core.scaffold import project as project_module

    plan = plan_module_project(make_spec())
    poisoned = type(plan)(
        spec=plan.spec,
        project_root_name=plan.project_root_name,
        files=plan.files
        + (project_module.PlannedFile("../escape.txt", "x", ),),
    )
    with pytest.raises(PathContainmentError):
        project_module._assert_contained(poisoned)

    absolute = type(plan)(
        spec=plan.spec,
        project_root_name=plan.project_root_name,
        files=plan.files + (project_module.PlannedFile("/etc/passwd", "x"),),
    )
    with pytest.raises(PathContainmentError):
        project_module._assert_contained(absolute)


def test_symlinked_target_parent_cannot_redirect_writes(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - Windows without privilege
        pytest.skip("symlink creation not permitted on this host")

    # A project created through the link still lands inside the resolved parent.
    result = generate_module_project(make_spec(), link)
    assert result.project_root.resolve().parent == real.resolve()


def test_cli_reports_refusal_and_creates_project(tmp_path: Path) -> None:
    good = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "townlight_core.scaffold",
            "generate",
            "civicnotes",
            "--name",
            "CivicNotes (synthetic)",
            "--description",
            "Synthetic module used to prove the CLI contract.",
            "--staff-role",
            "librarian",
            "--route-path",
            "/notes",
            "--target",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(CORE_ROOT),
        check=False,
    )
    assert good.returncode == 0, good.stderr
    assert (tmp_path / "civicnotes/src/civicnotes/app.py").is_file()

    bad = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "townlight_core.scaffold",
            "generate",
            "../escape",
            "--name",
            "Escape",
            "--description",
            "Synthetic refusal probe.",
            "--target",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(CORE_ROOT),
        check=False,
    )
    assert bad.returncode == 2
    assert "refused" in bad.stderr.lower()
    assert not (tmp_path / "escape").exists()


PLAN_4_1_TITLES = [
    "Module library: tables, migrations, rules.",
    "Runtime file in townlight_runtime (*_staff.py or bridge).",
    "Rust client and typed commands.",
    "Screens: staff, and resident where the row needs one.",
    "Roles and department scope.",
    "Workstation route in the one shared allow-list.",
    "Audit write on every state change.",
    "Backup inventory entry, and a restore check.",
    "Manual page.",
    "Installed case in the shared harness, with an answer key.",
]


def test_plan_lists_exactly_the_ten_slice_lines_numbered_1_to_10() -> None:
    plan = plan_module_project(make_spec())

    assert len(plan.slice_lines) == len(SLICE_LINES) == 10
    assert [line.number for line in plan.slice_lines] == list(range(1, 11))
    assert [line.title for line in plan.slice_lines] == PLAN_4_1_TITLES
    # Lines 1 and 9 are the generated skeleton and the manual page; the rest
    # are edits to shared townlight files.
    assert [line.kind for line in plan.slice_lines] == (
        ["generated"] + ["shared-edit"] * 7 + ["generated", "shared-edit"]
    )
    assert all(line.paths for line in plan.slice_lines)
    assert any("civicnotes_staff.py" in path for path in plan.slice_lines[1].paths)


def test_default_staff_role_is_registered_and_unknown_roles_are_refused() -> None:
    default_spec = ModuleSpec(
        module_id="civicnotes",
        name="CivicNotes (synthetic)",
        description="Synthetic module used to prove the generator contract.",
    )
    assert default_spec.staff_roles == ("city-staff",)
    assert set(default_spec.staff_roles) <= set(role_ids())

    with pytest.raises(ValidationError, match="valid role ids"):
        make_spec(staff_roles=("staff",))
    with pytest.raises(ValidationError, match="valid role ids"):
        make_spec(staff_roles=("librarian", "not-a-real-role"))

    # The plan repeats the check and raises the scaffold error directly, naming
    # the valid ids, so nothing can be written from an unchecked spec.
    with pytest.raises(InvalidModuleSpecError, match="city-staff"):
        assert_known_staff_roles(("not-a-real-role",))


def test_slice_checklist_and_answer_key_placeholder_are_planned_and_written(
    tmp_path: Path,
) -> None:
    plan = plan_module_project(make_spec())
    planned = set(plan.relative_paths)
    assert "slice/SLICE.md" in planned
    assert "slice/answer-key/PLACEHOLDER.md" in planned

    result = generate_module_project(make_spec(), tmp_path)
    slice_md = (result.project_root / "slice/SLICE.md").read_text(encoding="utf-8")
    placeholder = (result.project_root / "slice/answer-key/PLACEHOLDER.md").read_text(
        encoding="utf-8"
    )

    for number, title in enumerate(PLAN_4_1_TITLES, start=1):
        assert f"## {number}. {title}" in slice_md
    assert "townlight_runtime/workstation_routes.py" in slice_md
    assert "department_audit.py" in slice_md
    assert "not part of the generated project" in placeholder
    assert "no key content" in placeholder


SNIPPET_PATH_PREFIX = "slice/townlight/"
TOKEN_PATTERN = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")


def _snippet_files(plan) -> dict[str, str]:
    return {
        item.relative_path: item.content
        for item in plan.files
        if item.relative_path.startswith(SNIPPET_PATH_PREFIX)
    }


def test_slice_snippets_are_planned_written_and_named_in_slice_md(tmp_path: Path) -> None:
    plan = plan_module_project(make_spec())
    snippets = _snippet_files(plan)
    expected = {
        "slice/townlight/runtime/civicnotes_staff.py",
        "slice/townlight/rust/civicnotes_client.rs",
        "slice/townlight/desktop/civicnotes/view.ts",
        "slice/townlight/workstation_routes_rows.py",
        "slice/townlight/store-inventory-row.md",
        "slice/townlight/installed/civicnotes-case.mjs",
    }
    assert set(snippets) == expected
    # Line 5 stays checklist only; line 7 is covered by the line 2 snippet.
    line_paths = {line.number: line.paths for line in plan.slice_lines}
    assert "slice/townlight/installed/civicnotes-case.mjs" in line_paths[10]
    assert "slice/townlight/runtime/civicnotes_staff.py" in line_paths[2]
    # Line 7's audit call is inside the line 2 runtime snippet; line 5 stays
    # checklist only because its role ids live in Core `roles.py`.
    assert not any("slice/townlight/" in path for path in line_paths[7])
    assert not any("slice/townlight/" in path for path in line_paths[5])

    result = generate_module_project(make_spec(), tmp_path)
    slice_md = (result.project_root / "slice/SLICE.md").read_text(encoding="utf-8")
    for relative_path in expected:
        written = result.project_root / relative_path
        assert written.is_file(), relative_path
        assert written.read_text(encoding="utf-8") == snippets[relative_path]
        assert f"`{relative_path}`" in slice_md, relative_path
    assert slice_md.count("Copy-ready snippet") == len(expected)


def test_slice_snippets_leave_no_unrendered_token_or_doubled_brace() -> None:
    snippets = _snippet_files(plan_module_project(make_spec()))
    for relative_path, content in snippets.items():
        assert TOKEN_PATTERN.search(content) is None, relative_path
        assert "{{" not in content, relative_path
        assert "}}" not in content, relative_path


def test_runtime_snippet_keeps_the_staff_actor_gate() -> None:
    runtime = _snippet_files(plan_module_project(make_spec()))[
        "slice/townlight/runtime/civicnotes_staff.py"
    ]
    assert "mapped_native_actor" in runtime
    assert "staff_role(" in runtime
    route_blocks = [
        block.split("\n@router.")[0]
        for block in runtime.split("\n@router.")[1:]
    ]
    assert len(route_blocks) == 2
    for block in route_blocks:
        assert "Depends(current_actor)" in block


def test_snippets_never_embed_the_free_text_name_but_still_compile(tmp_path: Path) -> None:
    hostile = make_spec(
        name='Zebra "quoted" `tick` sample',
        description="Synthetic module used to prove free text stays out of code.",
    )
    plan = plan_module_project(hostile)
    snippets = _snippet_files(plan)
    assert snippets
    for relative_path, content in snippets.items():
        for fragment in ("Zebra", "quoted", "tick"):
            assert fragment not in content, relative_path

    result = generate_module_project(hostile, tmp_path)
    # R3 covers the snippets, not every template: the pre-existing app template
    # still interpolates `name`, so only snippet `.py` files are compiled here.
    for relative_path in snippets:
        if relative_path.endswith(".py"):
            py_compile.compile(
                str(result.project_root / relative_path), doraise=True
            )


def test_line_six_rows_share_the_runtime_router_prefix() -> None:
    snippets = _snippet_files(plan_module_project(make_spec()))
    runtime = snippets["slice/townlight/runtime/civicnotes_staff.py"]
    prefix_match = re.search(r'APIRouter\(prefix="([^"]+)"', runtime)
    assert prefix_match is not None
    prefix = prefix_match.group(1)
    assert prefix == "/desktop/v1/civicnotes"

    rows = snippets["slice/townlight/workstation_routes_rows.py"]
    patterns = re.findall(r'\("(?:GET|POST)", r"([^"]+)"', rows)
    assert len(patterns) == 2
    assert all(pattern.startswith(prefix) for pattern in patterns)


def test_snippet_role_ids_are_all_registered() -> None:
    snippets = _snippet_files(plan_module_project(make_spec()))
    role_literal = re.compile(r'(?i)\broles?\s*[:=]\s*[\[(]?"([a-z][a-z0-9-]+)"')
    for relative_path, content in snippets.items():
        for match in role_literal.finditer(content):
            assert match.group(1) in role_ids(), (relative_path, match.group(1))


def test_slice_snippets_carry_no_token_or_secret() -> None:
    snippets = _snippet_files(plan_module_project(make_spec()))
    for relative_path, content in snippets.items():
        assert "password" not in content.lower(), relative_path
        assert "api_key" not in content.lower(), relative_path
        assert (
            re.search(
                r"(?i)\b(secret|token)\s*[:=]\s*['\"][A-Za-z0-9_\-]{8,}['\"]", content
            )
            is None
        ), relative_path


def test_installed_case_skeleton_has_no_answer_key_content() -> None:
    case = _snippet_files(plan_module_project(make_spec()))[
        "slice/townlight/installed/civicnotes-case.mjs"
    ]
    assert "slice/answer-key/PLACEHOLDER.md" in case
    assert "steps = []" in case
    assert "E2E-C" not in case
    assert "SHA256SUMS" not in case


def test_every_generated_python_file_compiles(tmp_path: Path) -> None:
    result = generate_module_project(make_spec(), tmp_path)
    sources = sorted(result.project_root.rglob("*.py"))

    assert sources
    for source in sources:
        py_compile.compile(str(source), doraise=True)


def test_plan_and_dry_run_json_carry_the_ten_slice_lines(tmp_path: Path) -> None:
    plan_run = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "townlight_core.scaffold",
            "plan",
            "civicnotes",
            "--name",
            "CivicNotes (synthetic)",
            "--description",
            "Synthetic module used to prove the CLI contract.",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(CORE_ROOT),
        check=False,
    )
    assert plan_run.returncode == 0, plan_run.stderr
    assert len(json.loads(plan_run.stdout)["slice_lines"]) == 10

    dry_run = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "townlight_core.scaffold",
            "generate",
            "civicnotes",
            "--name",
            "CivicNotes (synthetic)",
            "--description",
            "Synthetic module used to prove the CLI contract.",
            "--dry-run",
            "--target",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(CORE_ROOT),
        check=False,
    )
    assert dry_run.returncode == 0, dry_run.stderr
    payload = json.loads(dry_run.stdout)
    assert [line["number"] for line in payload["slice_lines"]] == list(range(1, 11))
    assert not (tmp_path / "civicnotes").exists()
