"""Shared platform-wide invariants and hard safety limits."""

from __future__ import annotations

#: Hard absolute maximum duration for any individual film (5 minutes = 300 seconds).
MAX_FILM_DURATION_SEC: int = 300
MAX_FILM_DURATION_FLOAT: float = 300.0
