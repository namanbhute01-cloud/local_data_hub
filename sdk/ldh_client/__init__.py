"""Stdlib-only Python client for the Local Data Hub ingestion API.

The client intentionally depends only on the Python standard library so it can be
vendored or installed into any producer application without pulling in the hub's
server-side dependencies.

Typical usage::

    from ldh_client import LDHClient, build_manifest

    client = LDHClient("http://127.0.0.1:8787", api_key="ldh_...")
    manifest = build_manifest(
        "/path/to/evidence.jpg",
        source_asset_id="EV-0123456789abcdef",
        asset_type="vehicle_evidence_image",
        source_record_id="123",
        metadata={"camera_id": "CAM01"},
    )
    result = client.ingest(manifest, file_path="/path/to/evidence.jpg")
    print(result["asset_id"], result["state"])
"""

from __future__ import annotations

import hashlib
import http.client
import json
import mimetypes
import os
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping

__all__ = [
    "LDHClient",
    "LDHError",
    "LDHConnectionError",
    "LDHAPIError",
    "LDHConflictError",
    "build_manifest",
    "sha256_file",
    "Outbox",
    "SCHEMA_VERSION",
]

SCHEMA_VERSION = "1.0"
USER_AGENT = "ldh-client/0.1 (+stdlib)"

_RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504, 507})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class LDHError(Exception):
    """Base class for all SDK errors."""


class LDHConnectionError(LDHError):
    """The hub could not be reached, or the connection dropped mid-request."""

    retryable = True

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.cause = cause

    def __str__(self) -> str:  # pragma: no cover - simple formatting
        return self.message


class LDHAPIError(LDHError):
    """The hub returned a structured error response (or an unparseable HTTP error)."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool,
        details: Mapping[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"HTTP {status_code} {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})
        self.retry_after = retry_after

    def __str__(self) -> str:  # pragma: no cover - simple formatting
        return f"HTTP {self.status_code} {self.code}: {self.message}"


class LDHConflictError(LDHAPIError):
    """The ``source_asset_id`` is already finalized with different bytes."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def sha256_file(path: str | os.PathLike[str]) -> tuple[str, int]:
    """Return ``(sha256_hex, size_bytes)`` computed by streaming the file."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def build_manifest(
    path: str | os.PathLike[str],
    *,
    source_asset_id: str,
    asset_type: str,
    filename: str | None = None,
    mime_type: str | None = None,
    source_record_id: str | None = None,
    tags: list[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    created_at: str | None = None,
    source_app: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Build a v1.0 manifest for a local file, hashing it without loading it into memory."""
    file_path = Path(path)
    if filename is None:
        filename = file_path.name
    if mime_type is None:
        guessed, _encoding = mimetypes.guess_type(str(file_path))
        mime_type = guessed or "application/octet-stream"
    digest, size = sha256_file(file_path)
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_asset_id": source_asset_id,
        "asset_type": asset_type,
        "filename": filename,
        "mime_type": mime_type,
        "size_bytes": size,
        "sha256": digest,
        "tags": list(tags or []),
        "metadata": dict(metadata or {}),
    }
    if source_app is not None:
        manifest["source_app"] = source_app
    if source_record_id is not None:
        manifest["source_record_id"] = source_record_id
    if created_at is not None:
        manifest["created_at"] = created_at
    if source_url is not None:
        manifest["source_url"] = source_url
    return manifest


def _retry_after_seconds(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return None
    return max(0.0, min(value, 300.0))


def _parse_error(status: int, headers: Any, raw: bytes) -> LDHAPIError:
    payload: Any = None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or f"http_{status}")
        message = str(error.get("message") or f"HTTP {status}")
        retryable = bool(error.get("retryable", status in _RETRYABLE_STATUSES))
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
    else:
        snippet = raw[:200].decode("utf-8", errors="replace").strip()
        code = f"http_{status}"
        message = snippet or f"HTTP {status}"
        retryable = status in _RETRYABLE_STATUSES or status >= 500
        details = {}
    retry_after = _retry_after_seconds(headers)
    if status == 409 and code == "idempotency_conflict":
        return LDHConflictError(
            status, code, message, retryable=False, details=details, retry_after=retry_after
        )
    return LDHAPIError(
        status, code, message, retryable=retryable, details=details, retry_after=retry_after
    )


