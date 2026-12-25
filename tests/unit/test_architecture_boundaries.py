"""Automated AST-based five-plane import boundary enforcement (absolute + relative imports)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "media_platform"

FORBIDDEN_IMPORTS: dict[str, set[str]] = {
    "core": {"adapters", "control", "db", "engines", "production", "runtime", "web", "worker"},
    "ports": {"adapters", "control", "db", "engines", "production", "runtime", "web", "worker"},
    "contracts": {
        "adapters",
        "control",
        "db",
        "engines",
        "production",
        "runtime",
        "web",
        "worker",
    },
    "db": {"adapters", "control", "engines", "production", "runtime", "web", "worker"},
    "adapters": {"control", "db", "engines", "production", "runtime", "web", "worker"},
    "control": {"adapters", "engines", "production", "runtime", "web", "worker"},
    "engines": {"adapters", "production", "runtime", "web", "worker"},
    "production": {"adapters", "engines", "runtime", "web", "worker"},
    "worker": {"web"},
}


def _module_parts_for_file(file_path: Path) -> list[str]:
    rel = file_path.relative_to(SRC_ROOT.parent).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return parts


def _extract_imported_subpackages(file_path: Path) -> set[str]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    current_parts = _module_parts_for_file(file_path)
    package_parts = current_parts if file_path.name == "__init__.py" else current_parts[:-1]
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "media_platform":
                    imported.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                parts = node.module.split(".")
                if len(parts) >= 2 and parts[0] == "media_platform":
                    imported.add(parts[1])
            elif node.level > 0:
                up = node.level - 1
                base = package_parts[: len(package_parts) - up] if up <= len(package_parts) else []
                target = [*base, *(node.module.split(".") if node.module else [])]
                if len(target) >= 2 and target[0] == "media_platform":
                    imported.add(target[1])
                elif len(target) == 1 and target[0] == "media_platform":
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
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
