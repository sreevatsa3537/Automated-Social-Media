"""Shared visual continuity literal types used across cross-plane contracts."""

from __future__ import annotations

from typing import Literal

EnvironmentType = Literal["interior", "exterior", "mixed"]
TimeOfDay = Literal["night", "dusk", "dawn", "day", "overcast"]
