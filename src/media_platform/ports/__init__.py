"""External integration ports (Python Protocols) decoupling domain logic from vendors."""

from media_platform.ports.queue import HeartbeatResult, LeasedJob, TaskQueuePort
from media_platform.ports.storage import (
    MAX_PRESIGNED_URL_TTL_SECONDS,
    ArtifactRef,
    ObjectStoragePort,
    build_content_addressed_key,
    validate_object_key,
    validate_sha256_hex,
)

__all__ = [
    "MAX_PRESIGNED_URL_TTL_SECONDS",
    "ArtifactRef",
    "HeartbeatResult",
    "LeasedJob",
    "ObjectStoragePort",
    "TaskQueuePort",
    "build_content_addressed_key",
    "validate_object_key",
    "validate_sha256_hex",
]
