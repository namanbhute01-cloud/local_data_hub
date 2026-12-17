from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import Settings
from ..db.connection import connect, write_tx
from ..util import is_valid_sha256, iso_now, utcnow
from . import asset_catalogue, audit
from .errors import LDHError
from .object_store import ObjectStore, fsync_dir, sha256_file

BACKUP_PREFIX = "ldh-backup-"


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:  # pragma: no cover
        return False


def prune_backups(dest_root: Path, keep: int) -> list[str]:
    """Remove oldest backup directories beyond ``keep``. Only touches ``ldh-backup-*`` dirs."""
    if keep < 1:
        return []
    candidates = sorted(
        (p for p in dest_root.iterdir() if p.is_dir() and p.name.startswith(BACKUP_PREFIX) and _contained(p, dest_root)),
        key=lambda p: p.name,
        reverse=True,
    )
    removed: list[str] = []
    for old in candidates[keep:]:
        shutil.rmtree(old, ignore_errors=False)
        removed.append(old.name)
    return removed


def create_backup(settings: Settings, dest_dir: Path | str, *, keep: int | None = None) -> dict[str, Any]:
    """Create a consistent recovery set: database snapshot + object files + manifest."""
    dest_root = Path(dest_dir).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    # Microsecond precision keeps backup directory names unique and lexicographically sortable
    # for retention pruning even when several backups are created within the same second.
    stamp = utcnow().strftime("%Y%m%dT%H%M%S.%fZ")
    backup_dir = dest_root / f"{BACKUP_PREFIX}{stamp}"
    if backup_dir.exists():
        backup_dir = dest_root / f"{BACKUP_PREFIX}{stamp}-{secrets.token_hex(3)}"
    backup_dir.mkdir(parents=True, mode=0o700)
    store = ObjectStore(settings)

    # 1) Consistent SQLite snapshot via the online backup API (includes WAL contents).
    db_backup = backup_dir / "ldh.sqlite3"
    src = connect(settings)
    dst = sqlite3.connect(str(db_backup))
    try:
        src.backup(dst)
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        version_row = dst.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        schema_version_value = int(version_row[0]) if version_row else 0
    finally:
        dst.close()
        src.close()
    if integrity != "ok":
        raise LDHError(500, "backup_failed", f"Backup database integrity check failed: {integrity}")
    os.chmod(db_backup, 0o600)
    db_sha, _db_size = sha256_file(db_backup)

    # 2) Catalogue rows and referenced object files.
    conn = connect(settings)
    try:
        asset_rows = conn.execute(
            "SELECT asset_id, source_app_id, source_asset_id, sha256, size_bytes, local_state, remote_state "
            "FROM assets WHERE local_state != 'RECEIVING' ORDER BY asset_id"
        ).fetchall()
    finally:
        conn.close()

    objects: dict[str, dict[str, Any]] = {}
    missing: list[dict[str, Any]] = []
    for row in asset_rows:
        sha256 = row["sha256"]
        if sha256 in objects or any(item["sha256"] == sha256 for item in missing):
            continue
        expected_size = int(row["size_bytes"])
        check = store.verify_object(sha256, expected_size)
        if check.state != "READY":
            missing.append({"sha256": sha256, "asset_id": row["asset_id"], "state": check.state})
            continue
        source_path = store.object_path(sha256)
        rel_path = f"objects/sha256/{sha256[:2]}/{sha256}"
        target_path = backup_dir / rel_path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target_path)
        copied_sha, copied_size = sha256_file(target_path)
        if copied_sha != sha256 or copied_size != expected_size:
            raise LDHError(500, "backup_failed", "Copied object failed verification during backup.")
        try:
            os.chmod(target_path, 0o600)
        except OSError:  # pragma: no cover
            pass
        objects[sha256] = {"sha256": sha256, "size_bytes": copied_size, "path": rel_path}

    manifest = {
        "format": 1,
        "app_version": __version__,
        "created_at": iso_now(),
        "database": {"path": "ldh.sqlite3", "sha256": db_sha, "schema_version": schema_version_value},
        "assets_count": len(asset_rows),
        "assets": [dict(r) for r in asset_rows],
        "objects": list(objects.values()),
        "missing_objects": missing,
    }
    manifest_path = backup_dir / "manifest.json"
    _write_json_atomic(manifest_path, manifest)
    try:
        os.chmod(manifest_path, 0o600)
    except OSError:  # pragma: no cover
        pass
    fsync_dir(backup_dir)

    pruned: list[str] = []
    if keep is not None:
        pruned = prune_backups(dest_root, keep)
    # Best-effort audit trail in the live catalogue (never blocks or fails a backup).
    try:
        live = connect(settings)
        try:
            with write_tx(live):
                audit.record(
                    live,
                    "backup.created",
                    actor_type="system",
                    actor_id="backup",
                    details={
                        "backup_name": backup_dir.name,
                        "assets_count": len(asset_rows),
                        "objects_count": len(objects),
                        "missing_objects": len(missing),
                        "database_sha256": db_sha,
                    },
                )
        finally:
            live.close()
    except Exception:  # pragma: no cover - audit bookkeeping must not break recovery backups
        pass
    return {
        "backup_dir": str(backup_dir),
        "created_at": manifest["created_at"],
        "assets_count": len(asset_rows),
        "objects_count": len(objects),
        "missing_objects": missing,
        "database_sha256": db_sha,
        "pruned": pruned,
    }


