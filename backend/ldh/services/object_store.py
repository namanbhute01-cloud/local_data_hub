from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from ..util import is_valid_sha256
from .errors import StorageError

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024
STAGING_NAME_RE = re.compile(r"^[0-9a-f]{32}\.part$")


def sha256_file(path: Path, chunk_size: int = CHUNK_SIZE) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _is_contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:  # pragma: no cover
        return False


def _parent_contained(path: Path, root: Path) -> bool:
    """Containment check that inspects the parent directory without following a final symlink.

    The final path component may itself be a symlink placed by an attacker; callers either
    reject it (``verify_object`` -> CORRUPT) or unlink it before writing (``commit_staging``).
    """
    try:
        return path.parent.resolve().is_relative_to(root.resolve())
    except OSError:  # pragma: no cover
        return False


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:  # pragma: no cover
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - some filesystems do not support dir fsync
        pass
    finally:
        os.close(fd)


def _map_os_error(exc: OSError, context: str) -> StorageError:
    if exc.errno == errno.ENOSPC or exc.errno == errno.EDQUOT:
        return StorageError("storage_full", "Local storage is full; no data was finalized.", retryable=True)
    if exc.errno == errno.EACCES or exc.errno == errno.EPERM:
        return StorageError("storage_permission_denied", "Local storage is not writable.", retryable=False)
    logger.error("storage error during %s: %s", context, exc)
    return StorageError("storage_error", "Local storage operation failed.", retryable=True)


@dataclass
class ObjectCheck:
    state: str  # READY | MISSING | CORRUPT
    actual_size: int | None
    actual_sha256: str | None


