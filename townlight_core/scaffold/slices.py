# SPDX-License-Identifier: Apache-2.0
"""The ten slice lines every new Townlight department is built from.

Plan section 4.1 names ten lines a full slice has. The generator can create
only line 1 (the module library), line 9 (the manual page) and a placeholder for
line 10 (the installed case). The other lines are edits to shared ``townlight``
code, so this module records them as a fixed, ordered checklist instead of
pretending the scaffold can write them.

Everything here is text rendered from a :class:`ModuleSpec`; planning touches
nothing on disk, exactly like the rest of the scaffold.
"""

from __future__ import annotations

from dataclasses import dataclass

from townlight_core.scaffold.snippets import snippet_paths_for_line
from townlight_core.scaffold.spec import ModuleSpec

SLICE_LINE_KIND_GENERATED = "generated"
SLICE_LINE_KIND_SHARED_EDIT = "shared-edit"


@dataclass(frozen=True)
class SliceLine:
    """One of the ten slice lines, with the exact files it touches."""

    number: int
    title: str
    kind: str
    paths: tuple[str, ...]
    note: str


#: The plan's section 4.1 titles, in order, with the paths a slice edits and the
#: guidance from the checked map of the ten lines. ``{package_name}``,
#: ``{module_id}`` and ``{baseline_revision}`` are filled per spec.
SLICE_LINES: tuple[SliceLine, ...] = (
    SliceLine(
        number=1,
        title="Module library: tables, migrations, rules.",
        kind=SLICE_LINE_KIND_GENERATED,
        paths=(
            "src/{package_name}/",
            "migrations/versions/{baseline_revision}.py",
            "migrations/env.py",
            "src/{package_name}/manifest.json",
        ),
        note=(
            "Already generated in this project: the package, the manifest and one "
            "additive baseline revision. Replace the placeholder `work_items` table "
            "with the department's real tables and write its business rules in the "
            "module. Core's shared tables are imported, never copied."
        ),
    ),
    SliceLine(
        number=2,
        title="Runtime file in townlight_runtime (*_staff.py or bridge).",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/runtime/python-services/townlight_runtime/{package_name}_staff.py",
            "desktop/runtime/python-services/townlight_runtime/services.py",
            "desktop/runtime/python-services/townlight_runtime/department_workpapers.py",
            "desktop/runtime/python-services/townlight_runtime/department_pg_switch.py",
        ),
        note=(
            "Add `townlight_runtime/{package_name}_staff.py` following "
            "`library_staff.py`; mount its router in `services.py`; initialise the "
            "store in `department_workpapers.py` and select the backend in "
            "`department_pg_switch.py`. Core cannot write into `townlight_runtime`."
        ),
    ),
    SliceLine(
        number=3,
        title="Rust client and typed commands.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/src-tauri/src/department_workpapers_client.rs",
            "desktop/src-tauri/src/main.rs",
            "desktop/src-tauri/src/shared_staff.rs",
        ),
        note=(
            "Add the typed request enum and the client commands in "
            "`department_workpapers_client.rs`, then register them in `main.rs` and "
            "the shared-staff dispatch in `shared_staff.rs`."
        ),
    ),
    SliceLine(
        number=4,
        title="Screens: staff, and resident where the row needs one.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/src/{module_id}/view.ts",
            "desktop/src/main.js",
        ),
        note=(
            "Add `desktop/src/{module_id}/view.ts` following `desktop/src/library/view.ts` "
            "and wire it in `desktop/src/main.js`. Add a resident screen only if this "
            "department needs one; Library publishes through Communications instead."
        ),
    ),
    SliceLine(
        number=5,
        title="Roles and department scope.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "townlight_core/auth/roles.py",
            "scripts/generate-staff-roles.py",
            "townlight_core/auth/department_scope.py",
        ),
        note=(
            "Add this module id to the right roles in Core `townlight_core/auth/roles.py`, "
            "then run `scripts/generate-staff-roles.py` so both `staff-roles.json` copies "
            "match. Department scope lives in `townlight_core/auth/department_scope.py` "
            "(`resolve_department_authority`, `record_department_grant`); Library does "
            "not use department scope yet."
        ),
    ),
    SliceLine(
        number=6,
        title="Workstation route in the one shared allow-list.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/runtime/python-services/townlight_runtime/workstation_routes.py",
            "desktop/runtime/python-services/tests/test_workstation_routes.py",
        ),
        note=(
            "Add rows to `DEPARTMENT_ROUTES` in `townlight_runtime/workstation_routes.py` "
            "and extend `tests/test_workstation_routes*.py`. There is one allow-list; do "
            "not start a second one."
        ),
    ),
    SliceLine(
        number=7,
        title="Audit write on every state change.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/runtime/python-services/townlight_runtime/department_audit.py",
            "desktop/runtime/python-services/townlight_runtime/{package_name}_staff.py",
        ),
        note=(
            "Call `record_department_action` from `townlight_runtime/department_audit.py` "
            "on every write route, as `library_staff.py` does. Core's `record_event` only "
            "builds a sealed event in memory; the runtime wrapper is the real audit."
        ),
    ),
    SliceLine(
        number=8,
        title="Backup inventory entry, and a restore check.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "docs/architecture/store-inventory.md",
            "desktop/runtime/python-services/tests/test_store_inventory.py",
            "src/{package_name}/manifest.json",
        ),
        note=(
            "Add a row to `docs/architecture/store-inventory.md` checked by "
            "`tests/test_store_inventory.py`; the restore check is the whole-profile "
            "backup. Add a `backup_hooks` manifest entry when the store is known; "
            "`ModuleBackupHook` needs `id`, `label`, `includes` and `restore_supported`."
        ),
    ),
    SliceLine(
        number=9,
        title="Manual page.",
        kind=SLICE_LINE_KIND_GENERATED,
        paths=(
            "docs/module.md",
            "README.md",
        ),
        note=(
            "Already generated in this project: `docs/module.md` and `README.md`. Extend "
            "them with the department's operator steps."
        ),
    ),
    SliceLine(
        number=10,
        title="Installed case in the shared harness, with an answer key.",
        kind=SLICE_LINE_KIND_SHARED_EDIT,
        paths=(
            "desktop/tests/installed/",
        ),
        note=(
            "Add a case under `desktop/tests/installed/` following "
            "`ule-publication-scenarios.mjs`. The answer key is written separately by "
            "the key writer; `slice/answer-key/PLACEHOLDER.md` marks where it belongs."
        ),
    ),
)


