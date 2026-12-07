"""Security tests verifying path traversal, absolute path, symlink, and reserved-name blocking."""

from __future__ import annotations

from pathlib import Path

import pytest

from media_platform.core.config import safe_resolve_path
from media_platform.core.errors import SecurityViolationError


def test_safe_resolve_path_accepts_normal_relative_targets(tmp_path: Path) -> None:
    resolved = safe_resolve_path(tmp_path, "episodes/ep01/final.mp4")
    assert resolved.is_relative_to(tmp_path.resolve())


@pytest.mark.parametrize(
    "bad_target",
    [
        "",
        "../../etc/passwd",
        "episodes/../../../escape.txt",
        "/etc/passwd",
        "\\windows\\system32\\cmd.exe",
        "bad\x00file.mp4",
        "bad\nfile.mp4",
        "CON",
        "nested/NUL.txt",
        "COM1.log",
        "LPT9",
    ],
)
def test_safe_resolve_path_blocks_malicious_targets(tmp_path: Path, bad_target: str) -> None:
    with pytest.raises(SecurityViolationError):
        safe_resolve_path(tmp_path, bad_target)


def test_safe_resolve_path_blocks_absolute_path_even_inside_base_dir(tmp_path: Path) -> None:
    abs_inside = str((tmp_path / "already_inside.mp4").resolve())
    with pytest.raises(SecurityViolationError, match="absolute target"):
        safe_resolve_path(tmp_path, abs_inside)


def test_safe_resolve_path_blocks_symlink_escape(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    outside = tmp_path / "outside"
    sandbox.mkdir()
    outside.mkdir()
    secret_file = outside / "secret.txt"
    secret_file.write_text("top-secret", encoding="utf-8")

    escape_link = sandbox / "escape_link"
    try:
        escape_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this Windows host.")

    with pytest.raises(SecurityViolationError, match="escapes base directory"):
        safe_resolve_path(sandbox, "escape_link/secret.txt")
