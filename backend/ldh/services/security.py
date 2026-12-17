from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from urllib.parse import urlsplit

from pwdlib import PasswordHash

_password_hash = PasswordHash.recommended()  # Argon2id

INLINE_SAFE_MIMES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "image/bmp",
        "image/tiff",
        "application/pdf",
        "text/plain",
    }
)

THUMBNAILABLE_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/tiff"}
)

MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")


# --- Passwords (Argon2id) ---------------------------------------------------
def hash_password(password: str) -> str:
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bool(_password_hash.verify(password, password_hash))
    except Exception:
        return False


# --- API keys ---------------------------------------------------------------
def generate_api_key() -> tuple[str, str, str]:
    """Return (raw_key, key_prefix, key_hash). Raw key is shown exactly once."""
    prefix = secrets.token_hex(6)  # 12 hex chars, public lookup id
    secret = secrets.token_urlsafe(32)
    raw = f"ldh_{prefix}_{secret}"
    return raw, prefix, hash_api_key(raw)


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def parse_api_key(raw_key: str) -> str | None:
    """Extract the public prefix from a raw API key, or None if malformed."""
    if not isinstance(raw_key, str):
        return None
    match = re.match(r"^ldh_([0-9a-f]{12})_[A-Za-z0-9_-]{20,}$", raw_key.strip())
    return match.group(1) if match else None


def verify_api_key_hash(raw_key: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_api_key(raw_key), stored_hash)


# --- Sessions / CSRF --------------------------------------------------------
def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# --- Input hygiene ----------------------------------------------------------
def normalize_filename(name: str, max_length: int = 255) -> str:
    """Normalize a display/download filename. Never used for filesystem paths."""
    if not isinstance(name, str):
        return "file"
    # Treat both separators as path separators and keep only the final segment.
    cleaned = name.replace("\\", "/").split("/")[-1]
    # Remove NUL and control characters.
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = cleaned.strip().strip(".")
    if not cleaned:
        return "file"
    if len(cleaned) > max_length:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 1 <= len(ext) <= 16:
            keep = max_length - len(ext) - 1
            cleaned = f"{stem[:keep]}.{ext}"
        else:
            cleaned = cleaned[:max_length]
    return cleaned or "file"


def normalize_mime(value: str) -> str:
    return value.strip().lower()


def is_valid_mime(value: str) -> bool:
    return bool(MIME_RE.match(value))


def is_mime_match(declared: str, actual: str) -> bool:
    """Compare MIME ignoring parameters (e.g. ``; charset=utf-8``)."""
    a = declared.split(";")[0].strip().lower()
    b = actual.split(";")[0].strip().lower()
    if a == b:
        return True
    # Common harmless aliases
    aliases = {
        "image/jpg": "image/jpeg",
        "image/pjpeg": "image/jpeg",
        "application/x-pdf": "application/pdf",
        "text/x-csv": "text/csv",
        "application/csv": "text/csv",
        "application/x-json": "application/json",
        "text/json": "application/json",
    }
    return aliases.get(a, a) == aliases.get(b, b)


def serve_mime_for(mime_type: str) -> str:
    """Content-Type used when serving bytes. Unknown/active types become octet-stream."""
    normalized = normalize_mime(mime_type).split(";")[0].strip()
    if normalized in INLINE_SAFE_MIMES:
        return normalized
    return "application/octet-stream"


def can_render_inline(mime_type: str) -> bool:
    return normalize_mime(mime_type).split(";")[0].strip() in INLINE_SAFE_MIMES


def is_http_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


def content_disposition(filename: str, *, inline: bool) -> str:
    """RFC 6266 / 5987 Content-Disposition with an ASCII fallback and UTF-8 name."""
    from urllib.parse import quote

    disposition = "inline" if inline else "attachment"
    safe = normalize_filename(filename)
    ascii_fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_" for ch in safe)
    ascii_fallback = ascii_fallback.strip() or "download"
    encoded = quote(safe, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"