def slice_lines_for(spec: ModuleSpec) -> tuple[SliceLine, ...]:
    """Render the ten slice lines for ``spec`` without touching the filesystem."""

    values = {
        "package_name": spec.package_name,
        "module_id": spec.module_id,
        "baseline_revision": spec.baseline_revision,
    }
    return tuple(
        SliceLine(
            number=line.number,
            title=line.title,
            kind=line.kind,
            paths=tuple(path.format(**values) for path in line.paths)
            + snippet_paths_for_line(spec, line.number),
            note=line.note.format(**values),
        )
        for line in SLICE_LINES
    )


_SLICE_MD_HEADER = """<!-- SPDX-License-Identifier: CC-BY-4.0 -->
# {name}: the ten slice lines

A full Townlight department slice has ten lines (plan section 4.1). This project
already covers the lines marked `generated`; the `shared-edit` lines are changes
in the shared `townlight` repository, not in this generated project.

| # | Line | Kind |
| --- | --- | --- |
"""

_ANSWER_KEY_PLACEHOLDER = """<!-- SPDX-License-Identifier: CC-BY-4.0 -->
# Answer key placeholder

Slice line 10 needs an installed case and an answer key. The key is written
separately by the key writer and is not part of the generated project. This file
marks the location and contains no key content.
"""


def render_slice_md(spec: ModuleSpec) -> str:
    """Return the text of ``slice/SLICE.md`` for ``spec``."""

    lines = [_SLICE_MD_HEADER.format(name=spec.name)]
    lines.extend(
        f"| {line.number} | {line.title} | `{line.kind}` |\n" for line in slice_lines_for(spec)
    )
    for line in slice_lines_for(spec):
        lines.append(f"\n## {line.number}. {line.title}\n\n")
        lines.append(f"**Kind:** `{line.kind}`\n\n")
        lines.append("**Files:** " + ", ".join(f"`{path}`" for path in line.paths) + "\n\n")
        snippets = snippet_paths_for_line(spec, line.number)
        if snippets:
            lines.append(
                "**Copy-ready snippet (paste into `townlight`):** "
                + ", ".join(f"`{path}`" for path in snippets)
                + "\n\n"
            )
        lines.append(line.note + "\n")
    return "".join(lines)


def answer_key_placeholder() -> str:
    """Return the text of ``slice/answer-key/PLACEHOLDER.md``."""

    return _ANSWER_KEY_PLACEHOLDER