@dataclass
class _StreamBody:
    """A re-openable file body so a retry sends the complete file again."""

    path: Path
    size: int | None = None

    def open(self) -> tuple[BinaryIO, int]:
        handle = open(self.path, "rb")
        size = self.size if self.size is not None else os.fstat(handle.fileno()).st_size
        return handle, size


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class LDHClient:
    """Synchronous client for the Local Data Hub v1 ingestion API.

    All ingestion endpoints are idempotent: ``POST /v1/ingestions`` is keyed by
    ``(source_app, source_asset_id)``, ``PUT content`` can be retried while an upload
    is active (or is a no-op once finalized), and ``POST complete`` is a confirmation.
    The client therefore safely retries connection errors, timeouts and retryable
    HTTP statuses with exponential backoff + jitter.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 60.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 30.0,
        user_agent: str = USER_AGENT,
    ) -> None:
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        if not api_key:
            raise ValueError("api_key is required")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(0.0, float(backoff_max))
        self.user_agent = user_agent

    # -- URL / header helpers ------------------------------------------------
    def _resolve_url(self, url_or_path: str) -> str:
        if url_or_path.startswith(("http://", "https://")):
            return url_or_path
        if not url_or_path.startswith("/"):
            url_or_path = "/" + url_or_path
        return self.base_url + url_or_path

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if extra:
            headers.update(extra)
        return headers

    def _sleep(self, attempt: int, retry_after: float | None) -> None:
        if retry_after is not None:
            delay = retry_after
        else:
            raw = self.backoff_base * (2 ** attempt)
            raw = min(self.backoff_max, raw) if self.backoff_max else raw
            delay = raw * (0.75 + 0.5 * random.random()) if raw > 0 else 0.0
        if delay > 0:
            time.sleep(delay)

    # -- Low-level request execution ----------------------------------------
    def _request(
        self,
        method: str,
        url_or_path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        raw_bytes: bytes | None = None,
        stream_body: _StreamBody | None = None,
        max_retries: int | None = None,
    ) -> dict[str, Any]:
        url = self._resolve_url(url_or_path)
        retries = self.max_retries if max_retries is None else max(0, int(max_retries))
        extra: dict[str, str] = {}
        data_bytes: bytes | None = None
        if json_body is not None:
            data_bytes = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            extra["Content-Type"] = "application/json"
        elif raw_bytes is not None:
            data_bytes = raw_bytes
            extra["Content-Type"] = "application/octet-stream"
        elif stream_body is not None:
            extra["Content-Type"] = "application/octet-stream"

        last_error: LDHError | None = None
        for attempt in range(retries + 1):
            handle: BinaryIO | None = None
            try:
                request_headers = dict(extra)
                if stream_body is not None:
                    handle, size = stream_body.open()
                    request_headers["Content-Length"] = str(size)
                    body: Any = handle
                else:
                    if data_bytes is not None:
                        request_headers["Content-Length"] = str(len(data_bytes))
                    body = data_bytes
                request = urllib.request.Request(
                    url,
                    data=body,
                    headers=self._headers(request_headers),
                    method=method,
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    status = response.status
                if not raw:
                    return {}
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise LDHConnectionError(
                        f"Hub returned a non-JSON response (HTTP {status}).", cause=exc
                    ) from exc
                if not isinstance(parsed, dict):
                    raise LDHConnectionError("Hub returned an unexpected response shape.")
                return parsed
            except urllib.error.HTTPError as exc:
                raw = exc.read() if exc.fp is not None else b""
                error = _parse_error(exc.code, exc.headers, raw)
                should_retry = (
                    attempt < retries
                    and (exc.code in _RETRYABLE_STATUSES or error.retryable)
                    and error.code not in ("idempotency_conflict",)
                )
                if not should_retry:
                    raise error from None
                last_error = error
                self._sleep(attempt, error.retry_after)
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, socket.timeout, OSError) as exc:
                error = LDHConnectionError(f"Could not reach Local Data Hub at {self.base_url}: {exc}", cause=exc)
                if attempt >= retries:
                    raise error from exc
                last_error = error
                self._sleep(attempt, None)
            finally:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:  # pragma: no cover
                        pass
        assert last_error is not None  # pragma: no cover - loop always returns or raises
        raise last_error

    # -- Public API ----------------------------------------------------------
    def create_ingestion(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        """Stage 1: register an asset manifest and receive an upload handle."""
        return self._request("POST", "/v1/ingestions", json_body=manifest)

    def upload_content(
        self,
        upload_url_or_id: str,
        *,
        data: bytes | None = None,
        file_path: str | os.PathLike[str] | None = None,
        max_retries: int | None = None,
    ) -> dict[str, Any]:
        """Stage 2: PUT the raw bytes. Verifies SHA-256/size and finalizes atomically."""
        if (data is None) == (file_path is None):
            raise ValueError("Provide exactly one of data= or file_path=")
        if upload_url_or_id.startswith("upl_"):
            url = f"/v1/ingestions/{upload_url_or_id}/content"
        else:
            url = upload_url_or_id
        if data is not None:
            return self._request("PUT", url, raw_bytes=data, max_retries=max_retries)
        return self._request(
            "PUT",
            url,
            stream_body=_StreamBody(Path(file_path)),  # type: ignore[arg-type]
            max_retries=max_retries,
        )

    def complete_ingestion(self, upload_or_url: str) -> dict[str, Any]:
        """Stage 3: idempotent confirmation that the upload was finalized."""
        if upload_or_url.startswith("upl_"):
            url = f"/v1/ingestions/{upload_or_url}/complete"
        else:
            url = upload_or_url
        return self._request("POST", url)

    def ingest(
        self,
        manifest: Mapping[str, Any],
        *,
        data: bytes | None = None,
        file_path: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        """Run the full two-stage ingestion: create → upload → complete.

        Handles already-finalized assets (idempotent repeat), expired/superseded upload
        handles (re-stages once) and transient failures (retried by the transport).
        """
        if (data is None) == (file_path is None):
            raise ValueError("Provide exactly one of data= or file_path=")
        manifest_dict = dict(manifest)
        staged = self.create_ingestion(manifest_dict)
        if staged.get("state") == "READY":
            return staged
        # Preserve whether the asset already existed *before this call* (the final
        # completion response otherwise always reports existing=True).
        origin_existing = bool(staged.get("existing"))
        for restage_attempt in range(2):
            upload_id = staged["upload_id"]
            try:
                uploaded = self.upload_content(
                    staged.get("upload_url") or upload_id, data=data, file_path=file_path
                )
            except LDHAPIError as exc:
                if exc.status_code == 404 and exc.code in ("upload_not_found", "upload_not_active"):
                    pass
                elif exc.status_code == 409 and exc.code in ("upload_not_active", "upload_not_found"):
                    pass
                else:
                    raise
                if restage_attempt >= 1:
                    raise
                # The upload expired or was superseded (e.g. manifest correction): stage again.
                staged = self.create_ingestion(manifest_dict)
                if staged.get("state") == "READY":
                    staged["existing"] = origin_existing
                    return staged
                continue
            if uploaded.get("state") != "READY":
                raise LDHAPIError(
                    500,
                    "upload_not_finalized",
                    "The hub accepted the bytes but did not report the asset as READY.",
                    retryable=True,
                    details={"upload_id": upload_id, "state": uploaded.get("state")},
                )
            completed = self.complete_ingestion(staged.get("complete_url") or upload_id)
            completed["existing"] = origin_existing
            return completed
        raise LDHConnectionError("Could not stage an upload after re-creating the ingestion.")  # pragma: no cover

    def ingest_file(
        self,
        file_path: str | os.PathLike[str],
        *,
        source_asset_id: str,
        asset_type: str,
        filename: str | None = None,
        mime_type: str | None = None,
        source_record_id: str | None = None,
        tags: list[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        created_at: str | None = None,
        source_app: str | None = None,
        source_url: str | None = None,
    ) -> dict[str, Any]:
        """Build a manifest from ``file_path`` and ingest it end-to-end."""
        manifest = build_manifest(
            file_path,
            source_asset_id=source_asset_id,
            asset_type=asset_type,
            filename=filename,
            mime_type=mime_type,
            source_record_id=source_record_id,
            tags=tags,
            metadata=metadata,
            created_at=created_at,
            source_app=source_app,
            source_url=source_url,
        )
        return self.ingest(manifest, file_path=file_path)

    def close(self) -> None:  # pragma: no cover - symmetry / context manager
        return None

    def __enter__(self) -> "LDHClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# Imported last so `ldh_client.outbox` can use types without a circular import.
from .outbox import Outbox  # noqa: E402
