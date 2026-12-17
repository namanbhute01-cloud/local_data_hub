from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable


class ProviderError(Exception):
    """Base provider failure with a machine-readable code and retryable hint."""

    code = "provider_error"
    retryable = True

    def __init__(self, message: str = "", *, retryable: bool | None = None, code: str | None = None) -> None:
        self.message = message or self.code
        super().__init__(self.message)
        if retryable is not None:
            self.retryable = retryable
        if code is not None:
            self.code = code


class ProviderNotConfiguredError(ProviderError):
    code = "drive_not_configured"
    retryable = False


class ProviderAuthError(ProviderError):
    code = "drive_auth_error"
    retryable = False


class ProviderPermissionError(ProviderError):
    code = "drive_permission_denied"
    retryable = False


class RemoteNotFoundError(ProviderError):
    code = "remote_not_found"
    retryable = False


class RemoteIntegrityError(ProviderError):
    code = "remote_integrity_mismatch"
    retryable = True


@dataclass
class RemoteObject:
    remote_id: str
    name: str
    size_bytes: int
    mime_type: str
    md5: str | None = None
    parents: list[str] = field(default_factory=list)


@runtime_checkable
class StorageProvider(Protocol):
    name: str

    def ensure_root(self) -> str: ...

    def put(self, local_path: Path, *, object_key: str, mime_type: str, size_bytes: int) -> RemoteObject: ...

    def stat(self, remote_id: str) -> RemoteObject: ...

    def download_to(self, remote_id: str, dest_path: Path) -> Path: ...

    def delete(self, remote_id: str) -> None: ...


from .factory import build_provider  # noqa: E402  (re-export after base types are defined)

__all__ = [
    "ProviderError",
    "ProviderNotConfiguredError",
    "ProviderAuthError",
    "ProviderPermissionError",
    "RemoteNotFoundError",
    "RemoteIntegrityError",
    "RemoteObject",
    "StorageProvider",
    "build_provider",
]
