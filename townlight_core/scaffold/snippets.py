# SPDX-License-Identifier: Apache-2.0
"""Copy-ready text snippets for the shared-edit slice lines.

The generator may write only inside the new project. The lines that edit shared
``townlight`` code can therefore not be written by the scaffold, but it can hand
a person the exact text to paste. Every snippet is rendered from the
:class:`ModuleSpec` and written under ``slice/townlight/``.

Only ``module_id`` and identifiers derived from ``package_name`` enter code. The
free-text ``name`` and ``description`` never do, so a name with quotes or
backticks cannot break a snippet.

Rendering uses :class:`string.Template` (``$token``), never ``str.format``: the
Rust, TypeScript, ``.mjs`` and JSON snippets are full of ``{`` and ``}``.
"""

from __future__ import annotations

from string import Template

from townlight_core.scaffold.spec import ModuleSpec

#: Snippet path per slice line. Lines without an entry stay checklist only: line
#: 5's role ids live in Core ``roles.py``, and line 7 is covered by the line 2
#: runtime stub, which audits its write route.
SNIPPET_PATHS: dict[int, str] = {
    2: "slice/townlight/runtime/{package_name}_staff.py",
    3: "slice/townlight/rust/{package_name}_client.rs",
    4: "slice/townlight/desktop/{module_id}/view.ts",
    6: "slice/townlight/workstation_routes_rows.py",
    8: "slice/townlight/store-inventory-row.md",
    10: "slice/townlight/installed/{module_id}-case.mjs",
}


def pascal_case(package_name: str) -> str:
    """Return a PascalCase identifier derived from ``package_name``."""

    return "".join(part[:1].upper() + part[1:] for part in package_name.split("_"))


def snippet_paths_for_line(spec: ModuleSpec, number: int) -> tuple[str, ...]:
    """Return the snippet paths planned for slice line ``number``."""

    template = SNIPPET_PATHS.get(number)
    if template is None:
        return ()
    return (template.format(package_name=spec.package_name, module_id=spec.module_id),)


def _tokens(spec: ModuleSpec) -> dict[str, str]:
    return {
        "module_id": spec.module_id,
        "package_name": spec.package_name,
        "package_upper": spec.package_name.upper(),
        "pascal": pascal_case(spec.package_name),
    }


_RUNTIME_STAFF = Template(
    '''# SPDX-License-Identifier: Apache-2.0
"""Copy-ready runtime stub for the $module_id department.

Paste as
``desktop/runtime/python-services/townlight_runtime/${package_name}_staff.py``,
then mount ``router`` in ``services.py`` following ``library_staff.py``. The
router uses the same actor gate and role policy as ``library_staff.py``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from townlight_records.auth.native_identity import mapped_native_actor
from townlight_records.database import get_async_session
from townlight_records.models.user import User

from .department_audit import record_department_action
from .staff_role_policy import staff_role

router = APIRouter(prefix="/desktop/v1/$module_id", tags=["$module_id"])

ProofHeader = Annotated[str | None, Header(alias="X-Townlight-Session")]
Db = Annotated[AsyncSession, Depends(get_async_session)]

_AUDIT_MODULE = "$module_id"


async def current_actor(request: Request, session: Db, proof: ProofHeader = None) -> User:
    return await mapped_native_actor(request, session, proof, "$module_id")


Actor = Annotated[User, Depends(current_actor)]


def _role(request: Request) -> str:
    role = staff_role("$module_id", getattr(request.state, "native_role", None))
    if role is None:
        raise HTTPException(status_code=403, detail="$module_id staff role required")
    return role


@router.get("")
async def list_items(
    request: Request,
    actor: Annotated[User, Depends(current_actor)],
) -> Any:
    _role(request)
    return {"items": []}


@router.post("")
async def create_item(
    payload: dict[str, Any],
    request: Request,
    actor: Annotated[User, Depends(current_actor)],
    session: Db,
) -> Any:
    _role(request)
    # Replace this placeholder with the department's real create call.
    record: dict[str, Any] = {"id": None}
    await record_department_action(
        session,
        actor,
        _AUDIT_MODULE,
        "save-$module_id-item",
        record.get("id"),
        {},
    )
    return record
'''
)

_RUST_CLIENT = Template(
    '''// SPDX-License-Identifier: Apache-2.0
//! Copy-ready native client for the $module_id department.
//!
//! Paste the base constant, enum and planner into
//! `desktop/src-tauri/src/department_workpapers_client.rs`, then add a
//! `${package_name}_request` command in `main.rs` following `library_request`.

use reqwest::Method;
use serde::Deserialize;
use serde_json::Value;

const ${package_upper}_BASE: &str = "/desktop/v1/$module_id";

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "kebab-case", deny_unknown_fields)]
pub enum ${pascal}Request {
    List {},
    Create { payload: Value },
}

pub fn plan_$package_name(request: ${pascal}Request) -> (Method, String, Option<Value>) {
    match request {
        ${pascal}Request::List {} => (Method::GET, format!("{}", ${package_upper}_BASE), None),
        ${pascal}Request::Create { payload } => {
            (Method::POST, format!("{}", ${package_upper}_BASE), Some(payload))
        }
    }
}
'''
)

