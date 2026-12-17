from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..services.security import is_http_url, is_valid_mime, normalize_filename, normalize_mime
from ..util import dumps_canonical, normalize_timestamp

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
ASSET_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _no_control_chars(value: str, field: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field} must not contain control characters")
    return value


class AssetManifest(BaseModel):
    """Generic producer asset manifest accepted by ``POST /v1/ingestions``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"]
    source_app: str | None = None
    source_asset_id: str
    source_record_id: str | None = None
    asset_type: str
    filename: str
    mime_type: str
    size_bytes: int = Field(strict=True, ge=0)
    sha256: str
    created_at: str | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_url: str | None = None

    @field_validator("source_app")
    @classmethod
    def _check_source_app(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not SLUG_RE.match(value):
            raise ValueError("source_app must match ^[a-z0-9][a-z0-9_-]{1,62}$")
        return value

    @field_validator("source_asset_id")
    @classmethod
    def _check_source_asset_id(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 200:
            raise ValueError("source_asset_id must be 1..200 characters")
        return _no_control_chars(value, "source_asset_id")

    @field_validator("source_record_id")
    @classmethod
    def _check_source_record_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value == "":
            return None
        if len(value) > 200:
            raise ValueError("source_record_id must be at most 200 characters")
        return _no_control_chars(value, "source_record_id")

    @field_validator("asset_type")
    @classmethod
    def _check_asset_type(cls, value: str) -> str:
        value = value.strip()
        if not ASSET_TYPE_RE.match(value):
            raise ValueError("asset_type must match ^[a-z][a-z0-9_]{1,63}$")
        return value

    @field_validator("filename")
    @classmethod
    def _check_filename(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("filename is required")
        if len(value) > 1024:
            raise ValueError("filename is too long")
        normalized = normalize_filename(value)
        return normalized

    @field_validator("mime_type")
    @classmethod
    def _check_mime_type(cls, value: str) -> str:
        normalized = normalize_mime(value)
        if not is_valid_mime(normalized):
            raise ValueError("mime_type must be a valid type/subtype")
        return normalized

    @field_validator("sha256")
    @classmethod
    def _check_sha256(cls, value: str) -> str:
        value = value.strip()
        if not SHA256_RE.match(value):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        return value

    @field_validator("created_at")
    @classmethod
    def _check_created_at(cls, value: str | None) -> str | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            return normalize_timestamp(value)
        except ValueError as exc:
            raise ValueError("created_at must be an ISO-8601 timestamp") from exc

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, value: list[str]) -> list[str]:
        if len(value) > 32:
            raise ValueError("at most 32 tags are allowed")
        result: list[str] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError("tags must be strings")
            tag = _no_control_chars(raw.strip(), "tag")
            if not tag or len(tag) > 64:
                raise ValueError("each tag must be 1..64 characters")
            if tag not in seen:
                seen.add(tag)
                result.append(tag)
        return result

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            dumps_canonical(value)
        except (ValueError, TypeError) as exc:
            raise ValueError("metadata must be JSON-serializable without NaN/Infinity") from exc
        return value

    @field_validator("source_url")
    @classmethod
    def _check_source_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value == "":
            return None
        if len(value) > 2048 or not is_http_url(value):
            raise ValueError("source_url must be an http(s) URL of at most 2048 characters")
        return value


class SourceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str
    display_name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        value = value.strip()
        if not SLUG_RE.match(value):
            raise ValueError("slug must match ^[a-z0-9][a-z0-9_-]{1,62}$")
        return value


class CredentialCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=64)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
