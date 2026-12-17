from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import (
    ProviderAuthError,
    ProviderError,
    ProviderNotConfiguredError,
    RemoteIntegrityError,
    RemoteNotFoundError,
    RemoteObject,
)


@dataclass
class _StoredObject:
    remote_id: str
    name: str
    size_bytes: int
    mime_type: str
    md5: str
    parents: list[str]
    data: bytes


class FakeDriveProvider:
    """In-memory provider used by tests and local fault-injection exercises.

    Failures can be queued with :meth:`fail_next_put`, :meth:`fail_next_download` and
    :meth:`fail_next_stat`. Objects can be tampered with or removed to simulate
    remote corruption/deletion.
    """

    name = "google_drive"

    def __init__(self, root_folder_id: str = "fake-root-folder") -> None:
        self.root_folder_id = root_folder_id
        self.root_ensured = False
        self.objects: dict[str, _StoredObject] = {}
        self.put_failures: list[Exception | None] = []
        self.download_failures: list[Exception | None] = []
        self.stat_failures: list[Exception | None] = []
        self.put_calls = 0
        self.download_calls = 0
        self.delete_calls = 0
        self._counter = 0

    # --- helpers -----------------------------------------------------------
    def fail_next_put(self, *errors: Exception | None) -> None:
        self.put_failures.extend(errors)

    def fail_next_download(self, *errors: Exception | None) -> None:
        self.download_failures.extend(errors)

    def fail_next_stat(self, *errors: Exception | None) -> None:
        self.stat_failures.extend(errors)

    def seed(self, data: bytes, *, mime_type: str = "application/octet-stream", name: str = "seed") -> RemoteObject:
        self._counter += 1
        remote_id = f"fake_file_{self._counter}"
        md5 = hashlib.md5(data).hexdigest()
        obj = _StoredObject(
            remote_id=remote_id,
            name=name,
            size_bytes=len(data),
            mime_type=mime_type,
            md5=md5,
            parents=[self.root_folder_id],
            data=data,
        )
        self.objects[remote_id] = obj
        return RemoteObject(remote_id, name, len(data), mime_type, md5, [self.root_folder_id])

    # --- StorageProvider ---------------------------------------------------
    def ensure_root(self) -> str:
        self.root_ensured = True
        return self.root_folder_id

    def put(self, local_path: Path, *, object_key: str, mime_type: str, size_bytes: int) -> RemoteObject:
        self.put_calls += 1
        if self.put_failures:
            error = self.put_failures.pop(0)
            if error is not None:
                raise error
        data = Path(local_path).read_bytes()
        self._counter += 1
        remote_id = f"fake_file_{self._counter}"
        md5 = hashlib.md5(data).hexdigest()
        obj = _StoredObject(
            remote_id=remote_id,
            name=object_key,
            size_bytes=len(data),
            mime_type=mime_type,
            md5=md5,
            parents=[self.root_folder_id],
            data=data,
        )
        self.objects[remote_id] = obj
        return RemoteObject(remote_id, obj.name, obj.size_bytes, mime_type, md5, list(obj.parents))

    def stat(self, remote_id: str) -> RemoteObject:
        if self.stat_failures:
            error = self.stat_failures.pop(0)
            if error is not None:
                raise error
        obj = self.objects.get(remote_id)
        if obj is None:
            raise RemoteNotFoundError("Remote object not found.")
        return RemoteObject(obj.remote_id, obj.name, obj.size_bytes, obj.mime_type, obj.md5, list(obj.parents))

    def download_to(self, remote_id: str, dest_path: Path) -> Path:
        self.download_calls += 1
        if self.download_failures:
            error = self.download_failures.pop(0)
            if error is not None:
                raise error
        obj = self.objects.get(remote_id)
        if obj is None:
            raise RemoteNotFoundError("Remote object not found.")
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(obj.data)
        return dest_path

    def delete(self, remote_id: str) -> None:  # pragma: no cover - v1 disabled
        self.delete_calls += 1
        raise NotImplementedError("Remote deletion is disabled in v1.")

    # --- test helpers ------------------------------------------------------
    def tamper(self, remote_id: str, data: bytes) -> None:
        obj = self.objects[remote_id]
        obj.data = data
        obj.size_bytes = len(data)
        obj.md5 = hashlib.md5(data).hexdigest()

    def remove(self, remote_id: str) -> None:
        self.objects.pop(remote_id, None)