def restore_backup(backup_dir: Path | str, settings: Settings, *, actor_id: str = "cli") -> dict[str, Any]:
    """Restore a backup into a new/empty data directory and reconcile local availability."""
    backup_path = Path(backup_dir).expanduser().resolve()
    manifest_path = backup_path / "manifest.json"
    if not manifest_path.is_file():
        raise LDHError(422, "invalid_backup", "manifest.json was not found in the backup directory.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise LDHError(422, "invalid_backup", "Backup manifest could not be read.") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise LDHError(422, "invalid_backup", "Unsupported backup manifest format.")

    data_root = settings.data_root
    if data_root.exists() and any(data_root.iterdir()):
        raise LDHError(
            409,
            "target_not_empty",
            "Restore target data directory must not exist or must be empty. Refusing to overwrite existing data.",
        )
    settings.ensure_dirs()
    store = ObjectStore(settings)

    # 1) Database snapshot
    db_info = manifest.get("database") or {}
    db_rel = db_info.get("path") or "ldh.sqlite3"
    db_src = (backup_path / db_rel).resolve()
    if not _contained(db_src, backup_path) or not db_src.is_file():
        raise LDHError(422, "backup_corrupt", "Database file is missing from the backup.")
    actual_db_sha, _ = sha256_file(db_src)
    if actual_db_sha != db_info.get("sha256"):
        raise LDHError(422, "backup_corrupt", "Database checksum does not match the backup manifest.")
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = settings.db_path.with_name(f".{settings.db_path.name}.{secrets.token_hex(4)}.restore.tmp")
    shutil.copyfile(db_src, tmp_db)
    os.chmod(tmp_db, 0o600)
    os.replace(tmp_db, settings.db_path)
    for sidecar in ("-wal", "-shm"):
        try:
            Path(str(settings.db_path) + sidecar).unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass

    # 2) Objects
    copied = 0
    missing_files: list[str] = []
    for obj in manifest.get("objects", []):
        sha256 = obj.get("sha256", "")
        if not is_valid_sha256(sha256) or not isinstance(obj.get("path"), str):
            raise LDHError(422, "backup_corrupt", "Invalid object entry in backup manifest.")
        src = (backup_path / obj["path"]).resolve()
        if not _contained(src, backup_path):
            raise LDHError(422, "backup_corrupt", "Object path escapes the backup directory.")
        if not src.is_file():
            missing_files.append(sha256)
            continue
        actual_sha, actual_size = sha256_file(src)
        if actual_sha != sha256 or actual_size != int(obj.get("size_bytes", -1)):
            raise LDHError(422, "backup_corrupt", "Object file in backup failed checksum verification.")
        target = store.object_path(sha256)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o640)
        os.replace(tmp, target)
        fsync_dir(target.parent)
        copied += 1

    # 3) Verify restored database and reconcile local availability
    conn = connect(settings)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise LDHError(500, "restore_failed", "Restored database failed integrity check.")
        changed = asset_catalogue.reconcile_local_presence(conn, settings, store)
        counts = {"READY": 0, "MISSING": 0, "CORRUPT": 0}
        for row in conn.execute(
            "SELECT local_state, COUNT(*) AS c FROM assets WHERE local_state != 'RECEIVING' GROUP BY local_state"
        ):
            counts[row["local_state"]] = int(row["c"])
        total_assets = sum(counts.values())
        with conn:
            pass
        audit.record(
            conn,
            "backup.restored",
            actor_type="system",
            actor_id=actor_id,
            details={
                "backup_created_at": manifest.get("created_at"),
                "assets": total_assets,
                "objects_copied": copied,
                "missing_object_files": len(missing_files),
                "reconciled_assets": changed,
            },
        )
    finally:
        conn.close()
    return {
        "restored_to": str(data_root),
        "backup_created_at": manifest.get("created_at"),
        "assets": total_assets,
        "objects_copied": copied,
        "missing_object_files": missing_files,
        "local_states": counts,
        "reconciled_assets": changed,
        "integrity": "ok",
    }
