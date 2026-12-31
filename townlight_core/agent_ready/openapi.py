"""Strict public-only OpenAPI filtering with recursive $ref pruning."""

from __future__ import annotations

import copy
import functools
import ntpath
import posixpath
import re
import urllib.parse
from collections.abc import Sequence
from typing import Any

from fastapi import FastAPI

DEFAULT_OPENAPI_EXACT = ("/health", "/healthz", "/robots.txt", "/llms.txt")
DEFAULT_PUBLIC_PREFIXES = ("/api/v1/public/", "/api/public/")
DEFAULT_PRIVATE_PREFIXES = (
    "/api/staff",
    "/api/admin",
    "/api/installer",
    "/api/v1/agent",
    "/api/v1/staff",
    "/api/v1/admin",
)

_TEMPLATE_PART_RE = re.compile(r"\{([^{}]+)\}")
_PATH_CONVERTER_RE = re.compile(r"\{([^{}:]+):[^{}]+\}")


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
    # Collapse leading double slashes preserved by POSIX normpath so "//api/..."
    # cannot bypass prefix matching.
    cleaned = "/" + cleaned.lstrip("/")
    return cleaned


def _normalize_route_pattern(raw: str) -> str:
    s = raw.replace("\\", "/").strip()
    if not s.startswith("/"):
        s = "/" + s
    while "//" in s:
        s = s.replace("//", "/")
    return s


def _normalize_path_preserve_segments(raw: str) -> str:
    """Decode percent-escapes and normalize slashes without collapsing ``..`` or ``;``.

    Some ASGI servers and static-file mounts normalize ``..`` or strip ``;``
    differently; keeping this form lets the policy matcher catch encoded or
    semicolon-smuggled paths that still begin with a public prefix.
    """
    decoded = raw.replace("\\", "/")
    for _ in range(32):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    decoded = decoded.replace("\\", "/")
    while "//" in decoded:
        decoded = decoded.replace("//", "/")
    if not decoded.startswith("/"):
        decoded = "/" + decoded
    return decoded


def _strip_root_prefix(candidate: str, root_path: str | None) -> str:
    raw = "/" + candidate.rstrip("\r\n").lstrip("/")
    if not root_path:
        return raw
    rp = _normalize_route_pattern(root_path).rstrip("/")
    if not rp:
        return raw
    if raw == rp:
        return "/"
    if raw.startswith(rp + "/"):
        return "/" + raw[len(rp) :].lstrip("/")
    return raw


def strip_root_prefix(path: str, root_path: str | None) -> str:
    """Strip an ASGI ``root_path`` prefix literally without decoding or collapsing segments."""
    return _strip_root_prefix(path, root_path)


def _strip_path_converters(pattern: str) -> str:
    """Normalize FastAPI ``{name:path}`` templates to OpenAPI's ``{name}`` form."""
    return _PATH_CONVERTER_RE.sub(r"{\1}", pattern)


def _windows_style_candidate(candidate: str) -> str:
    """Lowercase, strip ADS suffixes and trailing dots/spaces per segment (Windows normalization)."""
    joined = "/".join(seg.split(":", 1)[0].lower().rstrip(" .") for seg in candidate.split("/"))
    if not joined.startswith("/"):
        joined = "/" + joined
    return _normalize_route_pattern(posixpath.normpath(joined))


def _leaves_static_root(path: str) -> bool:
    """Return True when a path escapes a mounted static directory or uses a drive/short-name segment.

    Starlette resolves ``..`` segments relative to any mounted static directory
    (at ``/`` or another mount address such as ``/files``), so a path such as
    ``/files/../static/public/x`` can re-enter the static folder and serve a
    public file. Windows drive-colon spellings and Windows 8.3 short-name
    segments (for example ``PUBLIC~1`` or ``ADOPTE~1.TXT``) can also reach a
    public file without matching its long route name. Treating any escaping or
    drive/short-name path as fail-closed public ensures the OFF switch and rate
    limit still apply.
    """
    decoded = path
    for _ in range(32):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    segments = decoded.replace("\\", "/").split("/")
    if any(
        (seg.startswith("..") and not seg.rstrip(" ."))
        or re.match(r"[A-Za-z]:", seg)
        or re.fullmatch(
            r"[^.]{1,6}~[0-9]{1,6}(\.[^.]{1,3})?",
            seg.split(":", 1)[0].rstrip(" ."),
        )
        for seg in segments
    ):
        return True
    for candidate in (path, decoded):
        # ASGI paths are relative to the mounted static directory once the
        # leading slash is removed, so evaluate them as relative paths.
        rel = candidate.lstrip("/")
        parts = rel.split("/")
        posix_rel = posixpath.normpath(posixpath.join(*parts))
        if posix_rel == ".." or posix_rel.startswith("../"):
            return True
        drive, nt_rel = ntpath.splitdrive(ntpath.normpath(ntpath.join(*parts)))
        if nt_rel == ".." or nt_rel.startswith("..\\") or (drive and nt_rel.startswith("\\")):
            return True
    return False


