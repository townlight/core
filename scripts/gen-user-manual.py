"""Generate USER-MANUAL.docx and USER-MANUAL.pdf from USER-MANUAL.md.

Primary pipeline uses Pandoc (Markdown + raw HTML -> DOCX) and LibreOffice
(headless DOCX -> PDF) so hyperlinks, tables, bookmarks, raw HTML anchors, and
embedded figures are preserved as real document objects instead of raw markup.

Mermaid ``flowchart`` blocks are rendered to PNG/SVG diagrams with Pillow (and
saved under ``docs/diagrams/`` when they match ``agent-ready-architecture.mmd``)
before Pandoc runs, so the DOCX and PDF contain the rendered diagram rather than
raw Mermaid source text.

If Pandoc or LibreOffice is unavailable, a pure Python fallback using
``python-docx`` + ``reportlab`` preserves headings, links, tables, code blocks,
and images. Run ``python scripts/gen-user-manual.py --check`` to verify the
committed DOCX/PDF artifacts are structurally intact.
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "USER-MANUAL.md"
OUT_DOCX = ROOT / "USER-MANUAL.docx"
OUT_PDF = ROOT / "USER-MANUAL.pdf"
SOURCE_HASH_FILE = ROOT / "USER-MANUAL.source.sha256"
DIAGRAMS_DIR = ROOT / "docs" / "diagrams"

MERMAID_FENCE_RE = re.compile(r"```[ \t]*mermaid[ \t]*\r?\n(.*?)```", re.DOTALL)
FIGURE_RE = re.compile(
    r"<figure[^>]*>\s*<img\s+[^>]*src=\"([^\"]+)\"[^>]*?(?:alt=\"([^\"]*)\")?[^>]*?/?>\s*"
    r"(?:<figcaption[^>]*>(.*?)</figcaption>\s*)?</figure>",
    re.IGNORECASE | re.DOTALL,
)
CORE_ARCH_SVG_URL = "https://townlight.github.io/assets/core-architecture.svg"
CORE_ARCH_LOCAL = DIAGRAMS_DIR / "core-architecture.png"
AGENT_ARCH_MMD = DIAGRAMS_DIR / "agent-ready-architecture.mmd"
AGENT_ARCH_PNG = DIAGRAMS_DIR / "agent-ready-architecture.png"
AGENT_ARCH_SVG = DIAGRAMS_DIR / "agent-ready-architecture.svg"

IMAGE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
HTML_IMG_RE = re.compile(r'<img\s+[^>]*src="([^"]+)"[^>]*>', re.IGNORECASE)
HTML_A_RE = re.compile(
    r'<a\s+[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL
)
HTML_SPAN_RE = re.compile(r"<span\s+[^>]*>.*?</span>", re.IGNORECASE | re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

# --- Mermaid flowchart rendering -------------------------------------------

_NODE_DEF_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*(?:\["([^"]+)"\]|\[([^\]]+)\]|\(([^)]+)\))')
_EDGE_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?\s*"
    r"(?:(-\.\s*\"([^\"]*)\"\s*\.->)|(?:-->\|[^|]*\|)|(?:-->)|(?:-\.->))\s*"
    r"([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]*\])?"
)


@dataclass
class _FlowNode:
    node_id: str
    label: str
    rank: int = 0
    order: int = 0
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0


@dataclass
class _FlowEdge:
    src: str
    dst: str
    label: str = ""


def _parse_mermaid_flowchart(src: str) -> tuple[list[_FlowNode], list[_FlowEdge]]:
    nodes: dict[str, _FlowNode] = {}
    edges: list[_FlowEdge] = []

    def ensure(node_id: str, label: str | None = None) -> _FlowNode:
        if node_id not in nodes:
            nodes[node_id] = _FlowNode(node_id=node_id, label=label or node_id, order=len(nodes))
        elif label is not None:
            nodes[node_id].label = label
        return nodes[node_id]

    for raw_line in src.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("flowchart", "graph", "%%")):
            continue
        edge_match = _EDGE_LINE_RE.match(line)
        if edge_match:
            src_id = edge_match.group(1)
            dst_id = edge_match.group(4)
            label = edge_match.group(3) or ""
            # Register any inline node labels on this edge line first.
            for m in _NODE_DEF_RE.finditer(line):
                node_id = m.group(1)
                node_label = next((g for g in m.groups()[1:] if g is not None), node_id)
                ensure(node_id, node_label.strip())
            ensure(src_id)
            ensure(dst_id)
            edges.append(_FlowEdge(src=src_id, dst=dst_id, label=label))
            continue
        for m in _NODE_DEF_RE.finditer(line):
            node_id = m.group(1)
            label = next((g for g in m.groups()[1:] if g is not None), node_id)
            ensure(node_id, label.strip())
    return list(nodes.values()), edges


def _assign_ranks(nodes: list[_FlowNode], edges: list[_FlowEdge]) -> None:
    by_id = {n.node_id: n for n in nodes}
    incoming: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    outgoing: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    for e in edges:
        if e.src in by_id and e.dst in by_id:
            incoming[e.dst].append(e.src)
            outgoing[e.src].append(e.dst)

    # Longest-path layering with cycle guard.
    rank = {n.node_id: 0 for n in nodes}
    visited: set[str] = set()
    visiting: set[str] = set()

    def dfs(nid: str) -> int:
        if nid in visiting:
            return rank[nid]
        if nid in visited:
            return rank[nid]
        visiting.add(nid)
        best = 0
        for pred in incoming[nid]:
            best = max(best, dfs(pred) + 1)
        visiting.discard(nid)
        visited.add(nid)
        rank[nid] = min(best, max(1, len(nodes) - 1))
        return rank[nid]

    for n in nodes:
        dfs(n.node_id)
    for n in nodes:
        n.rank = rank[n.node_id]


def _wrap_label(text: str, max_chars: int = 26) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= max_chars:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _layout_flowchart(nodes: list[_FlowNode], edges: list[_FlowEdge]) -> tuple[float, float]:
    _assign_ranks(nodes, edges)
    by_rank: dict[int, list[_FlowNode]] = {}
    for n in nodes:
        by_rank.setdefault(n.rank, []).append(n)
    for group in by_rank.values():
        group.sort(key=lambda n: n.order)

    col_gap = 72.0
    row_gap = 44.0
    margin = 36.0
    box_w = 224.0
    char_w = 7.4
    line_h = 18.0
    for n in nodes:
        lines = _wrap_label(n.label)
        n.w = max(160.0, min(box_w, max(len(line) for line in lines) * char_w + 28.0))
        n.h = max(54.0, len(lines) * line_h + 22.0)

    max_rank = max(by_rank) if by_rank else 0
    col_widths: dict[int, float] = {}
    col_heights: dict[int, float] = {}
    for r, group in by_rank.items():
        col_widths[r] = max(n.w for n in group)
        col_heights[r] = sum(n.h for n in group) + row_gap * (len(group) - 1)

    total_w = margin * 2 + sum(col_widths.values()) + col_gap * max_rank
    total_h = margin * 2 + max(col_heights.values() or [0.0])

    x_cursor = margin
    for r in range(max_rank + 1):
        group = by_rank.get(r, [])
        cw = col_widths.get(r, box_w)
        ch = col_heights.get(r, 0.0)
        y_cursor = (total_h - ch) / 2.0
        for n in group:
            n.x = x_cursor + (cw - n.w) / 2.0
            n.y = y_cursor
            y_cursor += n.h + row_gap
        x_cursor += cw + col_gap
    return total_w, total_h


def _node_palette(node_id: str, label: str) -> tuple[str, str]:
    low = f"{node_id} {label}".lower()
    if "human" in low or "operator" in low or "controls" in low:
        return "#fff3d6", "#9a6700"
    if "agent" in low and "public" not in low:
        return "#e7f5ff", "#1d4ed8"
    if "store" in low or "quarantine" in low:
        return "#eef2f6", "#475569"
    if "gate" in low or "municipal" in low:
        return "#fdecec", "#b42318"
    return "#e8f7ee", "#166534"


def render_mermaid_flowchart(
    mermaid_src: str,
    dest_png: Path,
    dest_svg: Path | None = None,
) -> None:
    """Render a simple Mermaid ``flowchart LR`` source to PNG (and optional SVG)."""
    from PIL import Image, ImageDraw, ImageFont

    nodes, edges = _parse_mermaid_flowchart(mermaid_src)
    if not nodes:
        raise ValueError("Mermaid flowchart has no nodes to render.")
    total_w, total_h = _layout_flowchart(nodes, edges)
    scale = 2.0
    img = Image.new("RGB", (int(total_w * scale), int(total_h * scale)), "#ffffff")
    draw = ImageDraw.Draw(img)

    def font(size: int) -> ImageFont.ImageFont:
        for candidate in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
        return ImageFont.load_default()

    title_font = font(int(13 * scale))
    edge_font = font(int(11 * scale))
    by_id = {n.node_id: n for n in nodes}

    for e in edges:
        a = by_id[e.src]
        b = by_id[e.dst]
        if a.rank <= b.rank:
            x1 = (a.x + a.w) * scale
            y1 = (a.y + a.h / 2.0) * scale
            x2 = b.x * scale
            y2 = (b.y + b.h / 2.0) * scale
        else:
            x1 = a.x * scale
            y1 = (a.y + a.h / 2.0) * scale
            x2 = (b.x + b.w) * scale
            y2 = (b.y + b.h / 2.0) * scale
        draw.line([(x1, y1), (x2, y2)], fill="#475569", width=int(2 * scale))
        angle = math.atan2(y2 - y1, x2 - x1)
        head_len = 11 * scale
        p1 = (x2 - head_len * math.cos(angle - 0.42), y2 - head_len * math.sin(angle - 0.42))
        p2 = (x2 - head_len * math.cos(angle + 0.42), y2 - head_len * math.sin(angle + 0.42))
        draw.polygon([(x2, y2), p1, p2], fill="#475569")
        if e.label:
            mx = (x1 + x2) / 2.0
            my = (y1 + y2) / 2.0 - 10 * scale
            bbox = draw.textbbox((0, 0), e.label, font=edge_font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            draw.rectangle(
                [mx - tw / 2 - 5 * scale, my - th / 2 - 3 * scale, mx + tw / 2 + 5 * scale, my + th / 2 + 3 * scale],
                fill="#ffffff",
                outline="#cbd5e1",
                width=max(1, int(scale)),
            )
            draw.text((mx - tw / 2, my - th / 2), e.label, fill="#334155", font=edge_font)

    for n in nodes:
        fill, stroke = _node_palette(n.node_id, n.label)
        x0, y0 = n.x * scale, n.y * scale
        x1, y1 = (n.x + n.w) * scale, (n.y + n.h) * scale
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=int(12 * scale),
            fill=fill,
            outline=stroke,
            width=int(2 * scale),
        )
        lines = _wrap_label(n.label)
        line_h = 18.0 * scale
        total_text_h = len(lines) * line_h
        ty = (y0 + y1) / 2.0 - total_text_h / 2.0
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=title_font)
            tw = bbox[2] - bbox[0]
            draw.text(((x0 + x1) / 2.0 - tw / 2.0, ty), line, fill="#0f172a", font=title_font)
            ty += line_h

    dest_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(dest_png), format="PNG", dpi=(192, 192))

    if dest_svg is not None:
        svg_lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(total_w)}" height="{int(total_h)}" viewBox="0 0 {int(total_w)} {int(total_h)}">',
            '<defs><marker id="arrow" markerWidth="10" markerHeight="10" refX="9" refY="3" orient="auto"><path d="M0,0 L9,3 L0,6 Z" fill="#475569"/></marker></defs>',
            f'<rect width="{int(total_w)}" height="{int(total_h)}" fill="#ffffff"/>',
        ]
        for e in edges:
            a = by_id[e.src]
            b = by_id[e.dst]
            x1 = a.x + a.w if a.rank <= b.rank else a.x
            y1 = a.y + a.h / 2.0
            x2 = b.x if a.rank <= b.rank else b.x + b.w
            y2 = b.y + b.h / 2.0
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="#475569" stroke-width="2" marker-end="url(#arrow)"/>'
            )
            if e.label:
                mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 6
                svg_lines.append(
                    f'<text x="{mx:.1f}" y="{my:.1f}" text-anchor="middle" font-family="Segoe UI, Arial, sans-serif" font-size="11" fill="#334155">{_xml_escape(e.label)}</text>'
                )
        for n in nodes:
            fill, stroke = _node_palette(n.node_id, n.label)
            svg_lines.append(
                f'<rect x="{n.x:.1f}" y="{n.y:.1f}" width="{n.w:.1f}" height="{n.h:.1f}" rx="10" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            )
            lines = _wrap_label(n.label)
            start_y = n.y + n.h / 2.0 - (len(lines) - 1) * 8.0 + 4
            for idx, line in enumerate(lines):
                svg_lines.append(
                    f'<text x="{n.x + n.w / 2.0:.1f}" y="{start_y + idx * 16.0:.1f}" text-anchor="middle" font-family="Segoe UI, Arial, sans-serif" font-size="13" fill="#0f172a">{_xml_escape(line)}</text>'
                )
        svg_lines.append("</svg>")
        dest_svg.write_text("\n".join(svg_lines) + "\n", encoding="utf-8")


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# --- Markdown preprocessing for Pandoc -------------------------------------


def _resource_ref(path: Path) -> str:
    """Return a repo-relative POSIX path when inside ROOT, else absolute."""
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def preprocess_markdown(md: str, work_dir: Path) -> str:
    """Resolve remote figure URLs and render Mermaid blocks to local PNGs."""
    if CORE_ARCH_LOCAL.exists():
        md = md.replace(CORE_ARCH_SVG_URL, CORE_ARCH_LOCAL.as_posix())

    def replace_figure(match: re.Match[str]) -> str:
        src = match.group(1).strip()
        alt = (match.group(2) or "").strip()
        caption = re.sub(r"<[^>]+>", "", match.group(3) or "").strip()
        resolved = _resolve_image_path(src, work_dir)
        if resolved is None:
            return match.group(0)
        alt_text = alt or caption or "Architecture diagram"
        return f"![{alt_text}]({_resource_ref(resolved)})\n"

    md = FIGURE_RE.sub(replace_figure, md)

    def replace_mermaid(match: re.Match[str]) -> str:
        block = match.group(1).strip()
        normalized = block.replace("\r\n", "\n")
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        if AGENT_ARCH_MMD.exists() and AGENT_ARCH_MMD.read_text(encoding="utf-8").strip() == normalized:
            png_path = AGENT_ARCH_PNG
            render_mermaid_flowchart(normalized, png_path, AGENT_ARCH_SVG)
        else:
            png_path = work_dir / f"mermaid-{digest}.png"
            render_mermaid_flowchart(normalized, png_path)
        return f"![Agent-Ready architecture diagram]({_resource_ref(png_path)})\n"

    return MERMAID_FENCE_RE.sub(replace_mermaid, md)


# --- Pandoc + LibreOffice pipeline ------------------------------------------


def _find_pandoc() -> str | None:
    found = shutil.which("pandoc")
    if found:
        return found
    for candidate in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Pandoc" / "pandoc.exe",
        Path.home() / "scoop" / "shims" / "pandoc.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _find_soffice() -> str | None:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def gen_docx_pandoc(md: str, dest: Path, work_dir: Path) -> bool:
    pandoc = _find_pandoc()
    if not pandoc:
        return False
    preprocessed = preprocess_markdown(md, work_dir)
    tmp_md = work_dir / "USER-MANUAL.pandoc.md"
    tmp_md.write_text(preprocessed, encoding="utf-8")
    subprocess.run(
        [
            pandoc,
            str(tmp_md),
            "-f",
            "markdown+raw_html",
            "-t",
            "docx",
            "--resource-path",
            f"{ROOT}{os.pathsep}{DIAGRAMS_DIR}",
            "-o",
            str(dest),
        ],
        check=True,
        cwd=str(ROOT),
    )
    return True


def gen_pdf_soffice(docx_path: Path, dest: Path, work_dir: Path) -> bool:
    soffice = _find_soffice()
    if not soffice:
        return False
    profile_dir = work_dir / "lo-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    profile_url = "file:///" + profile_dir.as_posix().lstrip("/")
    subprocess.run(
        [
            soffice,
            f"-env:UserInstallation={profile_url}",
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(dest.parent),
            str(docx_path),
        ],
        check=True,
        cwd=str(ROOT),
        timeout=240,
        capture_output=True,
    )
    generated = dest.parent / f"{docx_path.stem}.pdf"
    if generated != dest and generated.exists():
        generated.replace(dest)
    return dest.exists()


# --- Pure-Python fallback (python-docx + reportlab) -------------------------


def _plain_inline(text: str) -> str:
    text = HTML_A_RE.sub(r"\2 (\1)", text)
    text = HTML_SPAN_RE.sub("", text)
    text = LINK_RE.sub(r"\1 (\2)", text)
    text = INLINE_CODE_RE.sub(r"\1", text)
    text = BOLD_RE.sub(r"\1", text)
    return text


def _strip_html(text: str) -> str:
    text = HTML_A_RE.sub(r"\2 (\1)", text)
    text = HTML_SPAN_RE.sub("", text)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()


def parse_blocks(md: str):
    """Yield (kind, payload) blocks for the fallback renderer."""
    lines = md.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("# "):
            yield "h1", _plain_inline(line[2:].strip())
            i += 1
        elif line.startswith("## "):
            yield "h2", _plain_inline(line[3:].strip())
            i += 1
        elif line.startswith("### "):
            yield "h3", _plain_inline(line[4:].strip())
            i += 1
        elif line.startswith("```"):
            lang = line[3:].strip().lower()
            i += 1
            buf: list[str] = []
            while i < len(lines) and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            if lang == "mermaid":
                yield "mermaid", "\n".join(buf)
            else:
                yield "code", "\n".join(buf)
        elif IMAGE_RE.match(line):
            match = IMAGE_RE.match(line)
            if match is not None:
                yield "image", f"{match.group(1)}|{match.group(2)}"
            i += 1
        elif HTML_IMG_RE.search(line):
            img_match = HTML_IMG_RE.search(line)
            if img_match is not None:
                yield "image", f"Townlight Core architecture|{img_match.group(1)}"
            i += 1
        elif line.lstrip().startswith(("- ", "* ")):
            yield "bullet", _plain_inline(line.lstrip()[2:].strip())
            i += 1
        elif line.strip() == "" or HTML_SPAN_RE.fullmatch(line.strip()):
            i += 1
        elif line.lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            rows: list[list[str]] = []
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            yield "table", (header, rows)
        else:
            text = _strip_html(line.strip())
            if text:
                yield "p", _plain_inline(text)
            i += 1


def _resolve_image_path(path: str, work_dir: Path) -> Path | None:
    if path == CORE_ARCH_SVG_URL and CORE_ARCH_LOCAL.exists():
        return CORE_ARCH_LOCAL
    candidate = Path(path)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    local = ROOT / path.replace(".svg", ".png")
    if local.exists():
        return local
    if candidate.exists():
        return candidate
    return None


def gen_docx_fallback(md: str, dest: Path, work_dir: Path) -> None:
    from docx import Document
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt

    def add_hyperlink(paragraph, text: str, url: str) -> None:
        part = paragraph.part
        r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), r_id)
        new_run = OxmlElement("w:r")
        r_pr = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "0563C1")
        r_pr.append(color)
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        r_pr.append(u)
        new_run.append(r_pr)
        t = OxmlElement("w:t")
        t.text = text
        new_run.append(t)
        hyperlink.append(new_run)
        paragraph._p.append(hyperlink)

    def add_inline(paragraph, raw: str) -> None:
        pos = 0
        for m in LINK_RE.finditer(raw):
            if m.start() > pos:
                paragraph.add_run(_plain_inline(raw[pos : m.start()]))
            add_hyperlink(paragraph, m.group(1), m.group(2))
            pos = m.end()
        if pos < len(raw):
            paragraph.add_run(_plain_inline(raw[pos:]))

    doc = Document()
    for kind, payload in parse_blocks(md):
        if kind == "h1":
            doc.add_heading(payload, level=1)
        elif kind == "h2":
            doc.add_heading(payload, level=2)
        elif kind == "h3":
            doc.add_heading(payload, level=3)
        elif kind == "code":
            p = doc.add_paragraph()
            run = p.add_run(payload)
            run.font.name = "Courier New"
            run.font.size = Pt(9)
        elif kind == "bullet":
            p = doc.add_paragraph(style="List Bullet")
            add_inline(p, payload)
        elif kind == "mermaid":
            png = work_dir / "fallback-mermaid.png"
            render_mermaid_flowchart(payload, png)
            doc.add_picture(str(png), width=Inches(6))
        elif kind == "image":
            alt, path = payload.split("|", 1)
            resolved = _resolve_image_path(path, work_dir)
            if resolved is not None:
                doc.add_picture(str(resolved), width=Inches(6))
            else:
                doc.add_paragraph(f"[image: {alt} ({path})]")
        elif kind == "table":
            header, rows = payload
            table = doc.add_table(rows=1, cols=len(header))
            table.style = "Table Grid"
            for idx, cell_text in enumerate(header):
                table.rows[0].cells[idx].text = _plain_inline(cell_text)
            for row in rows:
                cells = table.add_row().cells
                for idx, cell_text in enumerate(row[: len(header)]):
                    cells[idx].text = _plain_inline(cell_text)
        else:
            p = doc.add_paragraph()
            add_inline(p, payload)
    doc.save(str(dest))


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _linkify_reportlab(text: str) -> str:
    escaped = _escape(text)
    return re.sub(
        r"\[([^\]]+)\]\((https?://[^)]+)\)",
        r'<a href="\2" color="#0563C1">\1</a>',
        escaped,
    )


def gen_pdf_fallback(md: str, dest: Path, work_dir: Path) -> None:
    from PIL import Image as PILImage
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Image as RLImage
    from reportlab.platypus import (
        Paragraph,
        Preformatted,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    styles = getSampleStyleSheet()
    code_style = ParagraphStyle(
        "Code",
        parent=styles["Code"],
        fontName="Courier",
        fontSize=8,
        leftIndent=12,
        leading=10,
    )
    story = []
    for kind, payload in parse_blocks(md):
        if kind == "h1":
            story.append(Paragraph(_escape(payload), styles["Heading1"]))
        elif kind == "h2":
            story.append(Paragraph(_escape(payload), styles["Heading2"]))
        elif kind == "h3":
            story.append(Paragraph(_escape(payload), styles["Heading3"]))
        elif kind == "code":
            story.append(Preformatted(payload, code_style))
        elif kind == "bullet":
            story.append(Paragraph("- " + _linkify_reportlab(payload), styles["BodyText"]))
        elif kind == "mermaid":
            png = work_dir / "fallback-mermaid-rl.png"
            render_mermaid_flowchart(payload, png)
            with PILImage.open(str(png)) as im:
                w, h = im.size
            target_w = 6.0 * inch
            story.append(RLImage(str(png), width=target_w, height=target_w * (h / w)))
        elif kind == "image":
            alt, path = payload.split("|", 1)
            resolved = _resolve_image_path(path, work_dir)
            if resolved is not None:
                with PILImage.open(str(resolved)) as im:
                    w, h = im.size
                target_w = 6.0 * inch
                story.append(RLImage(str(resolved), width=target_w, height=target_w * (h / w)))
            else:
                story.append(Paragraph(f"[image: {_escape(alt)} ({_escape(path)})]", styles["BodyText"]))
        elif kind == "table":
            header, rows = payload
            data = [[Paragraph(_linkify_reportlab(c), styles["BodyText"]) for c in header]]
            for row in rows:
                data.append([Paragraph(_linkify_reportlab(c), styles["BodyText"]) for c in row])
            tbl = Table(data, repeatRows=1)
            tbl.setStyle(
                TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ]
                )
            )
            story.append(tbl)
        else:
            story.append(Paragraph(_linkify_reportlab(payload), styles["BodyText"]))
        story.append(Spacer(1, 4))

    doc = SimpleDocTemplate(
        str(dest),
        pagesize=LETTER,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.75 * inch,
        bottomMargin=0.75 * inch,
    )
    doc.build(story)


# --- Artifact verification (--check) ----------------------------------------


def _source_sha256(path: Path = SRC) -> str:
    # Normalize CRLF to LF so the recorded hash matches the LF blob stored in git.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def check_artifacts(
    docx_path: Path = OUT_DOCX,
    pdf_path: Path = OUT_PDF,
    *,
    source_path: Path = SRC,
    source_hash_path: Path | None = None,
) -> list[str]:
    """Return a list of structural problems in the generated DOCX/PDF manual."""
    problems: list[str] = []
    if not docx_path.is_file():
        return [f"missing {docx_path.name}"]
    if not pdf_path.is_file():
        return [f"missing {pdf_path.name}"]
    if source_hash_path is None:
        source_hash_path = docx_path.parent / SOURCE_HASH_FILE.name
    if not source_hash_path.is_file():
        problems.append(f"missing {source_hash_path.name}")
    else:
        recorded = source_hash_path.read_text(encoding="utf-8").strip().split()
        recorded_hash = recorded[0] if recorded else ""
        actual_hash = _source_sha256(source_path)
        if recorded_hash != actual_hash:
            problems.append(
                f"{source_hash_path.name} does not match {source_path.name} "
                f"(recorded {recorded_hash[:12] or 'empty'}, source {actual_hash[:12]})"
            )

    with zipfile.ZipFile(docx_path) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8", errors="replace")
        rels_xml = zf.read("word/_rels/document.xml.rels").decode("utf-8", errors="replace")
        media = [n for n in zf.namelist() if n.startswith("word/media/")]
    hyperlinks = doc_xml.count("<w:hyperlink")
    tables = doc_xml.count("<w:tbl>")
    drawings = doc_xml.count("<w:drawing")
    if hyperlinks < 70:
        problems.append(f"DOCX has only {hyperlinks} hyperlinks (expected >= 70)")
    if tables < 5:
        problems.append(f"DOCX has only {tables} tables (expected >= 5)")
    if drawings < 2 or not media:
        problems.append(f"DOCX has {drawings} drawings and {len(media)} media files (expected >= 2 drawings)")
    if "&lt;span" in doc_xml or "&lt;a href" in doc_xml:
        problems.append("DOCX contains escaped raw HTML (<span or <a href)")
    if "flowchart LR" in doc_xml:
        problems.append("DOCX contains raw Mermaid 'flowchart LR' text")
    if "https://townlight.github.io/assets/core-architecture.svg" in rels_xml:
        problems.append("DOCX still links to remote core-architecture.svg instead of local figure")

    import pdfplumber

    with pdfplumber.open(str(pdf_path)) as pdf:
        page_count = len(pdf.pages)
        link_count = 0
        image_count = 0
        text_chunks: list[str] = []
        for page in pdf.pages:
            link_count += len(page.annots or [])
            image_count += len(page.images or [])
            text_chunks.append(page.extract_text() or "")
        text = "\n".join(text_chunks)
    if page_count < 10:
        problems.append(f"PDF has only {page_count} pages (expected >= 10)")
    if link_count < 70:
        problems.append(f"PDF has only {link_count} link annotations (expected >= 70)")
    if image_count < 2:
        problems.append(f"PDF has only {image_count} images (expected >= 2)")
    if "<span" in text or "href=" in text or "flowchart LR" in text:
        problems.append("PDF contains raw HTML/Mermaid markup text")
    if "Agent-Ready" not in text:
        problems.append("PDF text does not include 'Agent-Ready'")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed USER-MANUAL.docx and USER-MANUAL.pdf artifacts.",
    )
    parser.add_argument(
        "--diagrams-only",
        action="store_true",
        help="Render docs/diagrams/agent-ready-architecture.{png,svg} from the .mmd file.",
    )
    args = parser.parse_args(argv)

    if args.diagrams_only:
        if not AGENT_ARCH_MMD.is_file():
            print(f"missing {AGENT_ARCH_MMD}", file=sys.stderr)
            return 1
        render_mermaid_flowchart(
            AGENT_ARCH_MMD.read_text(encoding="utf-8"),
            AGENT_ARCH_PNG,
            AGENT_ARCH_SVG,
        )
        print(f"wrote {AGENT_ARCH_PNG.relative_to(ROOT)}")
        print(f"wrote {AGENT_ARCH_SVG.relative_to(ROOT)}")
        return 0

    if args.check:
        problems = check_artifacts(OUT_DOCX, OUT_PDF)
        if problems:
            for problem in problems:
                print(f"[FAIL] {problem}", file=sys.stderr)
            return 1
        print(f"USER-MANUAL artifacts OK ({OUT_DOCX.name}, {OUT_PDF.name})")
        return 0

    md = SRC.read_text(encoding="utf-8")
    work_dir = Path(tempfile.mkdtemp(prefix="townlight-manual-"))
    try:
        used_pandoc = gen_docx_pandoc(md, OUT_DOCX, work_dir)
        if not used_pandoc:
            print("pandoc not found; using python-docx fallback", file=sys.stderr)
            gen_docx_fallback(md, OUT_DOCX, work_dir)
        used_soffice = False
        if used_pandoc:
            used_soffice = gen_pdf_soffice(OUT_DOCX, OUT_PDF, work_dir)
        if not used_soffice:
            print("LibreOffice not available for DOCX->PDF; using reportlab fallback", file=sys.stderr)
            gen_pdf_fallback(md, OUT_PDF, work_dir)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    print(f"wrote {OUT_DOCX.relative_to(ROOT)} ({OUT_DOCX.stat().st_size} bytes)")
    print(f"wrote {OUT_PDF.relative_to(ROOT)} ({OUT_PDF.stat().st_size} bytes)")
    SOURCE_HASH_FILE.write_text(_source_sha256(SRC) + "\n", encoding="utf-8")
    print(f"wrote {SOURCE_HASH_FILE.relative_to(ROOT)}")
    problems = check_artifacts(OUT_DOCX, OUT_PDF)
    if problems:
        for problem in problems:
            print(f"[FAIL] {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
