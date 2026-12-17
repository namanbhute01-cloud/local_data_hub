from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/ldh/config.py -> repository root
REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration. Every field can be set via ``LDH_<FIELD>``."""

    model_config = SettingsConfigDict(
        env_prefix="LDH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "development"
    host: str = "127.0.0.1"
    port: int = 8787

    # Runtime data lives outside the repository. Defaults to XDG data dir.
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".local/share/local-data-hub")
    database_path: Path | None = None

    # Ingestion and validation limits
    max_upload_bytes: int = 1024**3  # 1 GiB
    max_metadata_bytes: int = 16 * 1024
    max_metadata_depth: int = 5
    upload_expiry_hours: int = 24
    upload_lease_seconds: int = 3600

    # Thumbnails and caches
    thumbnail_max_source_bytes: int = 64 * 1024 * 1024
    thumbnail_size: int = 512
    thumbnail_quality: int = 82
    thumbnail_cache_bytes: int = 1024**3
    remote_cache_bytes: int = 2 * 1024**3
    min_free_bytes: int = 512 * 1024**2

    # Owner authentication
    session_ttl_hours: int = 12
    session_cookie_secure: bool = False
    session_cookie_name: str = "ldh_session"
    login_max_failures: int = 5
    login_window_seconds: int = 900
    login_lockout_base_seconds: int = 60
    login_lockout_max_seconds: int = 900

    # Workers and jobs
    worker_poll_seconds: float = 1.0
    worker_lease_seconds: int = 300
    worker_heartbeat_stale_seconds: int = 60
    job_retry_base_seconds: int = 5
    job_retry_max_seconds: int = 3600
    job_max_attempts: int = 8

    # Optional Google Drive replica
    drive_enabled: bool = False
    drive_root_folder_id: str = ""
    drive_credentials_path: Path | None = None
    drive_token_path: Path | None = None
    drive_oauth_port: int = 8765

    # Frontend static build (defaults to <repo>/frontend/dist)
    frontend_dist: Path | None = None

    log_level: str = "INFO"

    @field_validator("data_dir", mode="before")
    @classmethod
    def _expand_data_dir(cls, value: object) -> Path:
        return Path(str(value)).expanduser()

    @field_validator("database_path", "drive_credentials_path", "drive_token_path", "frontend_dist", mode="before")
    @classmethod
    def _expand_optional(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return Path(str(value)).expanduser()

    # --- Derived paths -----------------------------------------------------
    @property
    def data_root(self) -> Path:
        return self.data_dir.expanduser().resolve()

    @property
    def db_path(self) -> Path:
        if self.database_path is not None:
            return self.database_path.expanduser().resolve()
        return self.data_root / "ldh.sqlite3"

    @property
    def objects_dir(self) -> Path:
        return self.data_root / "objects" / "sha256"

    @property
    def staging_dir(self) -> Path:
        return self.data_root / "staging"

    @property
    def quarantine_dir(self) -> Path:
        return self.data_root / "quarantine"

    @property
    def thumbnails_dir(self) -> Path:
        return self.data_root / "cache" / "thumbnails"

    @property
    def remote_cache_dir(self) -> Path:
        return self.data_root / "cache" / "remote-media"

    @property
    def exports_dir(self) -> Path:
        return self.data_root / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.data_root / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.data_root / "backups"

    @property
    def drive_credentials_file(self) -> Path:
        if self.drive_credentials_path is not None:
            return self.drive_credentials_path
        return self.data_root / "oauth_client_secret.json"

    @property
    def drive_token_file(self) -> Path:
        if self.drive_token_path is not None:
            return self.drive_token_path
        return self.data_root / "drive_token.json"

    @property
    def frontend_dist_dir(self) -> Path:
        if self.frontend_dist is not None:
            return self.frontend_dist
        return REPO_ROOT / "frontend" / "dist"

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_root,
            self.data_root / "objects",
            self.objects_dir,
            self.staging_dir,
            self.quarantine_dir,
            self.thumbnails_dir,
            self.remote_cache_dir,
            self.exports_dir,
            self.logs_dir,
            self.backups_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_root, 0o700)
        except OSError:
            pass


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