def _public_path_candidates(path: str, root_path: str | None) -> list[str]:
    candidates: list[str] = []
    stripped = _strip_root_prefix(path, root_path)
    tail = path[len(path.rstrip("\r\n")) :]
    for raw in (path, stripped, stripped + tail):
        if raw not in candidates:
            candidates.append(raw)
    slash_path = path.replace("\\", "/")
    preserve_segments = _normalize_path_preserve_segments(path)
    bases = [
        slash_path,
        posixpath.normpath(path),
        posixpath.normpath(slash_path),
        preserve_segments,
        posixpath.normpath(preserve_segments),
        _normalize_path(path),
        ntpath.splitdrive(ntpath.normpath(ntpath.join(*path.split("/"))))[1],
    ]
    for base in bases:
        for cand in (base, _strip_root_prefix(base, root_path)):
            normalized = _normalize_route_pattern(cand)
            if normalized not in candidates:
                candidates.append(normalized)
            win = _windows_style_candidate(normalized)
            if win not in candidates:
                candidates.append(win)
    return candidates


@functools.lru_cache(maxsize=256)
def _compile_template_regex(template: str, allow_subpaths: bool) -> re.Pattern[str]:
    pat = _normalize_route_pattern(template)
    if allow_subpaths:
        pat = pat.rstrip("/")
    parts: list[str] = []
    last = 0
    for match in _TEMPLATE_PART_RE.finditer(pat):
        parts.append(re.escape(pat[last : match.start()]))
        param = match.group(1)
        parts.append(".*" if ":path" in param else "[^/]+")
        last = match.end()
    parts.append(re.escape(pat[last:]))
    body = "".join(parts)
    if allow_subpaths:
        return re.compile("^" + body + "(?:/.*)?$", re.DOTALL)
    return re.compile("^" + body + "$", re.DOTALL)


def _is_denied_path(norm: str, denied_prefixes: Sequence[str]) -> bool:
    for denied in denied_prefixes:
        d = _normalize_path(denied).rstrip("/")
        if not d:
            continue
        if norm == d or norm.startswith(d + "/"):
            return True
    return False


def _matches_allowed_path(
    norm: str,
    allowed_exact: Sequence[str],
    allowed_prefixes: Sequence[str],
) -> bool:
    win_norm = _windows_style_candidate(norm)
    for exact in allowed_exact:
        pat = _normalize_route_pattern(exact)
        if "{" in pat:
            if _compile_template_regex(pat, False).match(norm):
                return True
            if _compile_template_regex(pat.lower(), False).match(win_norm):
                return True
        else:
            trimmed = _normalize_path(pat).rstrip("/")
            if not trimmed:
                if norm == "/":
                    return True
            elif norm == trimmed or win_norm == _windows_style_candidate(trimmed):
                return True
    for pref in allowed_prefixes:
        pat = _normalize_route_pattern(pref)
        if "{" in pat:
            if _compile_template_regex(pat, True).match(norm):
                return True
            if _compile_template_regex(pat.lower(), True).match(win_norm):
                return True
        else:
            trimmed = _normalize_path(pat).rstrip("/")
            if not trimmed:
                return True
            win_trimmed = _windows_style_candidate(trimmed)
            if (
                norm == trimmed
                or norm.startswith(trimmed + "/")
                or win_norm == win_trimmed
                or win_norm.startswith(win_trimmed + "/")
            ):
                return True
    return False


