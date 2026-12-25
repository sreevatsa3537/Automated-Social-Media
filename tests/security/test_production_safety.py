"""Security tests enforcing zero shell=True, zero os.system, and zero drawtext in production/."""

from __future__ import annotations

import ast
from pathlib import Path

from media_platform.production.subtitles import sanitize_ass_text

PROD_ROOT = Path(__file__).resolve().parents[2] / "src" / "media_platform" / "production"


def test_production_plane_contains_no_shell_true_os_system_or_drawtext() -> None:
    py_files = list(PROD_ROOT.rglob("*.py"))
    assert py_files, "Expected Phase 4 production modules under src/media_platform/production/"

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                # Ban subprocess(..., shell=True)
                for kw in node.keywords:
                    if (
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        msg = f"Forbidden shell=True found in {py_file}:{node.lineno}"
                        raise AssertionError(msg)

                # Ban os.system / os.popen
                if isinstance(node.func, ast.Attribute) and node.func.attr in {"system", "popen"}:
                    msg = f"Forbidden os.{node.func.attr}() found in {py_file}:{node.lineno}"
                    raise AssertionError(msg)

            # Ban FFmpeg drawtext filter strings anywhere in production code literals
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "drawtext=" in node.value.lower()
            ):
                msg = f"Forbidden drawtext filter literal found in {py_file}:{node.lineno}"
                raise AssertionError(msg)


def test_ass_subtitle_sanitizer_neutralizes_malicious_llm_payloads() -> None:
    malicious = "{\\pos(0,0)\\fs200}Click\\Nhere\\h;rm -rf / \x00\x1b[31m{evil}"
    cleaned = sanitize_ass_text(malicious)
    assert "{" not in cleaned
    assert "}" not in cleaned
    assert "\\" not in cleaned
    assert "\x00" not in cleaned
    assert "\x1b" not in cleaned
    assert "\\pos" not in cleaned
