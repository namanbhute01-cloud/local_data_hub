from __future__ import annotations

import io
import logging
import os
from pathlib import Path
from typing import Any

from ..config import Settings
from . import (
    ProviderAuthError,
    ProviderError,
    ProviderNotConfiguredError,
    ProviderPermissionError,
    RemoteIntegrityError,
    RemoteNotFoundError,
    RemoteObject,
)

logger = logging.getLogger(__name__)

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
FILE_FIELDS = "id,name,size,mimeType,md5Checksum,parents,trashed"
FOLDER_MIME = "application/vnd.google-apps.folder"
RESUMABLE_THRESHOLD = 5 * 1024 * 1024


class GoogleDriveProvider:
    """Google Drive replica provider (OAuth user credentials, least-privilege drive.file scope).

    Security properties:
    - Access tokens and refresh tokens never leave the server process.
    - Files are created inside the configured private app-managed root folder.
    - No public permissions are ever created.
    - ``delete`` is intentionally disabled in v1.
    """

    name = "google_drive"

    def __init__(
        self, settings: Settings, *, service: Any | None = None, root_folder_id: str | None = None
    ) -> None:
        self.settings = settings
        self._service = service
        self._root_id: str | None = root_folder_id or settings.drive_root_folder_id or None

    # --- credentials / client ---------------------------------------------
    def _load_credentials(self) -> Any:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        token_path = self.settings.drive_token_file
        if not token_path.is_file():
            raise ProviderNotConfiguredError(
                "Google Drive token file is missing. Run `ldh drive-auth` on the server to authorize an account."
            )
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), scopes=[DRIVE_SCOPE])
        except Exception as exc:
            raise ProviderAuthError(f"Stored Google Drive token could not be loaded: {exc}") from exc
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as exc:
                raise ProviderAuthError(
                    "Google Drive token refresh failed. Re-run `ldh drive-auth` to re-authorize."
                ) from exc
            try:
                token_path.write_text(creds.to_json(), encoding="utf-8")
                os.chmod(token_path, 0o600)
            except OSError:  # pragma: no cover
                logger.warning("could not persist refreshed Drive token")
        if not creds.valid:
            raise ProviderAuthError("Google Drive credentials are invalid. Re-run `ldh drive-auth`.")
        return creds

    def _client(self) -> Any:
        if self._service is not None:
            return self._service
        creds = self._load_credentials()
        try:
            from googleapiclient.discovery import build
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise ProviderNotConfiguredError(
                "Google Drive libraries are not installed. Install with: pip install 'local-data-hub[drive]'"
            ) from exc
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    # --- error mapping -------------------------------------------------------
    def _map_http_error(self, exc: Exception, action: str) -> ProviderError:
        status = getattr(exc, "status_code", None)
        try:
            status = int(getattr(getattr(exc, "resp", None), "status", status))
        except (TypeError, ValueError):
            pass
        content = b""
        try:
            content = exc.content if isinstance(exc.content, bytes) else str(getattr(exc, "content", "")).encode()
        except Exception:  # pragma: no cover
            content = b""
        text = content.decode("utf-8", errors="replace")[:2000]
        if status == 404:
            return RemoteNotFoundError(f"Remote object not found during {action}.")
        if status == 401:
            return ProviderAuthError("Google Drive authentication failed. Re-run `ldh drive-auth`.")
        if status == 403:
            lowered = text.lower()
            if "ratelimit" in lowered or "userratelimit" in lowered or "quota" in lowered:
                return ProviderError(f"Google Drive rate limit during {action}.", retryable=True, code="drive_rate_limited")
            if "autherror" in lowered or "invalid credentials" in lowered or "invalid_grant" in lowered:
                return ProviderAuthError("Google Drive authorization is no longer valid. Re-run `ldh drive-auth`.")
            return ProviderPermissionError(f"Google Drive permission denied during {action}.")
        if status == 429:
            return ProviderError(f"Google Drive rate limit during {action}.", retryable=True, code="drive_rate_limited")
        if status is not None and 500 <= status < 600:
            return ProviderError(f"Google Drive server error ({status}) during {action}.", retryable=True, code="drive_server_error")
        return ProviderError(f"Google Drive request failed during {action}: {type(exc).__name__}", retryable=True)

    # --- helpers -------------------------------------------------------------
    def _metadata_to_object(self, meta: dict[str, Any]) -> RemoteObject:
        size_raw = meta.get("size", 0)
        try:
            size = int(size_raw)
        except (TypeError, ValueError):
            size = 0
        return RemoteObject(
            remote_id=meta["id"],
            name=meta.get("name", ""),
            size_bytes=size,
            mime_type=meta.get("mimeType", "application/octet-stream"),
            md5=meta.get("md5Checksum"),
            parents=list(meta.get("parents") or []),
        )

    # --- StorageProvider -----------------------------------------------------
    def ensure_root(self) -> str:
        if self._root_id:
            try:
                meta = (
                    self._client()
                    .files()
                    .get(fileId=self._root_id, fields="id,name,mimeType,trashed", supportsAllDrives=True)
                    .execute()
                )
            except Exception as exc:
                mapped = self._map_http_error(exc, "root folder lookup")
                if isinstance(mapped, RemoteNotFoundError):
                    raise ProviderNotConfiguredError(
                        "Configured Drive root folder was not found or is not accessible with drive.file scope."
                    ) from exc
                raise mapped from exc
            if meta.get("trashed"):
                raise ProviderNotConfiguredError("Configured Drive root folder is in the trash.")
            if meta.get("mimeType") != FOLDER_MIME:
                raise ProviderNotConfiguredError("Configured Drive root folder ID is not a folder.")
            return self._root_id
        try:
            meta = (
                self._client()
                .files()
                .create(
                    body={"name": "Local Data Hub", "mimeType": FOLDER_MIME, "parents": ["root"]},
                    fields="id",
                    supportsAllDrives=True,
                )
                .execute()
            )
        except Exception as exc:
            raise self._map_http_error(exc, "root folder creation") from exc
        self._root_id = meta["id"]
        return self._root_id

    def put(self, local_path: Path, *, object_key: str, mime_type: str, size_bytes: int) -> RemoteObject:
        from googleapiclient.http import MediaFileUpload

        root_id = self.ensure_root()
        path = Path(local_path)
        size = path.stat().st_size
        if size != size_bytes:
            raise RemoteIntegrityError("Local object size changed before upload.")
        try:
            if size >= RESUMABLE_THRESHOLD:
                media = MediaFileUpload(str(path), mimetype=mime_type, resumable=True, chunksize=8 * 1024 * 1024)
                request = (
                    self._client()
                    .files()
                    .create(
                        body={"name": object_key, "parents": [root_id], "appProperties": {"ldh_object_key": object_key}},
                        media_body=media,
                        fields=FILE_FIELDS,
                        supportsAllDrives=True,
                    )
                )
                response = None
                while response is None:
                    _status, response = request.next_chunk()
                meta = response
            else:
                media = MediaFileUpload(str(path), mimetype=mime_type, resumable=False)
                meta = (
                    self._client()
                    .files()
                    .create(
                        body={"name": object_key, "parents": [root_id], "appProperties": {"ldh_object_key": object_key}},
                        media_body=media,
                        fields=FILE_FIELDS,
                        supportsAllDrives=True,
                    )
                    .execute()
                )
        except ProviderError:
            raise
        except Exception as exc:
            raise self._map_http_error(exc, "upload") from exc
        remote = self._metadata_to_object(meta)
        if root_id not in remote.parents:
            raise RemoteIntegrityError("Uploaded file is not parented under the configured hub root folder.")
        return remote

    def stat(self, remote_id: str) -> RemoteObject:
        try:
            meta = (
                self._client()
                .files()
                .get(fileId=remote_id, fields=FILE_FIELDS, supportsAllDrives=True)
                .execute()
            )
        except Exception as exc:
            raise self._map_http_error(exc, "metadata lookup") from exc
        if meta.get("trashed"):
            raise RemoteNotFoundError("Remote object is in the trash.")
        return self._metadata_to_object(meta)

    def download_to(self, remote_id: str, dest_path: Path) -> Path:
        from googleapiclient.http import MediaIoBaseDownload

        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            request = self._client().files().get_media(fileId=remote_id, supportsAllDrives=True)
            with open(dest_path, "wb") as handle:
                downloader = MediaIoBaseDownload(handle, request, chunksize=8 * 1024 * 1024)
                done = False
                while not done:
                    _status, done = downloader.next_chunk()
        except ProviderError:
            raise
        except Exception as exc:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass
            raise self._map_http_error(exc, "download") from exc
        return dest_path

    def delete(self, remote_id: str) -> None:
        raise NotImplementedError("Remote deletion is disabled in v1.")

    # --- verification helper -------------------------------------------------
    def download_bytes(self, remote_id: str) -> bytes:  # pragma: no cover - convenience
        buffer = io.BytesIO()
        from googleapiclient.http import MediaIoBaseDownload

        request = self._client().files().get_media(fileId=remote_id, supportsAllDrives=True)
        downloader = MediaIoBaseDownload(buffer, request)
        done = False
        while not done:
            _status, done = downloader.next_chunk()
        return buffer.getvalue()
