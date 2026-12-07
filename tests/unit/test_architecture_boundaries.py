"""Automated AST-based five-plane import boundary enforcement tests."""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "media_platform"

FORBIDDEN_IMPORTS: dict[str, set[str]] = {
    "core": {"adapters", "control", "db", "engines", "production", "web", "worker"},
    "ports": {"adapters", "control", "db", "engines", "production", "web", "worker"},
    "contracts": {"adapters", "control", "db", "engines", "production", "web", "worker"},
    "db": {"adapters", "control", "engines", "production", "web", "worker"},
    "engines": {"production", "web", "worker"},
    "production": {"engines", "web"},
}


def _extract_imported_subpackages(file_path: Path) -> set[str]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "media_platform":
                    imported.add(parts[1])
        elif isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            if len(parts) >= 2 and parts[0] == "media_platform":
                imported.add(parts[1])
    return imported


def test_five_plane_import_boundaries_are_respected() -> None:
    violations: list[str] = []
    for subpackage, forbidden in FORBIDDEN_IMPORTS.items():
        pkg_dir = SRC_ROOT / subpackage
        if not pkg_dir.exists():
            continue
        for py_file in pkg_dir.rglob("*.py"):
            imported = _extract_imported_subpackages(py_file)
            bad = sorted(imported.intersection(forbidden))
            if bad:
                rel = py_file.relative_to(SRC_ROOT.parent)
                violations.append(f"{rel} imports forbidden plane(s): {', '.join(bad)}")

    assert not violations, "Architecture boundary violations:\n" + "\n".join(violations)
