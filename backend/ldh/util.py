from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    """Format a datetime as sortable UTC ISO-8601 with millisecond precision."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def iso_now() -> str:
    return to_iso(utcnow())


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_timestamp(value: str) -> str:
    return to_iso(parse_iso(value))


def iso_in(seconds: float) -> str:
    return to_iso(utcnow() + timedelta(seconds=seconds))


def new_id(prefix: str, nbytes: int = 12) -> str:
    return f"{prefix}_{secrets.token_hex(nbytes)}"


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ASSET_ID_RE = re.compile(r"^ldh_[0-9a-f]{24}$")
UPLOAD_ID_RE = re.compile(r"^upl_[0-9a-f]{32}$")
JOB_ID_RE = re.compile(r"^job_[0-9a-f]{24}$")
SOURCE_ID_RE = re.compile(r"^src_[0-9a-f]{16}$")
CREDENTIAL_ID_RE = re.compile(r"^key_[0-9a-f]{16}$")


def is_valid_sha256(value: str) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def dumps_canonical(value: Any) -> str:
    """Deterministic, strict JSON (no NaN/Infinity)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def json_depth(value: Any, _current: int = 0) -> int:
    """Maximum nesting depth for JSON-like structures (scalars are depth 0)."""
    if isinstance(value, dict):
        if not value:
            return _current + 1
        return max(json_depth(v, _current + 1) for v in value.values())
    if isinstance(value, list):
        if not value:
            return _current + 1
        return max(json_depth(v, _current + 1) for v in value)
    return _current