def matches_public_path(
    path: str,
    *,
    allowed_exact: Sequence[str],
    allowed_prefixes: Sequence[str],
    denied_prefixes: Sequence[str],
    root_path: str | None = None,
) -> bool:
    """Public policy/rate-limit path matcher for the OFF switch and public routes.

    Public OpenAPI filtering uses ``_matches_openapi_path`` (literal route
    template matching) instead; this matcher is used by the public policy and
    rate-limit middleware. Non-slash exact entries match only that exact path
    (including ``{param}`` templates); slash-ending prefix entries match the
    base path and subpaths. ``root_path`` prefixes are stripped so mounted apps
    and path-prefixed deployments cannot bypass the public policy switch.
    Denied prefixes are checked per candidate (raw, POSIX-normalized, decoded,
    normalized, and Windows-normalized forms) rather than short-circuiting the
    whole path, so a private-looking prefix that normalizes to a public file
    (for example ``/api/staff/../../public/file.txt``) still enforces the public
    OFF switch and rate limit while genuinely private paths remain denied. Raw
    paths are matched literally (without stripping whitespace or rewriting
    backslashes) in addition to decoded/normalized candidates so odd characters
    inside ``{param}`` routes cannot skip policy checks. Windows-style spellings
    (case-insensitive segments, ADS suffixes, and trailing dots/spaces) are also
    checked fail-closed against lowercase route entries. Paths that escape a
    mounted static directory or contain ``..``, drive-colon, or Windows 8.3
    short-name segments are checked before the candidate loop and always return
    True (fail-closed public), even when the path also carries a denied prefix
    (for example ``/api/staff/a/../b`` or ``/api/staff/docs/C:/x``); this never
    exposes a private route and only keeps the OFF switch and rate limit in
    force.
    """
    if _leaves_static_root(_strip_root_prefix(path, root_path)):
        return True
    candidates = _public_path_candidates(path, root_path)
    for candidate in candidates:
        if _is_denied_path(candidate, denied_prefixes):
            continue
        if _matches_allowed_path(candidate, allowed_exact, allowed_prefixes):
            return True
    return False


def _matches_openapi_path(
    path: str,
    *,
    allowed_exact: Sequence[str],
    allowed_prefixes: Sequence[str],
    denied_prefixes: Sequence[str],
) -> bool:
    """Match OpenAPI route templates literally so ``/m/{id}`` never exposes ``/m/settings``."""
    norm = _normalize_route_pattern(path)
    if _is_denied_path(norm, denied_prefixes):
        return False
    for exact in allowed_exact:
        pat = _strip_path_converters(_normalize_route_pattern(exact))
        if "{" in pat:
            if norm == pat:
                return True
        else:
            trimmed = _normalize_path(pat).rstrip("/")
            if not trimmed:
                if norm == "/":
                    return True
            elif norm == trimmed:
                return True
    for pref in allowed_prefixes:
        pat = _strip_path_converters(_normalize_route_pattern(pref))
        if "{" in pat:
            base = pat.rstrip("/")
            if norm == base or norm.startswith(pat):
                return True
        else:
            trimmed = _normalize_path(pat).rstrip("/")
            if not trimmed:
                return True
            if norm == trimmed or norm.startswith(trimmed + "/"):
                return True
    return False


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
    allowed_exact: Sequence[str] = DEFAULT_OPENAPI_EXACT,
    allowed_prefixes: Sequence[str] = DEFAULT_PUBLIC_PREFIXES,
    denied_prefixes: Sequence[str] = DEFAULT_PRIVATE_PREFIXES,
) -> dict[str, Any]:
    """Return a deep-copied OpenAPI document containing ONLY public/health routes.

    Never mutates ``app.openapi_schema``. Strips ``security`` requirements,
    ``securitySchemes``, and any component schemas unreferenced by the public paths.
    """
    full = copy.deepcopy(app.openapi())
    filtered_paths: dict[str, Any] = {}
    for path, path_item in full.get("paths", {}).items():
        if not _matches_openapi_path(
            path,
            allowed_exact=allowed_exact,
            allowed_prefixes=allowed_prefixes,
            denied_prefixes=denied_prefixes,
        ):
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
