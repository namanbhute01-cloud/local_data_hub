from __future__ import annotations

import hashlib
import io
from typing import Any

from PIL import Image


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_jpeg_bytes(size: tuple[int, int] = (64, 48), color: tuple[int, int, int] = (200, 30, 30), **save_kwargs: Any) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG", **save_kwargs)
    return buffer.getvalue()


def make_png_bytes(size: tuple[int, int] = (80, 60), color: tuple[int, int, int, int] = (20, 120, 220, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def make_pdf_bytes() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )


CSV_BYTES = (
    'id,camera,note,confidence\r\n'
    '1,CAM01,"truck, gate 1",0.93\r\n'
    '2,CAM02,"multi\nline ""quoted"" value — café ✓",0.81\r\n'
).encode("utf-8")


def make_manifest(data: bytes, source_asset_id: str, **overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "source_asset_id": source_asset_id,
        "asset_type": "vehicle_evidence_image",
        "filename": "evidence.jpg",
        "mime_type": "image/jpeg",
        "size_bytes": len(data),
        "sha256": sha256_bytes(data),
        "tags": [],
        "metadata": {},
    }
    manifest.update(overrides)
    return manifest


def ingest(
    client,
    headers: dict[str, str],
    data: bytes,
    source_asset_id: str,
    *,
    manifest_overrides: dict[str, Any] | None = None,
):
    """Run the full two-stage ingestion. Returns (final_response, manifest)."""
    manifest = make_manifest(data, source_asset_id, **(manifest_overrides or {}))
    response = client.post("/v1/ingestions", json=manifest, headers=headers)
    if response.status_code not in (200, 201):
        return response, manifest
    payload = response.json()
    if payload["state"] == "READY":
        return response, manifest
    put_headers = {**headers, "Content-Type": "application/octet-stream"}
    response = client.put(payload["upload_url"], content=data, headers=put_headers)
    return response, manifest
