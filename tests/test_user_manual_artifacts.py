"""Verify committed USER-MANUAL.docx / USER-MANUAL.pdf artifacts and Mermaid rendering."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

from PIL import Image, ImageStat


def _load_manual_script():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "gen-user-manual.py"
    spec = importlib.util.spec_from_file_location("gen_user_manual", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_committed_user_manual_docx_and_pdf_are_structurally_intact() -> None:
    mod = _load_manual_script()
    root = Path(__file__).resolve().parents[1]
    problems = mod.check_artifacts(root / "USER-MANUAL.docx", root / "USER-MANUAL.pdf")
    assert problems == [], f"Damaged manual artifacts: {problems}"


def test_check_artifacts_reports_missing_files(tmp_path: Path) -> None:
    mod = _load_manual_script()
    problems = mod.check_artifacts(tmp_path / "missing.docx", tmp_path / "missing.pdf")
    assert problems
    assert any("missing" in p for p in problems)


def test_check_artifacts_detects_stale_source_hash(tmp_path: Path) -> None:
    mod = _load_manual_script()
    root = Path(__file__).resolve().parents[1]
    docx = tmp_path / "USER-MANUAL.docx"
    pdf = tmp_path / "USER-MANUAL.pdf"
    shutil.copy2(root / "USER-MANUAL.docx", docx)
    shutil.copy2(root / "USER-MANUAL.pdf", pdf)
    (tmp_path / "USER-MANUAL.source.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
    problems = mod.check_artifacts(docx, pdf)
    assert any("does not match" in p for p in problems)


def test_render_mermaid_flowchart_produces_valid_png_and_svg(tmp_path: Path) -> None:
    mod = _load_manual_script()
    src = 'flowchart LR\n  A["Public Agent"] --> B["Public Route"]\n  B --> C["Policy Check"]\n  D["Agent"] -. "403" .-> E["Human Gate"]'
    png = tmp_path / "flow.png"
    svg = tmp_path / "flow.svg"
    mod.render_mermaid_flowchart(src, png, svg)
    assert png.is_file() and png.stat().st_size > 1000
    assert svg.is_file() and "<svg" in svg.read_text(encoding="utf-8")
    with Image.open(png) as im:
        assert im.size[0] > 400 and im.size[1] > 100
        stat = ImageStat.Stat(im.convert("RGB"))
        assert max(stat.stddev) > 5.0, "Rendered diagram appears blank"


def test_preprocess_markdown_replaces_mermaid_fence_with_image(tmp_path: Path) -> None:
    mod = _load_manual_script()
    md = "Intro\n\n```mermaid\nflowchart LR\n  X[\"One\"] --> Y[\"Two\"]\n```\n\nOutro\n"
    out = mod.preprocess_markdown(md, tmp_path)
    assert "```mermaid" not in out
    assert "flowchart LR" not in out
    assert "![Agent-Ready architecture diagram](" in out
    assert ".png)" in out


def test_repo_agent_ready_diagram_assets_exist() -> None:
    root = Path(__file__).resolve().parents[1]
    diagrams = root / "docs" / "diagrams"
    for name in (
        "core-architecture.svg",
        "core-architecture.png",
        "agent-ready-architecture.mmd",
        "agent-ready-architecture.png",
        "agent-ready-architecture.svg",
    ):
        path = diagrams / name
        assert path.is_file() and path.stat().st_size > 200, f"Missing diagram asset: {name}"
