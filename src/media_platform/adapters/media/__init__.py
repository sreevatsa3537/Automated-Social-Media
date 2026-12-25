"""Deterministic, zero-cost local media adapters obeying `ports/media.py`."""

from media_platform.adapters.media.synthetic import (
    ProportionalAlignmentAdapter,
    SyntheticBGMAdapter,
    SyntheticTTSAdapter,
    SyntheticVisualAdapter,
)

__all__ = [
    "ProportionalAlignmentAdapter",
    "SyntheticBGMAdapter",
    "SyntheticTTSAdapter",
    "SyntheticVisualAdapter",
]
