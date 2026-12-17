from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from pathlib import Path

from PIL import Image, ImageOps

from ..config import Settings
from ..db.connection import write_tx
from ..util import iso_now
from .object_store import ObjectStore
from .security import THUMBNAILABLE_MIMES

logger = logging.getLogger(__name__)

# Guard against decompression bombs in untrusted images.
Image.MAX_IMAGE_PIXELS = 80_000_000


def _render_thumbnail(source_path: Path, target_path: Path, *, max_size: int, quality: int) -> bool:
    """Render a bounded JPEG thumbnail atomically. Returns True on success."""
    tmp: Path | None = None
    try:
        with Image.open(source_path) as image:
            image = ImageOps.exif_transpose(image)
            if getattr(image, "is_animated", False):
                image.seek(0)
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                converted = background
            elif image.mode != "RGB":
                converted = image.convert("RGB")
            else:
                converted = image.copy()
            converted.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.is_symlink():
                target_path.unlink()
            tmp = target_path.with_name(f".{target_path.name}.{secrets.token_hex(6)}.tmp")
            converted.save(tmp, format="JPEG", quality=quality, optimize=True)
            os.replace(tmp, target_path)
            try:
                os.chmod(target_path, 0o640)
            except OSError:  # pragma: no cover
                pass
        return True
    except Exception as exc:  # Pillow raises many exception types for bad input
        logger.info("thumbnail rendering failed: %s", exc)
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass


def _set_thumbnail_state(conn: sqlite3.Connection, asset_id: str, state: str) -> None:
    with write_tx(conn):
        conn.execute(
            "UPDATE assets SET thumbnail_state = ?, updated_at = ? WHERE asset_id = ?",
            (state, iso_now(), asset_id),
        )


def generate_for_asset(conn: sqlite3.Connection, settings: Settings, store: ObjectStore, asset_id: str) -> str:
    """Generate and cache a thumbnail for an asset. Returns the resulting thumbnail_state."""
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
    if row is None:
        return "UNAVAILABLE"
    mime_type = row["mime_type"]
    if mime_type not in THUMBNAILABLE_MIMES:
        if row["thumbnail_state"] != "UNAVAILABLE":
            _set_thumbnail_state(conn, asset_id, "UNAVAILABLE")
        return "UNAVAILABLE"
    if row["local_state"] != "READY":
        return row["thumbnail_state"] or "PENDING"
    sha256 = row["sha256"]
    target = store.thumbnail_path(sha256)
    if target.is_file() and not target.is_symlink():
        if row["thumbnail_state"] != "READY":
            _set_thumbnail_state(conn, asset_id, "READY")
        return "READY"
    if int(row["size_bytes"]) > settings.thumbnail_max_source_bytes:
        _set_thumbnail_state(conn, asset_id, "FAILED")
        return "FAILED"
    source = store.object_path(sha256)
    if not source.is_file() or source.is_symlink():
        return "PENDING"
    ok = _render_thumbnail(
        source, target, max_size=settings.thumbnail_size, quality=settings.thumbnail_quality
    )
    state = "READY" if ok else "FAILED"
    _set_thumbnail_state(conn, asset_id, state)
    return state


def ensure_thumbnail_file(conn: sqlite3.Connection, settings: Settings, store: ObjectStore, asset_row: dict) -> Path | None:
    """On-demand thumbnail for the media endpoint (bounded synchronous generation)."""
    if asset_row["mime_type"] not in THUMBNAILABLE_MIMES:
        return None
    sha256 = asset_row["sha256"]
    target = store.thumbnail_path(sha256)
    if target.is_file() and not target.is_symlink():
        if asset_row["thumbnail_state"] != "READY":
            _set_thumbnail_state(conn, asset_row["asset_id"], "READY")
        return target
    if asset_row["local_state"] != "READY":
        return None
    if int(asset_row["size_bytes"]) > settings.thumbnail_max_source_bytes:
        return None
    source = store.object_path(sha256)
    if not source.is_file() or source.is_symlink():
        return None
    ok = _render_thumbnail(source, target, max_size=settings.thumbnail_size, quality=settings.thumbnail_quality)
    _set_thumbnail_state(conn, asset_row["asset_id"], "READY" if ok else "FAILED")
    return target if ok else None


def prune_thumbnail_cache(settings: Settings) -> tuple[int, int]:
    return ObjectStore.prune_directory(settings.thumbnails_dir, settings.thumbnail_cache_bytes)


def prune_remote_cache(settings: Settings) -> tuple[int, int]:
    return ObjectStore.prune_directory(settings.remote_cache_dir, settings.remote_cache_bytes)
