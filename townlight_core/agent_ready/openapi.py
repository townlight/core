"""Strict public-only OpenAPI filtering with recursive $ref pruning."""

from __future__ import annotations

import copy
import posixpath
import urllib.parse
from collections.abc import Sequence
from typing import Any

from fastapi import FastAPI

DEFAULT_PUBLIC_PREFIXES = ("/api/v1/public/", "/api/public/")
DEFAULT_PRIVATE_PREFIXES = (
    "/api/staff",
    "/api/admin",
    "/api/installer",
    "/api/v1/agent",
    "/api/v1/staff",
    "/api/v1/admin",
)


def _normalize_path(raw: str) -> str:
    decoded = raw.replace("\\", "/")
    for _ in range(32):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    decoded = decoded.replace("\\", "/")
    segments = [seg.split(";", 1)[0] for seg in decoded.split("/")]
    cleaned = posixpath.normpath("/".join(segments))
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned


def _is_allowed_public_path(
    path: str,
    allowed_exact: frozenset[str],
    allowed_prefixes: tuple[str, ...],
    denied_prefixes: tuple[str, ...],
) -> bool:
    import re

    norm = _normalize_path(path)
    if re.search(r"%[0-9a-fA-F]{2}", norm):
        return False
    for denied in denied_prefixes:
        d = denied.rstrip("/")
        if norm == d or (d + "/") in (norm + "/"):
            return False
    if norm in allowed_exact:
        return True
    return any(norm == pref.rstrip("/") or norm.startswith(pref) for pref in allowed_prefixes)


def _collect_refs(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            decoded = ref
            for _ in range(16):
                nxt = urllib.parse.unquote(decoded)
                if nxt == decoded:
                    break
                decoded = nxt
            parts = decoded.split("/")
            if len(parts) >= 4:
                out.add(f"{parts[2]}/{parts[3]}")
        for val in node.values():
            _collect_refs(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, out)


def build_public_openapi(
    app: FastAPI,
    *,
    title: str | None = None,
    version: str | None = None,
    allowed_exact: Sequence[str] = ("/health", "/healthz", "/robots.txt", "/llms.txt"),
    allowed_prefixes: Sequence[str] = DEFAULT_PUBLIC_PREFIXES,
    denied_prefixes: Sequence[str] = DEFAULT_PRIVATE_PREFIXES,
) -> dict[str, Any]:
    """Return a deep-copied OpenAPI document containing ONLY public/health routes.

    Never mutates ``app.openapi_schema``. Strips ``security`` requirements,
    ``securitySchemes``, and any component schemas unreferenced by the public paths.
    """
    full = copy.deepcopy(app.openapi())
    allowed_set = frozenset(_normalize_path(p) for p in allowed_exact)
    prefixes = tuple(
        p if p.endswith("/") else (p + "/") for p in allowed_prefixes if p.strip("/")
    )
    denied = tuple(denied_prefixes)

    filtered_paths: dict[str, Any] = {}
    for path, path_item in full.get("paths", {}).items():
        if not _is_allowed_public_path(path, allowed_set, prefixes, denied):
            continue
        if not isinstance(path_item, dict):
            continue
        kept_ops: dict[str, Any] = {}
        for method, operation in path_item.items():
            if method.lower() not in {"get", "head", "options"}:
                continue
            if not isinstance(operation, dict):
                continue
            op_copy = copy.deepcopy(operation)
            op_copy.pop("security", None)
            kept_ops[method] = op_copy
        if kept_ops:
            filtered_paths[path] = kept_ops

    needed: set[str] = set()
    queue: set[str] = set()
    _collect_refs(filtered_paths, queue)
    full_components = full.get("components", {})
    while queue:
        key = queue.pop()
        if key in needed or "/" not in key:
            continue
        section, name = key.split("/", 1)
        if section == "securitySchemes":
            continue
        comp = full_components.get(section, {}).get(name)
        if comp is None:
            continue
        needed.add(key)
        _collect_refs(comp, queue)

    filtered_components: dict[str, dict[str, Any]] = {}
    for key in sorted(needed):
        section, name = key.split("/", 1)
        filtered_components.setdefault(section, {})[name] = copy.deepcopy(
            full_components[section][name]
        )

    info = copy.deepcopy(full.get("info", {}))
    if title:
        info["title"] = title
    if version:
        info["version"] = version

    result: dict[str, Any] = {
        "openapi": full.get("openapi", "3.1.0"),
        "info": info,
        "paths": filtered_paths,
    }
    if filtered_components:
        result["components"] = filtered_components
    return result