_TS_VIEW = Template(
    '''// SPDX-License-Identifier: Apache-2.0
// Copy-ready staff view for the $module_id department.
//
// Paste as `desktop/src/$module_id/view.ts` and wire it in
// `desktop/src/main.js` following `createLibraryView`. It calls the native
// command `${package_name}_request`.

export function create${pascal}View(invoke: any, options: any = {}) {
  let root: HTMLElement | null = null;

  const invokeRequest = async (request: any) => {
    const result = await invoke('${package_name}_request', { request });
    return result && result.result !== undefined ? result.result : result;
  };

  const mount = (host: HTMLElement) => {
    root = host;
    root.innerHTML =
      '<div data-$module_id-status></div><ul data-$module_id-items></ul>';
  };

  const load = async () => {
    const items = await invokeRequest({ operation: 'list' });
    const list = root?.querySelector('[data-$module_id-items]');
    if (list) list.textContent = JSON.stringify(items);
  };

  const create = async (payload: any) => {
    await invokeRequest({ operation: 'create', payload });
    await load();
  };

  return { mount, load, create, isAdmin: () => options?.isAdmin === true };
}
'''
)

_WORKSTATION_ROWS = Template(
    '''# SPDX-License-Identifier: Apache-2.0
"""Copy-ready rows for ``DEPARTMENT_ROUTES``.

Paste the constant and tuple into
``desktop/runtime/python-services/townlight_runtime/workstation_routes.py``.
That module already has the imports this text needs:

    from townlight_runtime.workstation_routes import Access, QueryPolicy

Use the same module id the runtime router uses, so the proxy and the router
agree on one prefix.
"""

${package_upper} = "$module_id"

DEPARTMENT_ROUTES = (
    ("GET", r"/desktop/v1/$module_id", ${package_upper}, Access.READ, QueryPolicy.NONE),
    ("POST", r"/desktop/v1/$module_id", ${package_upper}, Access.WRITE, QueryPolicy.NONE),
)
'''
)

_STORE_ROW = Template(
    '''<!-- SPDX-License-Identifier: CC-BY-4.0 -->
# Store inventory row and backup hook

Add one row to `docs/architecture/store-inventory.md` in the townlight repo and
extend `desktop/runtime/python-services/tests/test_store_inventory.py`. Replace
the placeholders with the real store before merging; this file invents no path.

| store | kind | owner module | path (as the code builds it) | in the backup | encrypted | plan status |
|---|---|---|---|---|---|---|
| `$module_id` store | PostgreSQL schema | $module_id | `<store path: fill in>` | yes, cold copy | no | stays |

Add this entry to the generated module's `src/$package_name/manifest.json`
`backup_hooks` list (a `ModuleBackupHook` needs `id`, `label`, `includes` and
`restore_supported`):

```json
[
  {
    "id": "$module_id",
    "label": "${pascal}",
    "includes": ["<store path: fill in>"],
    "restore_supported": true
  }
]
```
'''
)

_INSTALLED_CASE = Template(
    '''// SPDX-License-Identifier: Apache-2.0
// Copy-ready installed case skeleton for the $module_id department.
//
// Paste under `desktop/tests/installed/` following
// `ule-publication-scenarios.mjs`. Caller owns fixtures, identity provisioning,
// process lifetime, and restart/backup. The answer key is written separately by
// the key writer; it is not in this file.

import assert from 'node:assert/strict';

/** Empty case skeleton: the key writer adds the steps. */
export async function installed${pascal}({ page, native, actors, switchActor }) {
  assert.equal(typeof switchActor, 'function');
  assert.ok(actors?.clerk?.email, 'explicit clerk actor required');

  // The answer key belongs at slice/answer-key/PLACEHOLDER.md in the generated
  // project and is not part of this skeleton.
  const steps = [];

  for (const step of steps) {
    await step({ page, native });
  }
}
'''
)


def render_snippets(spec: ModuleSpec) -> dict[str, str]:
    """Return every copy-ready snippet for ``spec`` keyed by relative path."""

    tokens = _tokens(spec)
    rendered = {
        2: _RUNTIME_STAFF.substitute(tokens),
        3: _RUST_CLIENT.substitute(tokens),
        4: _TS_VIEW.substitute(tokens),
        6: _WORKSTATION_ROWS.substitute(tokens),
        8: _STORE_ROW.substitute(tokens),
        10: _INSTALLED_CASE.substitute(tokens),
    }
    return {
        snippet_paths_for_line(spec, number)[0]: content
        for number, content in rendered.items()
    }


__all__ = [
    "SNIPPET_PATHS",
    "pascal_case",
    "render_snippets",
    "snippet_paths_for_line",
]
