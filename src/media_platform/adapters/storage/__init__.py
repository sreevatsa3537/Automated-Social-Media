"""Object storage adapter implementations (S3/MinIO and local single-laptop dev)."""

from media_platform.adapters.storage.local_fs import LocalObjectStorageAdapter
from media_platform.adapters.storage.s3_minio import S3MinioStorageAdapter, compute_sha256

__all__ = ["LocalObjectStorageAdapter", "S3MinioStorageAdapter", "compute_sha256"]
