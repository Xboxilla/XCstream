"""Fail-closed privacy helpers for commands and unstructured diagnostics."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit


_URL_TOKEN_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,31}://[^\s'\"<>]+")
_HEADER_SECRET_RE = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*:\s*[^\r\n]*"
)
_KEY_SECRET_RE = re.compile(
    r"(?i)\b(x-api-key|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|password|passwd|secret)\s*([:=])\s*([^\s,;]+)"
)
_SAFE_MEDIA_SUFFIXES = frozenset({".m3u8", ".mpd", ".ts", ".m4s", ".mp4"})


def redact_url(value: object) -> str:
    """Remove all provider identity from a URL and fail closed if malformed."""
    raw = str(value)
    if "://" not in raw:
        return raw
    try:
        parsed = urlsplit(raw)
    except (TypeError, ValueError):
        return "<redacted-url>"
    if not parsed.scheme:
        return "<redacted-url>"
    scheme = parsed.scheme.lower() if re.fullmatch(r"[a-z][a-z0-9+.-]*", parsed.scheme, re.I) else "url"
    suffix = Path(parsed.path).suffix.lower()
    safe_suffix = suffix if suffix in _SAFE_MEDIA_SUFFIXES else ""
    return f"{scheme}://<redacted-host>/<redacted>{safe_suffix}"


def redact_sensitive_text(value: object) -> str:
    """Redact URLs, auth headers, cookies, and common scalar credentials."""
    text = _URL_TOKEN_RE.sub(lambda match: redact_url(match.group(0)), str(value))
    text = _HEADER_SECRET_RE.sub(
        lambda match: f"{match.group(1)}: <redacted>",
        text,
    )
    return _KEY_SECRET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}<redacted>",
        text,
    )


def safe_exception_summary(exc: BaseException) -> str:
    """Describe an internal failure without copying paths, URLs, or arguments."""
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"{type(exc).__name__}(errno={exc.errno})"
    return type(exc).__name__