class ObjectStore:
    """Content-addressed local object store.

    - Objects are addressed solely by validated SHA-256 digests.
    - Uploads are written to random staging names, verified, fsynced and atomically renamed.
    - Client-supplied filenames never participate in any path.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # --- Object paths ------------------------------------------------------
    def object_path(self, sha256: str) -> Path:
        if not is_valid_sha256(sha256):
            raise StorageError("invalid_object_key", "Invalid object key.")
        path = self.settings.objects_dir / sha256[:2] / sha256
        if not _parent_contained(path, self.settings.objects_dir):
            raise StorageError("invalid_object_key", "Object key escapes the object store.")
        return path

    def has_object(self, sha256: str) -> bool:
        try:
            path = self.object_path(sha256)
        except StorageError:
            return False
        return path.is_file() and not path.is_symlink()

    # --- Staging -----------------------------------------------------------
    def new_staging(self) -> tuple[str, Path]:
        name = f"{secrets.token_hex(16)}.part"
        path = self.staging_path(name)
        return name, path

    def staging_path(self, name: str) -> Path:
        if not isinstance(name, str) or not STAGING_NAME_RE.match(name):
            raise StorageError("invalid_staging_name", "Invalid staging name.")
        path = self.settings.staging_dir / name
        if not _parent_contained(path, self.settings.staging_dir):
            raise StorageError("invalid_staging_name", "Staging path escapes the staging directory.")
        return path

    def remove_file(self, path: Path, *, allowed_root: Path | None = None) -> bool:
        """Remove a file only if it resolves inside an allowed data directory."""
        root = allowed_root or self.settings.data_root
        try:
            if not _is_contained(path, root):
                logger.warning("refusing to remove path outside data root")
                return False
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:  # pragma: no cover
            logger.warning("failed to remove file: %s", exc)
            return False

    # --- Object verification and persistence -------------------------------
    def verify_object(self, sha256: str, expected_size: int | None = None) -> ObjectCheck:
        try:
            path = self.object_path(sha256)
        except StorageError:
            return ObjectCheck("MISSING", None, None)
        if path.is_symlink():
            return ObjectCheck("CORRUPT", None, None)
        if not path.exists():
            return ObjectCheck("MISSING", None, None)
        if not path.is_file():
            return ObjectCheck("CORRUPT", None, None)
        try:
            actual_sha, actual_size = sha256_file(path)
        except OSError:
            return ObjectCheck("CORRUPT", None, None)
        if actual_sha != sha256 or (expected_size is not None and actual_size != expected_size):
            return ObjectCheck("CORRUPT", actual_size, actual_sha)
        return ObjectCheck("READY", actual_size, actual_sha)

    def commit_staging(self, staging_path: Path, sha256: str, size: int) -> bool:
        """Atomically move a verified staging file into the object store.

        Returns True if a new object file was written. If an intact object with the
        same digest already exists (deduplication), the staging file is discarded.
        If the existing object is corrupt, it is replaced by the verified staging file.
        """
        target = self.object_path(sha256)
        if target.is_symlink():
            self._quarantine_symlink(target)
        if target.exists():
            check = self.verify_object(sha256, size)
            if check.state == "READY":
                self.remove_file(staging_path, allowed_root=self.settings.staging_dir)
                return False
            logger.warning("replacing corrupt object during commit: %s", sha256[:12])
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging_path, target)
            try:
                os.chmod(target, 0o640)
            except OSError:  # pragma: no cover
                pass
            fsync_dir(target.parent)
        except OSError as exc:
            raise _map_os_error(exc, "commit_staging") from exc
        return True

    def _quarantine_symlink(self, target: Path) -> None:
        try:
            if target.is_symlink():
                target.unlink()
        except OSError:  # pragma: no cover
            pass

    def write_bytes_atomic(self, target: Path, data: bytes, *, allowed_root: Path, mode: int = 0o640) -> None:
        """Write bytes via a temp file in the same directory and atomic replace."""
        if not _is_contained(target, allowed_root):
            raise StorageError("path_escape", "Target path escapes its allowed directory.")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            tmp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
            try:
                with open(tmp, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
                try:
                    os.chmod(target, mode)
                except OSError:  # pragma: no cover
                    pass
                fsync_dir(target.parent)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:  # pragma: no cover
                    pass
        except StorageError:
            raise
        except OSError as exc:
            raise _map_os_error(exc, "write_bytes_atomic") from exc

    # --- Derivative caches -------------------------------------------------
    def thumbnail_path(self, sha256: str) -> Path:
        if not is_valid_sha256(sha256):
            raise StorageError("invalid_object_key", "Invalid object key.")
        path = self.settings.thumbnails_dir / sha256[:2] / f"{sha256}.jpg"
        if not _parent_contained(path, self.settings.thumbnails_dir):
            raise StorageError("invalid_object_key", "Thumbnail key escapes its cache.")
        return path

    def remote_cache_path(self, sha256: str) -> Path:
        if not is_valid_sha256(sha256):
            raise StorageError("invalid_object_key", "Invalid object key.")
        path = self.settings.remote_cache_dir / sha256[:2] / sha256
        if not _parent_contained(path, self.settings.remote_cache_dir):
            raise StorageError("invalid_object_key", "Remote cache key escapes its cache.")
        return path

    @staticmethod
    def directory_stats(path: Path) -> tuple[int, int]:
        """Return (file_count, total_bytes) for regular files under ``path``."""
        if not path.exists():
            return 0, 0
        count = 0
        total = 0
        for root, _dirs, files in os.walk(path):
            for name in files:
                file_path = Path(root) / name
                try:
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    total += file_path.stat().st_size
                    count += 1
                except OSError:  # pragma: no cover
                    continue
        return count, total

    @staticmethod
    def prune_directory(root: Path, max_bytes: int, *, keep_names: set[str] | None = None) -> tuple[int, int]:
        """Delete oldest regular files under ``root`` until total size <= ``max_bytes``.

        Symlinks are never followed or deleted. Returns (removed_count, freed_bytes).
        """
        if not root.exists() or max_bytes < 0:
            return 0, 0
        entries: list[tuple[float, str, Path, int]] = []
        total = 0
        root_resolved = root.resolve()
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                file_path = Path(dirpath) / name
                try:
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    if not file_path.resolve().is_relative_to(root_resolved):
                        continue
                    stat = file_path.stat()
                except OSError:  # pragma: no cover
                    continue
                total += stat.st_size
                entries.append((stat.st_mtime, name, file_path, stat.st_size))
        if total <= max_bytes:
            return 0, 0
        entries.sort(key=lambda item: item[0])  # oldest first
        removed = 0
        freed = 0
        for _mtime, name, file_path, size in entries:
            if total <= max_bytes:
                break
            if keep_names and name in keep_names:
                continue
            try:
                file_path.unlink()
                removed += 1
                freed += size
                total -= size
            except OSError:  # pragma: no cover
                continue
        return removed, freed
