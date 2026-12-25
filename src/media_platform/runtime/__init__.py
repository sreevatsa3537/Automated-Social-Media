"""Application composition root wiring planes together without leaking concrete adapters downward."""

from media_platform.runtime.container import PlatformContainer, default_model_profiles_path

__all__ = [
    "PlatformContainer",
    "default_model_profiles_path",
]
